"""Codex rollout files: $CODEX_HOME/sessions/**/rollout-*.jsonl (observed with 0.180.0).
token_usage_record / UserMessage / CommandExecution / turn events were observed
locally. FileChange, subagent and compaction records follow the app-server schema
but were not present in local logs."""
from . import command_info, diff_counts, empty, lines, relative, turn
from .. import paths


def files():
    return sorted((paths.codex_home() / "sessions").glob("**/*.jsonl"))


def meta(path):
    for event in lines(path):
        if event.get("type") == "session_meta":
            return event.get("payload") or {}
        break
    return {}


def _int(usage, key):
    value = usage.get(key)
    return value if isinstance(value, int) else None


def _usage(event_id, key, model, usage, at, source, quality):
    inp, out = _int(usage, "input_tokens"), _int(usage, "output_tokens")
    total = _int(usage, "total_tokens")
    if total is None and inp is not None and out is not None:
        total = inp + out
    # Codex: cached input is part of input_tokens, reasoning is part of output_tokens.
    return {"event_id": event_id, "turn_key": key, "model": model, "input_tokens": inp,
            "cached_tokens": _int(usage, "cached_input_tokens"),
            "cache_write_tokens": _int(usage, "cache_write_input_tokens"), "output_tokens": out,
            "reasoning_tokens": _int(usage, "reasoning_output_tokens"), "total_tokens": total, "raw": usage,
            "source": source, "quality": quality, "at": at,
            "completeness": "complete" if inp is not None and out is not None else "partial"}


def parse(path):
    s = empty("codex", path)
    current, fallback, seen_total, has_records = None, [], None, False
    for event in lines(path):
        kind, at, p = event.get("type"), event.get("timestamp"), event.get("payload")
        p = p if isinstance(p, dict) else {}
        s["started_at"] = s["started_at"] or at
        s["ended_at"] = at or s["ended_at"]
        sub = p.get("type")
        if kind == "session_meta":
            s["session_id"] = p.get("id") or p.get("session_id")
            source = p.get("source") if isinstance(p.get("source"), dict) else {}
            spawn = (source.get("subagent") or {}).get("thread_spawn") if isinstance(source.get("subagent"), dict) else None
            parent = p.get("parent_thread_id") or (spawn or {}).get("parent_thread_id")
            s["parent_id"] = parent if parent != s["session_id"] else None
            s["cwd"], s["cli_version"], s["originator"] = p.get("cwd"), p.get("cli_version"), p.get("originator")
            s["interactive"] = int(p.get("originator") != "codex_exec")
        elif kind == "turn_context":
            current = p.get("turn_id") or current
            if current:
                t = turn(s, p.get("root_turn_id") or current)
                t["model"], t["effort"] = p.get("model"), p.get("effort")
        elif kind == "token_usage_record":
            has_records = True
            usage = p.get("usage") or {}
            key = p.get("root_turn_id") or p.get("turn_id") or current
            if p.get("response_id"):
                s["usage"].append(_usage(p["response_id"], key, p.get("model"), usage, at,
                                         "codex_rollout:token_usage_record", "measured"))
        elif kind == "compacted":
            s["tools"].append({"event_id": f"compact:{at}", "turn_key": current, "name": "compaction",
                               "kind": "compaction"})
        elif kind == "response_item" and sub in ("function_call", "custom_tool_call", "local_shell_call"):
            s["tools"].append({"event_id": p.get("call_id") or p.get("id") or f"call:{at}", "turn_key": current,
                               "name": p.get("name") or sub, "kind": "model_tool_call"})
        elif kind != "event_msg":
            continue
        elif sub == "task_started":
            current = p.get("turn_id") or current
            key = p.get("root_turn_id") or current
            if key:
                t = turn(s, key)
                t["started_at"] = t["started_at"] or at
        elif sub in ("task_complete", "turn_aborted"):
            key = p.get("root_turn_id") or p.get("turn_id") or current
            if key:
                t = turn(s, key)
                t["ended_at"], t["duration_ms"] = at, p.get("duration_ms")
                t["status"] = "completed" if sub == "task_complete" else "cancelled"
        elif sub == "token_count":
            limits = p.get("rate_limits") or {}
            if limits.get("plan_type"):
                s["auth_mode"] = "subscription"
            info = p.get("info") or {}
            total, last = info.get("total_token_usage"), info.get("last_token_usage")
            # Only used when the file has no per-response records. Repeated totals are not new usage.
            if last and total and total != seen_total:
                seen_total = total
                fallback.append(_usage(f"{s['session_id']}:total:{total.get('total_tokens')}", current, None, last, at,
                                       "codex_rollout:token_count", "derived"))
        elif sub == "item_completed":
            _item(s, p.get("item") or {}, p.get("turn_id") or current, at)
    if not has_records:
        s["usage"] = fallback
    return s


def _item(s, item, key, at):
    kind, item_id = item.get("type"), item.get("id") or f"item:{at}"
    if kind == "UserMessage":
        text = "\n".join(c.get("text", "") for c in item.get("content") or [] if isinstance(c, dict))
        if text and key:
            t = turn(s, key)
            t["started_at"] = t["started_at"] or at
            seq = sum(1 for x in s["prompts"] if x["turn_key"] == key)
            s["prompts"].append({"turn_key": key, "seq": seq, "text": text, "at": at})
    elif kind == "CommandExecution":
        command = item.get("command")
        command = " ".join(command) if isinstance(command, list) else command or ""
        info = command_info(command, item.get("aggregated_output"), item.get("exit_code"))
        s["tools"].append({"event_id": item_id, "turn_key": key, "name": "command", "exit_code": item.get("exit_code"),
                           "is_error": int(item.get("exit_code") not in (0, None)), **info})
        for parsed in item.get("parsed_cmd") or []:
            # 'unknown' commands are not guessed at: file reads stay unobserved.
            if parsed.get("type") == "read" and parsed.get("path"):
                _file(s, item_id, key, parsed["path"], "read")
    elif kind == "FileChange":
        changes = item.get("changes") or []
        if isinstance(changes, dict):
            changes = [{"path": k, **(v if isinstance(v, dict) else {})} for k, v in changes.items()]
        for change in changes:
            how = change.get("kind") or change.get("type")
            how = how.get("type") if isinstance(how, dict) else how
            added, deleted = diff_counts(change.get("unified_diff") or change.get("diff"))
            _file(s, item_id, key, change.get("path"),
                  {"add": "create", "delete": "delete", "update": "edit"}.get(how, "unknown"), added, deleted)
    elif kind in ("McpToolCall", "WebSearch", "SubAgentActivity"):
        s["tools"].append({"event_id": item_id, "turn_key": key, "name": kind,
                           "kind": "subagent" if kind == "SubAgentActivity" else "item"})
    elif kind == "ContextCompaction":
        s["tools"].append({"event_id": item_id, "turn_key": key, "name": "compaction", "kind": "compaction"})


def _file(s, event_id, key, path, access, added=None, deleted=None):
    if path:
        s["files"].append({"event_id": event_id, "turn_key": key, "path": relative(path, s["cwd"]),
                           "access": access, "lines_added": added, "lines_deleted": deleted})
