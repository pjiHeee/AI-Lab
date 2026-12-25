"""v0.4 commands. `profiles`, `configure`, `history` and `run --advanced` stay in planner.py."""
import argparse
import json

from . import admin, db, evaluate, runner, settings


def add_run_options(launch):
    launch.add_argument("--advanced", action="store_true", help="v0.3 수동 토큰 입력 방식")
    launch.add_argument("--classify", action="store_true", help="ai-est에서도 분석 모델 사용")
    launch.add_argument("--no-classifier", action="store_true")
    launch.add_argument("--provider", choices=["gpt", "claude"])
    launch.add_argument("--policy", choices=["auto", "economy", "balanced", "quality"], default="auto")
    launch.add_argument("--scope", help="작업 범위 설명(선택)")
    launch.add_argument("--prompt-file")
    launch.add_argument("--send-prompt", action="store_true", help="승인 후 CLI 시작 인자로 전달")
    launch.add_argument("--copy", action="store_true", help="승인 후 Windows 클립보드에 복사")
    launch.add_argument("--resume", metavar="SESSION_ID")
    launch.add_argument("--allow-concurrent", action="store_true")


def add_commands(sub):
    sub.add_parser("stats")
    sub.add_parser("evaluate-predictor")
    sub.add_parser("doctor")
    sub.add_parser("backup")
    collect = sub.add_parser("collect")
    collect.add_argument("--run")
    imp = sub.add_parser("import-history", help="기본은 dry-run")
    imp.add_argument("--provider", choices=["codex", "claude"])
    imp.add_argument("--apply", action="store_true")
    exp = sub.add_parser("export")
    exp.add_argument("target")
    exp.add_argument("--format", choices=["json", "csv"], default="json")
    exp.add_argument("--include-prompts", action="store_true")
    rm = sub.add_parser("delete")
    what = rm.add_mutually_exclusive_group(required=True)
    what.add_argument("--session")
    what.add_argument("--project")
    what.add_argument("--run")
    rm.add_argument("--prompts-only", action="store_true")
    conf = sub.add_parser("settings")
    conf.add_argument("--prompt-logging", choices=["on", "off"])
    conf.add_argument("--retention-days", type=int)
    conf.add_argument("--classifier-model")
    conf.add_argument("--classifier-effort")
    conf.add_argument("--classifier", choices=["on", "off"])
    conf.add_argument("--exclude", action="append")


def show(value):
    print(json.dumps(value, ensure_ascii=False, indent=2))


def confirm(question):
    return input(question + " [y/N]: ").strip().lower() == "y"


def dispatch(args):
    if args.action == "run":
        return runner.run(args)
    if args.action == "stats":
        show(admin.stats())
    elif args.action == "doctor":
        show(admin.doctor())
    elif args.action == "evaluate-predictor":
        with db.connect() as con:
            show(evaluate.report(con))
    elif args.action == "collect":
        show(admin.collect(args.run))
    elif args.action == "backup":
        if confirm("데이터베이스 백업을 만들까요?"):
            print(admin.backup())
    elif args.action == "import-history":
        show(admin.import_history(args.provider, apply=False))
        if args.apply:
            if confirm("위 과거 세션(프롬프트 포함, 마스킹 저장)을 가져올까요?"):
                show(admin.import_history(args.provider, apply=True))
        else:
            print("dry-run 입니다. 저장하지 않았습니다. 가져오려면 --apply")
    elif args.action == "export":
        show(admin.export(args.target, args.format, args.include_prompts))
    elif args.action == "delete":
        if confirm("Token Guard 기록을 삭제합니다(원본 CLI 로그와 백업은 유지). 계속할까요?"):
            show(admin.delete(args.session, args.project, args.run, args.prompts_only))
    elif args.action == "settings":
        data = settings.load()
        if args.prompt_logging:
            data["prompt_logging"] = args.prompt_logging == "on"
        if args.retention_days is not None:
            if args.retention_days < 0:
                raise ValueError("보관 기간은 0(무기한) 이상이어야 합니다.")
            data["retention_days"] = args.retention_days
        if args.classifier_model:
            data["classifier"]["model"] = args.classifier_model
        if args.classifier_effort:
            data["classifier"]["effort"] = args.classifier_effort
        if args.classifier:
            data["classifier"]["enabled"] = args.classifier == "on"
        if args.exclude:
            data["exclude_paths"] = sorted(set(data["exclude_paths"] + args.exclude))
        settings.save(data)
        show(data)
    return 0
