"""Read-only parsers for provider session logs. Only documented/observed fields are
read; system prompts, reasoning, file bodies and tool output are never stored."""
import json
import os
import re
from pathlib import Path

_TEST = re.compile(r"\b(pytest|unittest|jest|vitest|npm (run )?test|go test|cargo test)\b")
_BUILD = re.compile(r"\b(npm run build|cargo build|go build|make\b|uv build|python -m build)")


def empty(provider, path):
    return {"provider": provider, "session_id": None, "parent_id": None, "cwd": None, "cli_version": None,
            "originator": None, "interactive": None, "auth_mode": "unknown", "path": str(path),
            "started_at": None, "ended_at": None, "turns": {}, "prompts": [], "usage": [], "files": [],
            "tools": []}


def lines(path):
    with open(path, encoding="utf-8", errors="replace") as handle:
        for line in handle:
            try:
                value = json.loads(line)
            except ValueError:
                continue  # a partially written last line is picked up on the next pass
            if isinstance(value, dict):
                yield value


def turn(session, key):
    return session["turns"].setdefault(key, {"started_at": None, "ended_at": None, "duration_ms": None,
                                             "model": None, "effort": None, "status": "unknown"})


def relative(path, cwd):
    if not path:
        return path
    if cwd and os.path.isabs(path):
        rel = os.path.relpath(path, cwd)
        if not rel.startswith(".."):
            return rel
    home = str(Path.home())
    return "~" + path[len(home):] if path.startswith(home + "/") else path


def command_info(command, output, exit_code):
    """Classify a shell command; the output is inspected for test counts and then discarded."""
    info = {"kind": "command", "tests_passed": None, "tests_failed": None}
    if _TEST.search(command or ""):
        info["kind"] = "test"
        text = output or ""
        passed = re.search(r"(\d+) passed", text)
        failed = re.search(r"(\d+) failed", text)
        ran = re.search(r"Ran (\d+) tests?", text)
        if passed or failed:
            info["tests_passed"] = int(passed.group(1)) if passed else 0
            info["tests_failed"] = int(failed.group(1)) if failed else 0
        elif ran:
            bad = sum(int(n) for n in re.findall(r"(?:failures|errors)=(\d+)", text))
            if bad or re.search(r"^OK\b", text, re.M):
                info["tests_passed"], info["tests_failed"] = int(ran.group(1)) - bad, bad
    elif _BUILD.search(command or ""):
        info["kind"] = "build"
    return info


def diff_counts(diff):
    added = sum(1 for x in (diff or "").splitlines() if x.startswith("+") and not x.startswith("+++"))
    deleted = sum(1 for x in (diff or "").splitlines() if x.startswith("-") and not x.startswith("---"))
    return added, deleted
