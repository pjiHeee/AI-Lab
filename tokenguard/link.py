"""Connect a run to the provider session it created. Never assumes that the most
recently modified file is ours."""
from . import db, ingest, masking
from .collectors import claude, codex


def snapshot():
    return {str(p): p.stat().st_size for p in codex.files()}


def codex_candidates(run, before=None):
    """Rollout files whose turns started inside the run window, in the run's directory."""
    found = []
    for path in codex.files():
        if before is not None and before.get(str(path)) == path.stat().st_size:
            continue
        head = codex.meta(path)
        if head.get("cwd") != run["cwd"] or head.get("originator") == "codex_exec" or head.get("parent_thread_id") \
                or isinstance(head.get("source"), dict):
            continue
        if run["requested_session_id"] and head.get("id") != run["requested_session_id"]:
            continue
        session = codex.parse(path)
        start, end = run["started_at"], run["ended_at"] or "9999"
        if not any(start <= (t["started_at"] or "") <= end for t in session["turns"].values()):
            continue
        # A session that already existed is ours only if we resumed it or it received the planned prompt.
        if not run["requested_session_id"] and (session["started_at"] or "") < start and not any(
                start <= p["at"] and masking.prompt_hash(p["text"]) == run["planned_hash"] for p in session["prompts"]):
            continue
        found.append((path, session))
    return found


def link_run(run_id, before=None):
    """Collect the run's logs. Safe to call repeatedly (used to reprocess)."""
    with db.connect() as con:
        run = con.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
        if run is None:
            raise ValueError(f"unknown run {run_id}")
        status, main = "unlinked", None
        if run["provider"] == "claude":
            paths_ = claude.session_files(run["requested_session_id"]) if run["requested_session_id"] else []
            for path in paths_:
                pk = ingest.ingest_file(con, "claude", path)
                if pk and path.stem == run["requested_session_id"]:
                    main, status = pk, "linked"
        else:
            candidates = codex_candidates(run, before)
            if len(candidates) > 1 and run["planned_hash"]:
                matching = [c for c in candidates
                            if c[1]["prompts"] and masking.prompt_hash(c[1]["prompts"][0]["text"]) == run["planned_hash"]]
                if len(matching) == 1:
                    candidates, status = matching, "linked_by_prompt"
            if len(candidates) == 1:
                status = "linked_by_prompt" if status == "linked_by_prompt" else "linked"
                path, session = candidates[0]
                main = ingest.ingest_file(con, "codex", path, force=True)
                for child in codex.files():
                    if codex.meta(child).get("parent_thread_id") == session["session_id"]:
                        ingest.ingest_file(con, "codex", child)
            elif candidates:
                status = "ambiguous"
        con.execute("UPDATE runs SET link_status=?, session_pk=? WHERE run_id=?", (status, main, run_id))
        if main:
            ingest.assign_run(con, run_id, main, run["started_at"], run["ended_at"])
            _summarize(con, run_id, run)
        con.commit()
    return status


def _summarize(con, run_id, run):
    """Record planned/actual prompt match, follow-ups and versions observed in the log."""
    prompts = con.execute("SELECT id, hash FROM prompts WHERE run_id=? ORDER BY at, seq", (run_id,)).fetchall()
    if prompts and run["planned_hash"]:
        con.execute("UPDATE prompts SET matches_planned=? WHERE id=?",
                    (int(prompts[0]["hash"] == run["planned_hash"]), prompts[0]["id"]))
    con.execute("""UPDATE runs SET followup_requests=?,
        cli_version=COALESCE((SELECT cli_version FROM sessions WHERE id=runs.session_pk), cli_version),
        auth_mode=COALESCE((SELECT auth_mode FROM sessions WHERE id=runs.session_pk), auth_mode)
        WHERE run_id=?""", (max(0, len(prompts) - 1) if prompts else None, run_id))
