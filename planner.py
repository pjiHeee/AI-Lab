"""Token Guard CLI entry point. The functions here are the v0.3 manual (--advanced) flow;
automatic analysis, prediction and telemetry live in the tokenguard package."""
import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

BASE = Path(__file__).resolve().parent
CONFIG = BASE / "planner-config.json"
DB = BASE / "dev_sessions.sqlite3"
DEFAULT = {
    "gpt-fast": {"provider": "codex", "model": "", "effort": "low"},
    "gpt-mid": {"provider": "codex", "model": "", "effort": "medium"},
    "gpt-high": {"provider": "codex", "model": "", "effort": "high"},
    "gpt-max": {"provider": "codex", "model": "", "effort": "xhigh"},
    "claude-fast": {"provider": "claude", "model": "haiku", "effort": "default"},
    "claude-mid": {"provider": "claude", "model": "sonnet", "effort": "medium"},
    "claude-high": {"provider": "claude", "model": "sonnet", "effort": "high"},
    "claude-max": {"provider": "claude", "model": "opus", "effort": "high"},
}
EFFORTS = {"codex": {"default", "minimal", "low", "medium", "high", "xhigh"},
           "claude": {"default", "low", "medium", "high", "xhigh", "max"}}
TASKS = {"1": ("간단한 명령/문서/작은 수정", "fast", 4000, 800, 3),
         "2": ("일반 기능/디버깅/코드 리뷰", "mid", 12000, 2000, 6),
         "3": ("복잡한 설계/원인 분석/시스템 연구", "high", 30000, 4000, 12),
         "4": ("고난도 검증/막힌 문제 최종 점검", "max", 50000, 6000, 16)}
FACTORS = {"default": 2, "minimal": 1, "low": 1.25, "medium": 2,
           "high": 3, "xhigh": 4, "max": 5}

def profiles():
    result = {k: dict(v) for k, v in DEFAULT.items()}
    if CONFIG.exists():
        saved = json.loads(CONFIG.read_text(encoding="utf-8"))
        for name, item in saved.items():
            if name not in result or item["provider"] != result[name]["provider"]:
                raise ValueError(f"잘못된 프로필: {name}")
            validate(item["provider"], item["model"], item["effort"])
            result[name] = item
    return result

def validate(provider, model, effort):
    if effort not in EFFORTS[provider]:
        raise ValueError(f"지원하지 않는 effort: {effort}")
    if not model or not all(c.isalnum() or c in "-._" for c in model):
        raise ValueError("모델 ID는 CLI /model에서 확인한 정확한 이름으로 설정하세요.")

def estimate_tokens(context, output, calls, effort):
    if min(context, output, calls) < 1:
        raise ValueError("토큰 및 호출 수는 양수여야 합니다.")
    # Scenarios, not statistical bounds. Input includes reread history and tool results.
    return {"input": context * calls, "visible_output": output * calls,
            "planned_total": context * calls + int(output * calls * FACTORS[effort]),
            "stress_total": 2 * context * calls + int(2 * output * calls * FACTORS[effort])}

def command(item):
    validate(item["provider"], item["model"], item["effort"])
    argv = [item["provider"], "--model", item["model"]]
    if item["effort"] != "default":
        if item["provider"] == "codex":
            argv += ["-c", 'model_reasoning_effort="' + item["effort"] + '"']
        else:
            argv += ["--effort", item["effort"]]
    return argv

def auth_conflicts(provider):
    names = {"codex": ["OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL", "AZURE_OPENAI_API_KEY"],
             "claude": ["ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL",
                        "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY"]}
    return [k for k in names[provider] if os.environ.get(k)]

def database():
    con = sqlite3.connect(DB, timeout=10)
    con.row_factory = sqlite3.Row
    con.execute("""CREATE TABLE IF NOT EXISTS sessions(
        id INTEGER PRIMARY KEY, started TEXT NOT NULL, profile TEXT NOT NULL,
        model TEXT NOT NULL, effort TEXT NOT NULL, estimated_input INTEGER,
        estimated_output INTEGER, estimated_total INTEGER, stress_total INTEGER,
        actual_input INTEGER, actual_output INTEGER, status TEXT NOT NULL)""")
    con.commit()
    return con

def history():
    with database() as con:
        return [dict(row) for row in con.execute("SELECT * FROM sessions ORDER BY id DESC LIMIT 100")]

def record_start(name, item, est):
    with database() as con:
        return con.execute("""INSERT INTO sessions(started,profile,model,effort,estimated_input,
            estimated_output,estimated_total,stress_total,status) VALUES(?,?,?,?,?,?,?,?,?)""",
            (datetime.now(timezone.utc).isoformat(), name, item["model"], item["effort"],
             est["input"], est["visible_output"], est["planned_total"], est["stress_total"], "started")).lastrowid

def record_end(session, status, actual_input=None, actual_output=None):
    with database() as con:
        con.execute("UPDATE sessions SET status=?,actual_input=?,actual_output=? WHERE id=?",
                    (status, actual_input, actual_output, session))

def positive(label, default):
    raw = input(f"{label} [{default}]: ").strip()
    value = int(raw) if raw else default
    if value < 1:
        raise ValueError("양수를 입력하세요.")
    return value

def observed(label):
    raw = input(f"{label} (모르면 Enter): ").strip()
    if not raw:
        return None
    value = int(raw)
    if value < 0:
        raise ValueError("음수는 허용하지 않습니다.")
    return value

def run(args):
    print("작업 분류 (사용자 선택, AI 호출 없음)")
    for key, task in TASKS.items():
        print(f"  {key}. {task[0]}")
    choice = input("작업 [2]: ").strip() or "2"
    if choice not in TASKS:
        raise ValueError("1~4를 선택하세요.")
    _, tier, context, output, calls = TASKS[choice]
    provider = args.profile.split("-")[0] if args.profile else (input("도구 gpt/claude [gpt]: ").strip() or "gpt")
    if provider not in ("gpt", "claude"):
        raise ValueError("gpt 또는 claude를 선택하세요.")
    recommended = provider + "-" + tier
    name = args.profile or recommended
    item = profiles()[name]
    print(f"추천: {recommended} | 선택: {name} | 모델: {item['model'] or '(미설정)'} | effort: {item['effort']}")
    context = positive("호출당 총 입력(시스템/이전 대화/파일/도구 포함) 예상", context)
    output = positive("호출당 표시 출력 예상", output)
    calls = positive("예상 모델 호출 수(사용자 메시지 수와 다름)", calls)
    est = estimate_tokens(context, output, calls, item["effort"])
    print(f"입력 {est['input']:,} / 표시 출력 {est['visible_output']:,} / 추론 포함 계획 {est['planned_total']:,} / 스트레스 시나리오 {est['stress_total']:,} tokens")
    print("경험적 가정치이며 실제 측정값/하드캡/구독 잔량/청구액이 아닙니다.")
    if args.limit is not None and est["stress_total"] > args.limit:
        print("계획 상한 초과. 실행하지 않습니다.")
        return 2
    if args.estimate_only:
        return 0
    argv = command(item)
    if not shutil.which(argv[0]):
        raise ValueError(f"{argv[0]} CLI가 PATH에 없습니다.")
    keys = auth_conflicts(item["provider"])
    if keys:
        raise ValueError("API/커스텀 인증 관련 환경 변수가 감지되어 중단: " + ", ".join(keys))
    print("실행:", " ".join(argv))
    print("설정 파일에 지정된 인증/라우팅은 검사하지 못합니다. 구독 로그인 및 추가 사용량 설정을 직접 확인하세요.")
    print("실행 직후 실제 작업 프롬프트 입력 전에 /status(및 /usage 또는 지원 메뉴)로 다시 확인하세요.")
    if input("현재 구독 인증, 추가 결제 설정 및 모델 호환성을 확인했나요? [y/N]: ").strip().lower() != "y":
        return 0
    session = record_start(name, item, est)
    status = "interrupted"
    try:
        code = subprocess.run(argv, check=False).returncode
        status = f"exit:{code}"
    finally:
        record_end(session, status)
    try:
        inp = observed("실제 입력 토큰")
        out = observed("실제 출력 토큰(추론 포함이면 그대로)")
        record_end(session, status, inp, out)
    except (ValueError, KeyboardInterrupt, EOFError):
        print("\n실제 토큰 미기록으로 유지합니다.")
    return code

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("profiles")
    sub.add_parser("history")
    conf = sub.add_parser("configure")
    conf.add_argument("name", choices=DEFAULT)
    conf.add_argument("model")
    conf.add_argument("effort")
    launch = sub.add_parser("run")
    launch.add_argument("--profile", choices=DEFAULT)
    launch.add_argument("--estimate-only", action="store_true")
    launch.add_argument("--limit", type=int, help="계획 토큰 상한(실행 전 확인용, 실제 실행 중 제한 아님)")
    from tokenguard import cli
    cli.add_run_options(launch)
    hist = next(a for a in sub.choices.items() if a[0] == "history")[1]
    hist.add_argument("--runs", action="store_true", help="v0.4 run 기록")
    cli.add_commands(sub)
    args = parser.parse_args()
    try:
        if args.action == "profiles":
            for name, item in profiles().items():
                print(f"{name:13} {item['model'] or '(미설정)':25} {item['effort']}")
        elif args.action == "configure":
            data = profiles()
            item = data[args.name]
            validate(item["provider"], args.model, args.effort)
            item.update(model=args.model, effort=args.effort)
            # Save only configured models; retain unresolved GPT defaults.
            saved = {k: v for k, v in data.items() if v["model"]}
            tmp = CONFIG.with_suffix(".tmp")
            tmp.write_text(json.dumps(saved, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(CONFIG)
            print(f"{args.name}: {args.model} / {args.effort}")
        elif args.action == "history" and not args.runs:
            print(json.dumps(history(), ensure_ascii=False, indent=2))
        elif args.action == "history":
            from tokenguard import db
            with db.connect() as con:
                cli.show([dict(r) for r in con.execute(
                    "SELECT run_id, provider, profile, started_at, status, link_status, completion "
                    "FROM runs ORDER BY started_at DESC LIMIT 100")])
        elif args.action == "run" and args.advanced:
            return run(args)
        else:
            return cli.dispatch(args)
    except (ValueError, KeyError, OSError, EOFError, RuntimeError, sqlite3.Error) as exc:
        print(f"중단: {exc}")
        return 2
    except KeyboardInterrupt:
        print("\n취소")
        return 130
    return 0

if __name__ == "__main__":
    sys.modules.setdefault("planner", sys.modules[__name__])
    raise SystemExit(main())
