"""Claude Code transcripts: ~/.claude/projects/<dir>/<session>.jsonl (observed with 2.1.358).
One API response is written on several lines with the same usage, so usage is keyed
by requestId. Subagent transcripts (<session>/subagents/) were not observed locally."""
from datetime import datetime
from pathlib import Path

from . import command_info, empty, lines, relative, turn
from .. import paths, tokens


def files():
    return sorted((paths.claude_home() / "projects").glob("**/*.jsonl"))


def session_files(session_id):
    root = paths.claude_home() / "projects"
    return sorted(root.glob(f"*/{session_id}.jsonl")) + sorted(root.glob(f"*/{session_id}/subagents/*.jsonl"))


def _human_text(event):
    content = (event.get("message") or {}).get("content")
    if event.get("isMeta") or "toolUseResult" in event:
        return None
    if isinstance(content, list):
        if any(b.get("type") == "tool_result" for b in content):
            return None
        content = "\n".join(b.get("text", "") for b in content if b.get("type") == "text")
    origin = (event.get("origin") or {}).get("kind")
    if not content or (origin and origin != "human"):
        return None
    if content.lstrip().startswith(("<command-", "<local-command", "[Request interrupted")):
        return None
    return content


def parse(path):
    path = Path(path)
    s = empty("claude", path)
    sidechain = path.parent.name == "subagents"
    current, usage, calls = None, {}, {}
    for event in lines(path):
        kind, at = event.get("type"), event.get("timestamp")
        if kind == "api-request-route":
            credential = str(event.get("credential", "")).lower()
            s["auth_mode"] = "subscription" if "oauth" in credential else "api" if "key" in credential else "unknown"
        if kind not in ("user", "assistant", "system"):
            continue
        s["started_at"] = s["started_at"] or at
        s["ended_at"] = at or s["ended_at"]
        session_id = event.get("sessionId")
        if session_id and not s["session_id"]:
            s["session_id"] = f"{session_id}:{path.stem}" if sidechain else session_id
            s["parent_id"] = session_id if sidechain else None
        s["cwd"] = s["cwd"] or event.get("cwd")
        s["cli_version"] = event.get("version") or s["cli_version"]
        if event.get("entrypoint"):
            s["originator"] = event["entrypoint"]
            s["interactive"] = int(event["entrypoint"] == "cli")
        message = event.get("message") or {}
        if kind == "system":
            if event.get("subtype") == "compact_boundary":
                s["tools"].append({"event_id": event.get("uuid"), "turn_key": current, "name": "compaction",
                                   "kind": "compaction"})
            continue
        if kind == "user":
            content = message.get("content")
            text = _human_text(event)
            if sidechain:
                current = event.get("promptId") or current
            elif text is not None:
                current = event.get("promptId") or event.get("uuid")
                t = turn(s, current)
                t["started_at"] = t["started_at"] or at
                seq = sum(1 for x in s["prompts"] if x["turn_key"] == current)
                s["prompts"].append({"turn_key": current, "seq": seq, "text": text, "at": at})
            if current and "[Request interrupted" in str(content)[:200]:
                turn(s, current)["status"] = "cancelled"
            if isinstance(content, list):
                for block in content:
                    if block.get("type") == "tool_result" and block.get("tool_use_id") in calls:
                        _result(s, calls.pop(block["tool_use_id"]), block, event.get("toolUseResult"))
            continue
        if current:
            t = turn(s, current)
            t["started_at"] = t["started_at"] or at
            t["ended_at"] = at
            t["model"], t["effort"] = message.get("model"), event.get("effort") or t["effort"]
            if message.get("stop_reason") == "end_turn" and t["status"] != "cancelled":
                t["status"] = "completed"
        for block in message.get("content") or []:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                calls[block["id"]] = {"id": block["id"], "name": block.get("name"), "input": block.get("input") or {},
                                      "turn_key": current}
                s["tools"].append({"event_id": block["id"], "turn_key": current, "name": block.get("name"),
                                   "kind": "subagent" if block.get("name") in ("Task", "Agent")
                                   else "model_tool_call"})
        raw = message.get("usage")
        event_id = event.get("requestId") or message.get("id")
        if not raw or not event_id or message.get("model") == "<synthetic>":
            continue
        previous = usage.get(event_id)
        if previous and (previous["output_tokens"] or 0) >= (raw.get("output_tokens") or 0):
            continue
        parts = [raw.get(k) for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")]
        # Claude reports cached input separately; normalized input includes it.
        inp = None if parts[0] is None else sum(x or 0 for x in parts)
        out = raw.get("output_tokens")
        usage[event_id] = {
            "event_id": event_id, "turn_key": current, "model": message.get("model"), "input_tokens": inp,
            "cached_tokens": parts[1], "cache_write_tokens": parts[2], "output_tokens": out,
            "reasoning_tokens": (raw.get("output_tokens_details") or {}).get("thinking_tokens"),
            "total_tokens": None if inp is None or out is None else inp + out,
            "raw": {k: v for k, v in raw.items() if k != "iterations"}, "at": at,
            "source": "claude_transcript", "quality": "measured",
            "completeness": "complete" if inp is not None and out is not None else "partial"}
    s["usage"] = list(usage.values())
    for t in s["turns"].values():
        if t["started_at"] and t["ended_at"]:
            start, end = (datetime.fromisoformat(x.replace("Z", "+00:00")) for x in (t["started_at"], t["ended_at"]))
            t["duration_ms"] = int((end - start).total_seconds() * 1000)
    return s


def _result(s, call, block, result):
    name, args = call["name"], call["input"]
    result = result if isinstance(result, dict) else {}
    tool = next(x for x in s["tools"] if x["event_id"] == call["id"])
    tool["is_error"] = int(bool(block.get("is_error")))
    if name == "Bash":
        output = f"{result.get('stdout', '')}\n{result.get('stderr', '')}"
        tool.update(command_info(args.get("command"), output, None))
        return
    path = args.get("file_path") or args.get("notebook_path")
    if not path or block.get("is_error"):
        return
    record = {"event_id": call["id"], "turn_key": call["turn_key"], "path": relative(path, s["cwd"])}
    if name == "Read":
        info = result.get("file") if isinstance(result.get("file"), dict) else {}
        content = info.get("content")
        record.update(access="read", read_start=info.get("startLine"), read_lines=info.get("numLines"),
                      read_tokens=tokens.count(content) if isinstance(content, str) else None)
    elif name in ("Edit", "MultiEdit", "Write", "NotebookEdit"):
        patch = [line for hunk in result.get("structuredPatch") or [] for line in hunk.get("lines", [])]
        added = sum(line.startswith("+") for line in patch)
        deleted = sum(line.startswith("-") for line in patch)
        created = result.get("type") == "create"
        if created and isinstance(args.get("content"), str):
            added = len(args["content"].splitlines())
        record.update(access="create" if created else "edit", lines_added=added if patch or created else None,
                      lines_deleted=deleted if patch or created else None)
    else:
        return
    s["files"].append(record)
