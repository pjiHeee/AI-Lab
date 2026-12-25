"""History import, deletion, export, backup and diagnostics."""
import csv
import json
import os
import shutil
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import classifier, db, ingest, link, paths, settings, tokens
from .collectors import claude, codex


def import_history(provider=None, apply=False):
    """Dry run unless apply. Imported turns never count in prediction error."""
    config = settings.load()
    days = config["retention_days"]
    cutoff = ((datetime.now(timezone.utc) - timedelta(days=days)).isoformat().replace("+00:00", "Z")
              if days else "")
    report = {}
    with db.connect() as con:
        for name, module in (("codex", codex), ("claude", claude)):
            if provider and provider != name:
                continue
            counts = report[name] = {"files": 0, "new_sessions": 0, "known_sessions": 0, "older_than_retention": 0,
                                     "usage_events": 0, "errors": 0}
            for path in module.files():
                counts["files"] += 1
                try:
                    session = module.parse(path)
                except (OSError, KeyError, TypeError, AttributeError, ValueError):
                    counts["errors"] += 1
                    continue
                if not session["session_id"]:
                    continue
                if (session["ended_at"] or "") < cutoff:
                    counts["older_than_retention"] += 1
                    continue
                known = con.execute("SELECT 1 FROM sessions WHERE provider=? AND provider_session_id=?",
                                    (name, session["session_id"])).fetchone()
                counts["known_sessions" if known else "new_sessions"] += 1
                counts["usage_events"] += len(session["usage"])
                if apply and not known:
                    ingest.ingest_file(con, name, path, imported=True, force=True)
        con.commit()
    return report


def _alive(pid):
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


def collect(run_id=None):
    """(Re)collect runs whose logs are not linked yet, or one given run."""
    with db.connect() as con:
        if run_id:
            ids = [run_id]
        else:
            # A wrapper that was killed (closed terminal) leaves its run 'running'.
            for row in con.execute("SELECT run_id, wrapper_pid FROM runs WHERE status='running'").fetchall():
                if not _alive(row["wrapper_pid"]):
                    con.execute("UPDATE runs SET status='interrupted', ended_at=? WHERE run_id=?",
                                (db.now(), row["run_id"]))
            con.commit()
            ids = [r[0] for r in con.execute("SELECT run_id FROM runs WHERE link_status IN ('pending','unlinked') "
                                             "AND status!='running'")]
    return {i: link.link_run(i) for i in ids}


def delete(session=None, project=None, run=None, prompts_only=False):
    with db.connect() as con:
        pks, runs = [], []
        if session:
            pks = [r[0] for r in con.execute("SELECT id FROM sessions WHERE provider_session_id=? OR "
                                             "parent_session_id=?", (session, session))]
        if project:
            pid = ingest.project_id(str(Path(project).resolve()))
            pks = [r[0] for r in con.execute("SELECT id FROM sessions WHERE project_id=?", (pid,))]
            runs = [r[0] for r in con.execute("SELECT run_id FROM runs WHERE project_id=?", (pid,))]
        if run:
            row = con.execute("SELECT session_pk FROM runs WHERE run_id=?", (run,)).fetchone()
            runs = [run]
            pks = [row[0]] if row and row[0] else []
        if prompts_only:
            for pk in pks:
                con.execute("UPDATE prompts SET text_masked=NULL WHERE session_pk=?", (pk,))
        else:
            db.delete_sessions(con, pks, runs)
            if project:
                con.execute("DELETE FROM file_cache WHERE project_id=?", (pid,))
                con.execute("DELETE FROM project_snapshots WHERE project_id=?", (pid,))
                con.execute("DELETE FROM projects WHERE id=?", (pid,))
        con.commit()
    return {"sessions": len(pks), "runs": len(runs)}


# Columns are allow-listed so paths of the machine, raw provider payloads and prompt text stay out.
EXPORT = {
    "runs": "run_id,provider,project_id,profile,policy,requested_model,requested_effort,started_at,ended_at,"
            "exit_code,status,link_status,cli_version,auth_mode,completion,satisfaction,followup_requests",
    "turns": "session_pk,run_id,turn_key,started_at,ended_at,duration_ms,model,effort,status",
    "usage_events": "session_pk,run_id,turn_key,model,input_tokens,cached_tokens,cache_write_tokens,output_tokens,"
                    "reasoning_tokens,total_tokens,measurement_source,data_quality,completeness,at",
    "predictions": "run_id,created_at,scope,method,predictor_version,input_tokens,output_tokens,total_tokens,"
                   "p80_tokens,p95_tokens,confidence,sample_count",
    "task_classifications": "run_id,at,method,model,effort,cache_hit,input_tokens,cached_tokens,output_tokens,"
                            "duration_s,success",
    "tool_events": "session_pk,run_id,turn_key,name,kind,exit_code,is_error,tests_passed,tests_failed",
    "file_events": "session_pk,run_id,turn_key,path,ext,access,lines_added,lines_deleted,read_tokens",
    "benchmarks": "benchmark_id,run_id,prompt_hash,start_commit,model,effort,cli_version,extra_fix_count,success",
}


def export(target, fmt="json", include_prompts=False):
    target = Path(target)
    tables = dict(EXPORT)
    if include_prompts:
        tables["prompts"] = "session_pk,run_id,turn_key,seq,text_masked,at"
    data = {}
    with db.connect() as con:
        for table, columns in tables.items():
            rows = [dict(r) for r in con.execute(f"SELECT {columns} FROM {table}")]
            if table == "file_events":
                rows = [r for r in rows if not r["path"].startswith(("/", "~"))]
            data[table] = rows
    if fmt == "json":
        target.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        paths.private(target)
    else:
        target.mkdir(parents=True, exist_ok=True)
        for table, rows in data.items():
            file = target / f"{table}.csv"
            with open(file, "w", newline="", encoding="utf-8") as handle:
                writer = csv.DictWriter(handle, tables[table].split(","))
                writer.writeheader()
                # Neutralize spreadsheet formulas.
                writer.writerows({k: "'" + v if isinstance(v, str) and v[:1] in "=+-@" else v
                                  for k, v in r.items()} for r in rows)
            paths.private(file)
    return {t: len(r) for t, r in data.items()}


def backup():
    directory = paths.data_dir() / "backups"
    directory.mkdir(exist_ok=True)
    directory.chmod(0o700)
    target = directory / f"tokenguard-{datetime.now():%Y%m%dT%H%M%S}.sqlite3"
    with db.connect() as con:
        copy = sqlite3.connect(target)
        con.backup(copy)
        copy.close()
    paths.private(target)
    return str(target)


def doctor():
    import planner
    config = settings.load()
    result = {"data_dir": str(paths.data_dir()), "tokenizer": tokens.method(),
              "classifier": classifier.preflight(config["classifier"]) or "ok",
              "codex_logs": len(codex.files()), "claude_logs": len(claude.files())}
    for provider in ("codex", "claude"):
        result[provider] = {"path": shutil.which(provider), "auth_env_conflicts": planner.auth_conflicts(provider)}
    with db.connect() as con:
        result["schema_version"] = con.execute("PRAGMA user_version").fetchone()[0]
        result["unlinked_runs"] = con.execute("SELECT COUNT(*) FROM runs WHERE link_status!='linked' "
                                              "AND link_status!='linked_by_prompt'").fetchone()[0]
    return result


def stats():
    with db.connect() as con:
        query = lambda sql: [dict(r) for r in con.execute(sql)]
        return {
            "by_provider_model": query("SELECT provider, model, COUNT(*) calls, SUM(input_tokens) input, "
                                       "SUM(cached_tokens) cached, SUM(output_tokens) output, SUM(total_tokens) total "
                                       "FROM usage_events GROUP BY provider, model"),
            "classifier": query("SELECT method, COUNT(*) n, SUM(total_tokens) tokens, SUM(duration_s) seconds "
                                "FROM task_classifications GROUP BY method")}
