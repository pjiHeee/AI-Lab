"""Synthetic logs that copy only the event structure of real Codex / Claude logs."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


class Isolated(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = patch.dict(os.environ, {"TOKEN_GUARD_DATA": str(self.root / "data"),
                                      "CODEX_HOME": str(self.root / "codex"),
                                      "CLAUDE_CONFIG_DIR": str(self.root / "claude")})
        env.start()
        self.addCleanup(env.stop)


def write(path, events):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(e) + "\n" for e in events))
    return path


def ts(second, day=1):
    return f"2026-01-{day:02d}T00:{second // 60:02d}:{second % 60:02d}.000Z"


def _e(kind, second, payload, day=1):
    return {"type": kind, "timestamp": ts(second, day), "payload": payload}


def codex_turn(turn, start, prompt, calls, day=1, command=None, output="", model="gpt-x", done="task_complete"):
    events = [_e("event_msg", start, {"type": "task_started", "turn_id": turn}, day),
              _e("turn_context", start, {"turn_id": turn, "model": model, "effort": "low"}, day),
              _e("event_msg", start + 1, {"type": "item_completed", "turn_id": turn, "item": {
                  "type": "UserMessage", "id": f"u-{turn}", "content": [{"type": "text", "text": prompt}]}}, day)]
    for i, (inp, out) in enumerate(calls):
        usage = {"input_tokens": inp, "cached_input_tokens": inp // 2, "output_tokens": out,
                 "reasoning_output_tokens": out // 2, "total_tokens": inp + out}
        events.append(_e("token_usage_record", start + 2 + i, {
            "response_id": f"resp-{turn}-{i}", "turn_id": turn, "root_turn_id": turn, "model": model,
            "usage": usage}, day))
        events.append(_e("event_msg", start + 2 + i, {"type": "token_count", "info": {
            "total_token_usage": usage, "last_token_usage": usage}, "rate_limits": {"plan_type": "plus"}}, day))
    if command:
        events.append(_e("event_msg", start + 20, {"type": "item_completed", "turn_id": turn, "item": {
            "type": "CommandExecution", "id": f"cmd-{turn}", "command": ["bash", "-lc", command], "exit_code": 0,
            "aggregated_output": output, "parsed_cmd": [{"type": "unknown", "cmd": command}]}}, day))
    events.append(_e("event_msg", start + 30, {"type": done, "turn_id": turn, "duration_ms": 30000}, day))
    return events


def codex_log(root, sid, turns, cwd="/proj", day=1, **meta):
    head = _e("session_meta", 0, {"id": sid, "session_id": sid, "cwd": cwd, "cli_version": "0.180.0",
                                  "originator": "codex-tui", "base_instructions": {"text": "SYSTEM"}, **meta}, day)
    return write(root / "codex/sessions/2026/01" / f"rollout-{sid}.jsonl", [head] + [e for t in turns for e in t])


def claude_log(root, sid, cwd="/proj", prompt="hello"):
    base = {"sessionId": sid, "cwd": cwd, "version": "2.1.358", "entrypoint": "cli"}
    usage = {"input_tokens": 2, "cache_read_input_tokens": 100, "cache_creation_input_tokens": 50,
             "output_tokens": 30, "output_tokens_details": {"thinking_tokens": 10}}

    def assistant(second, request, block):
        return {**base, "type": "assistant", "timestamp": ts(second), "requestId": request, "effort": "medium",
                "message": {"id": "m" + request, "model": "claude-sonnet-x", "usage": usage, "content": [block],
                            "stop_reason": "end_turn" if block["type"] == "text" else "tool_use"}}

    def result(second, tool_id, extra):
        return {**base, "type": "user", "timestamp": ts(second), "promptId": "p1", "toolUseResult": extra,
                "message": {"content": [{"type": "tool_result", "tool_use_id": tool_id, "content": "BODY"}]}}

    events = [
        {"type": "api-request-route", "credential": "oauth", "sessionId": sid},
        {**base, "type": "user", "timestamp": ts(1), "isMeta": True, "message": {"content": "<local-command-caveat>"}},
        {**base, "type": "user", "timestamp": ts(2), "message": {"content": "<command-name>/model</command-name>"}},
        {**base, "type": "user", "timestamp": ts(3), "promptId": "p1", "origin": {"kind": "human"},
         "message": {"content": prompt}},
        assistant(4, "r1", {"type": "thinking", "thinking": "HIDDEN"}),
        assistant(4, "r1", {"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": cwd + "/a.py"}}),
        result(5, "t1", {"file": {"content": "x = 1\n", "numLines": 1, "startLine": 1}}),
        assistant(6, "r2", {"type": "tool_use", "id": "t2", "name": "Edit", "input": {"file_path": cwd + "/a.py"}}),
        result(7, "t2", {"structuredPatch": [{"lines": ["-x = 1", "+x = 2", "+y = 3"]}]}),
        assistant(8, "r3", {"type": "tool_use", "id": "t3", "name": "Bash", "input": {"command": "pytest -q"}}),
        result(9, "t3", {"stdout": "3 passed, 1 failed", "stderr": ""}),
        assistant(10, "r4", {"type": "text", "text": "done"}),
    ]
    return write(root / "claude/projects/-proj" / f"{sid}.jsonl", events)
