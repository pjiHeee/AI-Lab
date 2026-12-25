"""Store parsed sessions idempotently and attach them to Token Guard runs."""
import hashlib
import json
from pathlib import Path

from . import db, masking, settings, tokens
from .collectors import claude, codex

PARSERS = {"codex": codex, "claude": claude}


def project_id(root):
    return hashlib.sha256(str(root).encode()).hexdigest()[:16]


def ensure_project(con, root):
    pid = project_id(root)
    db.insert(con, "projects", {"id": pid, "root": str(root), "name": Path(root).name or str(root),
                                "created_at": db.now()})
    return pid


def store(con, session, imported=False, config=None):
    """Return the session primary key, or None when the file has no session identity."""
    if not session["session_id"]:
        return None
    config = config or settings.load()
    provider = session["provider"]
    pid = None
    if session["cwd"]:
        from .analyzer import project_root
        pid = ensure_project(con, project_root(session["cwd"]))
    db.insert(con, "sessions", {"provider": provider, "provider_session_id": session["session_id"],
                                "parent_session_id": session["parent_id"], "project_id": pid,
                                "imported": int(imported)})
    pk = con.execute("SELECT id FROM sessions WHERE provider=? AND provider_session_id=?",
                     (provider, session["session_id"])).fetchone()[0]
    con.execute("""UPDATE sessions SET cwd=?, cli_version=?, originator=?, interactive=?, auth_mode=?, source_path=?,
        started_at=?, ended_at=?, project_id=? WHERE id=?""",
                (session["cwd"], session["cli_version"], session["originator"], session["interactive"],
                 session["auth_mode"], session["path"], session["started_at"], session["ended_at"], pid, pk))
    for key, t in session["turns"].items():
        db.insert(con, "turns", {"session_pk": pk, "turn_key": key})
        con.execute("""UPDATE turns SET started_at=?, ended_at=?, duration_ms=?, model=?, effort=?, status=?
            WHERE session_pk=? AND turn_key=?""",
                    (t["started_at"], t["ended_at"], t["duration_ms"], t["model"], t["effort"], t["status"], pk, key))
    for p in session["prompts"]:
        masked = masking.mask(p["text"])
        db.insert(con, "prompts", {"session_pk": pk, "turn_key": p["turn_key"], "seq": p["seq"],
                                   "hash": masking.prompt_hash(p["text"]), "tokens_est": tokens.count(p["text"]),
                                   "text_masked": masked if config["prompt_logging"] else None, "at": p["at"]})
    for u in session["usage"]:
        row = {"provider": provider, "session_pk": pk, "raw_usage": json.dumps(u["raw"]),
               "measurement_source": u["source"], "data_quality": u["quality"]}
        row.update({k: u[k] for k in ("event_id", "turn_key", "model", "input_tokens", "cached_tokens",
                                      "cache_write_tokens", "output_tokens", "reasoning_tokens", "total_tokens",
                                      "completeness", "at")})
        if not db.insert(con, "usage_events", row).rowcount:
            # Same call id again: keep one row, updated if the later record is more complete.
            con.execute("""UPDATE usage_events SET input_tokens=?, cached_tokens=?, cache_write_tokens=?,
                output_tokens=?, reasoning_tokens=?, total_tokens=?, raw_usage=?, completeness=?
                WHERE provider=? AND event_id=? AND session_pk=? AND COALESCE(output_tokens,-1) < ?""",
                        (u["input_tokens"], u["cached_tokens"], u["cache_write_tokens"], u["output_tokens"],
                         u["reasoning_tokens"], u["total_tokens"], row["raw_usage"], u["completeness"], provider,
                         u["event_id"], pk, -1 if u["output_tokens"] is None else u["output_tokens"]))
    for f in session["files"]:
        row = {"session_pk": pk, "ext": Path(f["path"]).suffix, **f}
        db.insert(con, "file_events", row)
    for t in session["tools"]:
        db.insert(con, "tool_events", {"session_pk": pk, **t}, "REPLACE")
    return pk


def ingest_file(con, provider, path, imported=False, force=False):
    stat = Path(path).stat()
    seen = con.execute("SELECT size, mtime_ns FROM ingested_files WHERE path=?", (str(path),)).fetchone()
    if seen and not force and (seen[0], seen[1]) == (stat.st_size, stat.st_mtime_ns):
        row = con.execute("SELECT id FROM sessions WHERE source_path=?", (str(path),)).fetchone()
        return row[0] if row else None
    pk = store(con, PARSERS[provider].parse(path), imported)
    if pk:
        db.insert(con, "ingested_files", {"path": str(path), "size": stat.st_size, "mtime_ns": stat.st_mtime_ns,
                                          "at": db.now()}, "REPLACE")
    return pk


def family(con, session_pk):
    """The session and every descendant (subagent) session."""
    row = con.execute("SELECT provider, provider_session_id FROM sessions WHERE id=?", (session_pk,)).fetchone()
    pks, frontier = [session_pk], [row[1]]
    while frontier:
        parent = frontier.pop()
        for child in con.execute("SELECT id, provider_session_id FROM sessions WHERE provider=? AND "
                                 "parent_session_id=?", (row[0], parent)):
            if child[0] not in pks:
                pks.append(child[0])
                frontier.append(child[1])
    return pks


def assign_run(con, run_id, session_pk, start, end):
    """Give the run only the turns that started while it was running (resume-safe)."""
    pks = family(con, session_pk)
    marks = ",".join("?" * len(pks))
    window = (start, end or "9999")
    con.execute(f"UPDATE turns SET run_id=? WHERE session_pk IN ({marks}) AND started_at BETWEEN ? AND ?",
                (run_id, *pks, *window))
    keys = f"SELECT turn_key FROM turns WHERE run_id=? AND session_pk IN ({marks})"
    for table in ("usage_events", "file_events", "tool_events", "prompts"):
        con.execute(f"UPDATE {table} SET run_id=? WHERE session_pk IN ({marks}) AND turn_key IN ({keys})",
                    (run_id, *pks, run_id, *pks))
    con.execute(f"UPDATE usage_events SET run_id=? WHERE run_id IS NULL AND session_pk IN ({marks}) "
                "AND at BETWEEN ? AND ?", (run_id, *pks, *window))
