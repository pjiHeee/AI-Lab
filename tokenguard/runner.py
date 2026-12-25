"""Preflight -> approval -> interactive CLI -> log collection."""
import fcntl
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import uuid
from pathlib import Path

import planner

from . import analyzer, classifier, db, ingest, link, masking, paths, predictor, router, settings, tokens

PROVIDERS = {"gpt": "codex", "codex": "codex", "claude": "claude"}


def read_prompt(path=None):
    if path:
        return Path(path).read_text(encoding="utf-8").strip()
    print("작업 프롬프트를 입력하세요. 마침표(.)만 있는 줄 또는 Ctrl-D로 끝냅니다.")
    collected = []
    while True:
        try:
            line = input()
        except EOFError:
            break
        if line.strip() == ".":
            break
        collected.append(line)
    return "\n".join(collected).strip()


def cli_version(provider):
    try:
        out = subprocess.run([provider, "--version"], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    return next((word for word in out.split() if word[:1].isdigit()), None)


def launch_argv(item, session_id=None, resume=None, prompt=None):
    base = planner.command(item)
    if item["provider"] == "codex":
        if resume:
            base = [base[0], "resume", *base[1:], resume]
    else:
        base += ["--resume", resume] if resume else ["--session-id", session_id]
    return base + (["--", prompt] if prompt else [])


def fmt(value):
    return "-" if value is None else f"{value:,.0f}"


def show(item, name, recommended, labels, info, summary, turn, scenario):
    print(f"\n프로젝트: {summary['root']}  (코드 약 {fmt(summary['code_tokens_est'])} tokens, "
          f"파일 {summary['analyzed_files']}개{', 일부만 분석' if summary['truncated'] else ''}; {summary['tokenizer']})")
    print(f"분류: {labels['task_type']} / 복잡도 {labels['complexity']} / {info['method']}"
          + (f" (분석 모델 {fmt(info['usage'].get('input_tokens'))} in, {fmt(info['usage'].get('output_tokens'))} out, "
             f"{info['duration_s']:.1f}초)" if info.get("usage") else "")
          + (f" [{info['error']}]" if info.get("error") else ""))
    print(f"추천 프로필: {recommended} | 선택: {name} | 모델: {item['model']} | effort: {item['effort']}")
    label = {"cold_start": "규칙 기반 가정", "cold_start_calibrated": "규칙 기반 가정 + 과거 오차 보정",
             "blend": "가정 + 소수 표본", "historical": "과거 실측 기반"}[turn["method"]]
    print(f"\n첫 Turn 예상 ({label}, 유사 표본 {turn['samples']}개, 신뢰도 {turn['confidence']})")
    print(f"  입력 {fmt(turn['input'])} / 출력 {fmt(turn['output'])} / 합계 {fmt(turn['total'])} tokens "
          f"(범위 {fmt(turn['low'])} ~ {fmt(turn['high'])})")
    print(f"  P80 {fmt(turn['p80']) if turn['p80'] else '표본 부족(10개 필요)'} / "
          f"P95 {fmt(turn['p95']) if turn['p95'] else '표본 부족(30개 필요)'}")
    if turn["calls"]:
        print(f"  모델 호출 약 {turn['calls']:.0f}회" + (f", 약 {turn['duration_s']:.0f}초" if turn["duration_s"] else ""))
    print(f"Run 전체 계획 시나리오: {fmt(scenario['total'])} ({fmt(scenario['low'])} ~ {fmt(scenario['high'])}) tokens "
          "— 후속 질문 수를 알 수 없어 불확실성이 큽니다.")
    print("입력에는 캐시 입력이 포함됩니다. 측정값/하드캡/구독 잔량/청구액이 아닙니다.")


def preflight(args, prompt, run_id):
    """Everything before approval; no development agent is started here."""
    config = settings.load()
    name = args.profile
    provider = PROVIDERS[name.split("-")[0] if name else args.provider]
    allow = args.classify if args.estimate_only else not args.no_classifier
    with db.connect() as con:
        summary = analyzer.analyze(Path.cwd(), con, config["exclude_paths"])
    if allow and classifier.rules(prompt)["classification_confidence"] != "high":
        print(f"분류가 필요하면 {config['classifier']['model']}를 1회 호출합니다(캐시 제외). 구독 사용량이 소비됩니다.")
    labels, info = classifier.classify(prompt, summary, config["classifier"], allow_model=allow, run_id=run_id)
    policy = "manual" if name else args.policy
    recommended = router.recommend(labels, provider, "auto" if policy == "manual" else policy)
    name = name or recommended
    item = planner.profiles()[name]
    if not item["model"]:
        raise ValueError(f"{name} 모델이 설정되지 않았습니다: token-guard configure {name} MODEL_ID EFFORT")
    version = cli_version(provider)
    feats = predictor.features(provider, item["model"], item["effort"], labels, summary, tokens.count(prompt), version)
    with db.connect() as con:
        turn = predictor.predict(con, feats)
        scenario = predictor.run_scenario(con, feats, turn)
    show(item, name, recommended, labels, info, summary, turn, scenario)
    return {"name": name, "item": item, "provider": provider, "policy": policy, "summary": summary,
            "labels": labels, "features": feats, "turn": turn, "scenario": scenario, "version": version}


def codex_lock(project_id):
    directory = paths.data_dir() / "locks"
    directory.mkdir(exist_ok=True)
    handle = open(directory / f"codex-{project_id}.lock", "w")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle


def start_run(run_id, plan, prompt, resume, delivery):
    session_id = resume or (str(uuid.uuid4()) if plan["provider"] == "claude" else None)
    item = plan["item"]
    baseline = None
    tier = router.TIERS.index(plan["name"].split("-")[1])
    preset = planner.TASKS[str(tier + 1)]
    baseline = planner.estimate_tokens(preset[2], preset[3], preset[4], item["effort"])["planned_total"]
    with db.connect() as con:
        ingest.ensure_project(con, plan["summary"]["root"])
        db.insert(con, "runs", {
            "run_id": run_id, "provider": plan["provider"], "project_id": plan["summary"]["project_id"],
            "cwd": str(Path.cwd()), "profile": plan["name"], "policy": plan["policy"],
            "requested_model": item["model"], "requested_effort": item["effort"], "started_at": db.now(),
            "status": "running", "wrapper_pid": os.getpid(), "requested_session_id": session_id, "cli_version": plan["version"],
            "prompt_delivery": delivery, "planned_hash": masking.prompt_hash(prompt), "baseline_v03": baseline})
        predictor.save(con, run_id, "turn", plan["features"], plan["turn"])
        predictor.save(con, run_id, "run", plan["features"],
                       dict(plan["scenario"], samples=plan["scenario"]["samples"], confidence="low"))
        db.insert(con, "project_snapshots", {
            "run_id": run_id, "project_id": plan["summary"]["project_id"], "phase": "start", "at": db.now(),
            "data": json.dumps(dict(plan["summary"], numstat=analyzer.numstat(plan["summary"]["root"])))})
        con.commit()
    return session_id


def end_run(run_id, root, project_id, exit_code, status):
    with db.connect() as con:
        con.execute("UPDATE runs SET ended_at=?, exit_code=?, status=? WHERE run_id=?",
                    (db.now(), exit_code, status, run_id))
        start = con.execute("SELECT data FROM project_snapshots WHERE run_id=? AND phase='start'", (run_id,)).fetchone()
        before = json.loads(start[0]).get("numstat", {}) if start else {}
        after = analyzer.numstat(root)
        delta = {path: [counts[0] - before.get(path, [0, 0])[0], counts[1] - before.get(path, [0, 0])[1]]
                 for path, counts in after.items() if list(counts) != list(before.get(path, []))}
        state = analyzer.git_state(root)
        db.insert(con, "project_snapshots", {"run_id": run_id, "project_id": project_id, "phase": "end",
                                             "at": db.now(), "data": json.dumps(dict(state, diff_delta=delta))})
        if status == "interrupted":
            con.execute("UPDATE runs SET completion='cancelled' WHERE run_id=?", (run_id,))
        con.commit()


def report_actual(run_id, plan):
    with db.connect() as con:
        run = con.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
        first = con.execute("SELECT session_pk, turn_key FROM turns WHERE run_id=? ORDER BY started_at LIMIT 1",
                            (run_id,)).fetchone()
        usage = predictor.turn_usage(con, first[0], first[1]) if first else None
        total = con.execute("SELECT SUM(total_tokens) t, COUNT(*) n FROM usage_events WHERE run_id=?",
                            (run_id,)).fetchone()
        mismatch = con.execute("SELECT 1 FROM prompts WHERE run_id=? AND matches_planned=0", (run_id,)).fetchone()
    print(f"\nrun {run_id} | 세션 연결: {run['link_status']}")
    if usage:
        print(f"첫 Turn 실측 {fmt(usage['t'])} (예상 {fmt(plan['turn']['total'])}) tokens, 관찰된 호출 {usage['calls']}회")
        print(f"Run 실측 {fmt(total['t'])} tokens, 관찰된 호출 {total['n']}회")
    else:
        print(f"측정값 없음(unknown). 나중에 `token-guard collect --run {run_id}`로 다시 수집할 수 있습니다.")
    if mismatch:
        print("참고: 분석한 프롬프트와 실제 첫 입력이 다릅니다(별도 기록됨).")


def ask_outcome(run_id):
    try:
        answer = input("작업 결과 [s 성공 / f 실패 / Enter 모름]: ").strip().lower()
        rating = input("만족도 1~5 (Enter 건너뜀): ").strip()
    except (EOFError, KeyboardInterrupt):
        print()
        return
    with db.connect() as con:
        if answer in ("s", "f"):
            con.execute("UPDATE runs SET completion=? WHERE run_id=?",
                        ({"s": "success", "f": "failed"}[answer], run_id))
        if rating in ("1", "2", "3", "4", "5"):
            con.execute("UPDATE runs SET satisfaction=? WHERE run_id=?", (int(rating), run_id))
        con.commit()


def run(args):
    config = settings.load()
    with db.connect() as con:
        db.purge_expired(con, config["retention_days"])
        con.commit()
    if not args.profile and not args.provider:
        args.provider = input("도구 gpt/claude [gpt]: ").strip() or "gpt"
    if args.provider and args.provider not in PROVIDERS:
        raise ValueError("gpt 또는 claude를 선택하세요.")
    prompt = read_prompt(args.prompt_file)
    if not prompt:
        raise ValueError("프롬프트가 비어 있습니다. 수동 방식은 --advanced를 사용하세요.")
    if args.scope:
        prompt_for_analysis = f"{prompt}\n(작업 범위: {args.scope})"
    else:
        prompt_for_analysis = prompt
    run_id = uuid.uuid4().hex[:16]
    plan = preflight(args, prompt_for_analysis, run_id)
    if args.limit is not None and plan["scenario"]["high"] > args.limit:
        print("계획 상한 초과. 실행하지 않습니다.")
        return 2
    if args.estimate_only:
        return 0
    provider, item = plan["provider"], plan["item"]
    if not shutil.which(provider):
        raise ValueError(f"{provider} CLI가 PATH에 없습니다.")
    keys = planner.auth_conflicts(provider)
    if keys:
        raise ValueError("API/커스텀 인증 관련 환경 변수가 감지되어 중단: " + ", ".join(keys))
    delivery = "argument" if args.send_prompt else "clipboard" if args.copy else "manual"
    if args.send_prompt:
        print("\n주의: 프롬프트가 CLI 시작 인자로 전달되어 이 PC의 프로세스 목록에 노출될 수 있고, "
              "전달 즉시 작업이 시작되어 입력 전 /status 확인을 할 수 없습니다.")
    else:
        print("\nCLI가 열리면 /status 로 모델, effort, 구독 인증을 확인한 뒤 프롬프트를 직접 입력하세요.")
    if input("구독 인증과 추가 사용량 설정을 확인했고, 실행할까요? [y/N]: ").strip().lower() != "y":
        return 0
    if args.copy and shutil.which("clip.exe"):
        subprocess.run(["clip.exe"], input=prompt.encode("utf-16"), check=False)
        print("프롬프트를 Windows 클립보드에 복사했습니다.")
    lock = None
    if provider == "codex":
        lock = codex_lock(plan["summary"]["project_id"])
        if lock is None and not args.allow_concurrent:
            raise ValueError("이 프로젝트에서 token-guard Codex 실행이 이미 있습니다. "
                             "--allow-concurrent를 쓰면 세션 연결이 ambiguous가 될 수 있습니다.")
    before = link.snapshot() if provider == "codex" else None
    session_id = start_run(run_id, plan, prompt, args.resume, delivery)
    argv = launch_argv(item, session_id, args.resume, prompt if args.send_prompt else None)
    status, code = "interrupted", None
    # Ctrl-C belongs to the interactive child; a handler (not SIG_IGN) is reset in the child on exec.
    previous = signal.signal(signal.SIGINT, lambda *_: None)
    try:
        code = subprocess.run(argv, check=False).returncode
        status = "interrupted" if code in (130, -2) else f"exit:{code}"
    finally:
        signal.signal(signal.SIGINT, previous)
        end_run(run_id, plan["summary"]["root"], plan["summary"]["project_id"], code, status)
        try:
            link.link_run(run_id, before)
        except Exception as exc:  # collection must never hide the CLI result
            print(f"수집 실패({type(exc).__name__}): token-guard collect 로 재시도하세요.", file=sys.stderr)
        if lock:
            lock.close()
    report_actual(run_id, plan)
    if sys.stdin.isatty():
        ask_outcome(run_id)
    return code
