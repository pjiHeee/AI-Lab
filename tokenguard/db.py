"""SQLite schema and migrations. Turn, run and session totals are always derived
from usage_events (one row per provider call id), so they cannot double count."""
import sqlite3
from datetime import datetime, timedelta, timezone
from . import paths

SCHEMA_V1 = """
CREATE TABLE projects(id TEXT PRIMARY KEY, root TEXT NOT NULL, name TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE sessions(id INTEGER PRIMARY KEY, provider TEXT NOT NULL, provider_session_id TEXT NOT NULL,
  parent_session_id TEXT, project_id TEXT, cwd TEXT, cli_version TEXT, originator TEXT, interactive INTEGER,
  auth_mode TEXT NOT NULL DEFAULT 'unknown', source_path TEXT, started_at TEXT, ended_at TEXT,
  imported INTEGER NOT NULL DEFAULT 0, UNIQUE(provider, provider_session_id));
CREATE TABLE runs(run_id TEXT PRIMARY KEY, provider TEXT NOT NULL, project_id TEXT, cwd TEXT, session_pk INTEGER,
  profile TEXT, policy TEXT, requested_model TEXT, requested_effort TEXT, started_at TEXT NOT NULL, ended_at TEXT,
  exit_code INTEGER, status TEXT NOT NULL, link_status TEXT NOT NULL DEFAULT 'pending', requested_session_id TEXT,
  cli_version TEXT, auth_mode TEXT NOT NULL DEFAULT 'unknown', interactive INTEGER NOT NULL DEFAULT 1,
  prompt_delivery TEXT, planned_hash TEXT, completion TEXT NOT NULL DEFAULT 'unknown', satisfaction INTEGER,
  followup_requests INTEGER, baseline_v03 INTEGER);
CREATE TABLE turns(id INTEGER PRIMARY KEY, session_pk INTEGER NOT NULL, run_id TEXT, turn_key TEXT NOT NULL,
  started_at TEXT, ended_at TEXT, duration_ms INTEGER, model TEXT, effort TEXT, status TEXT NOT NULL DEFAULT 'unknown',
  UNIQUE(session_pk, turn_key));
CREATE TABLE prompts(id INTEGER PRIMARY KEY, session_pk INTEGER, run_id TEXT, turn_key TEXT, seq INTEGER NOT NULL,
  hash TEXT NOT NULL, text_masked TEXT, tokens_est INTEGER, matches_planned INTEGER, at TEXT,
  UNIQUE(session_pk, turn_key, seq));
CREATE TABLE usage_events(id INTEGER PRIMARY KEY, provider TEXT NOT NULL, event_id TEXT NOT NULL,
  session_pk INTEGER NOT NULL, run_id TEXT, turn_key TEXT, model TEXT,
  input_tokens INTEGER, cached_tokens INTEGER, cache_write_tokens INTEGER, output_tokens INTEGER,
  reasoning_tokens INTEGER, total_tokens INTEGER, raw_usage TEXT, measurement_source TEXT NOT NULL,
  data_quality TEXT NOT NULL, completeness TEXT NOT NULL, at TEXT, UNIQUE(provider, event_id));
CREATE INDEX usage_by_session ON usage_events(session_pk, turn_key);
CREATE INDEX usage_by_run ON usage_events(run_id);
CREATE TABLE file_events(id INTEGER PRIMARY KEY, session_pk INTEGER NOT NULL, run_id TEXT, turn_key TEXT,
  event_id TEXT NOT NULL, path TEXT NOT NULL, ext TEXT, access TEXT NOT NULL, lines_added INTEGER,
  lines_deleted INTEGER, read_start INTEGER, read_lines INTEGER, read_tokens INTEGER, UNIQUE(session_pk, event_id, path));
CREATE TABLE tool_events(id INTEGER PRIMARY KEY, session_pk INTEGER NOT NULL, run_id TEXT, turn_key TEXT,
  event_id TEXT NOT NULL, name TEXT NOT NULL, kind TEXT NOT NULL, exit_code INTEGER, is_error INTEGER,
  tests_passed INTEGER, tests_failed INTEGER, UNIQUE(session_pk, event_id));
CREATE TABLE project_snapshots(id INTEGER PRIMARY KEY, run_id TEXT, project_id TEXT NOT NULL, phase TEXT NOT NULL,
  at TEXT NOT NULL, data TEXT NOT NULL);
CREATE TABLE file_cache(project_id TEXT NOT NULL, path TEXT NOT NULL, size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL,
  tokens INTEGER NOT NULL, lines INTEGER NOT NULL, method TEXT NOT NULL, PRIMARY KEY(project_id, path));
CREATE TABLE task_classifications(id INTEGER PRIMARY KEY, run_id TEXT, at TEXT NOT NULL, prompt_hash TEXT NOT NULL,
  method TEXT NOT NULL, features TEXT NOT NULL, model TEXT, effort TEXT, cache_hit INTEGER NOT NULL DEFAULT 0,
  input_tokens INTEGER, cached_tokens INTEGER, output_tokens INTEGER, total_tokens INTEGER, duration_s REAL,
  tool_used INTEGER, success INTEGER NOT NULL, error TEXT);
CREATE TABLE classifier_cache(key TEXT PRIMARY KEY, features TEXT NOT NULL, model TEXT NOT NULL,
  prompt_version TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE predictions(id INTEGER PRIMARY KEY, run_id TEXT, created_at TEXT NOT NULL, scope TEXT NOT NULL,
  method TEXT NOT NULL, predictor_version TEXT NOT NULL, input_tokens INTEGER, output_tokens INTEGER,
  total_tokens INTEGER NOT NULL, low_tokens INTEGER, high_tokens INTEGER, p80_tokens INTEGER, p95_tokens INTEGER,
  model_calls REAL, duration_s REAL, confidence TEXT NOT NULL, sample_count INTEGER NOT NULL, features TEXT NOT NULL);
CREATE TRIGGER predictions_immutable BEFORE UPDATE ON predictions
  BEGIN SELECT RAISE(ABORT, 'predictions are immutable'); END;
CREATE TABLE ingested_files(path TEXT PRIMARY KEY, size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, at TEXT NOT NULL);
CREATE TABLE benchmarks(benchmark_id TEXT NOT NULL, run_id TEXT NOT NULL, prompt_hash TEXT NOT NULL,
  start_commit TEXT, model TEXT, effort TEXT, cli_version TEXT, extra_fix_count INTEGER, success INTEGER,
  PRIMARY KEY(benchmark_id, run_id));
"""
MIGRATIONS = [SCHEMA_V1, "ALTER TABLE runs ADD COLUMN wrapper_pid INTEGER;"]


class Connection(sqlite3.Connection):
    def __exit__(self, *args):
        try:
            return super().__exit__(*args)
        finally:
            self.close()


def now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def db_path():
    return paths.data_dir() / "tokenguard.sqlite3"


def connect():
    path = db_path()
    con = sqlite3.connect(path, timeout=20, factory=Connection)
    paths.private(path)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA secure_delete=ON")
    version = con.execute("PRAGMA user_version").fetchone()[0]
    if version > len(MIGRATIONS):
        con.close()
        raise RuntimeError("database was created by a newer Token Guard")
    for number in range(version, len(MIGRATIONS)):
        con.executescript(f"BEGIN IMMEDIATE;{MIGRATIONS[number]}PRAGMA user_version={number + 1};COMMIT;")
    return con


def insert(con, table, values, conflict="IGNORE"):
    keys = list(values)
    return con.execute(f"INSERT OR {conflict} INTO {table}({','.join(keys)}) VALUES({','.join('?' * len(keys))})",
                       [values[k] for k in keys])


def delete_sessions(con, session_pks, run_ids=()):
    run_ids = set(run_ids)
    for pk in session_pks:
        run_ids.update(r[0] for r in con.execute("SELECT run_id FROM runs WHERE session_pk=?", (pk,)))
        for table in ("turns", "prompts", "usage_events", "file_events", "tool_events"):
            con.execute(f"DELETE FROM {table} WHERE session_pk=?", (pk,))
        con.execute("DELETE FROM ingested_files WHERE path=(SELECT source_path FROM sessions WHERE id=?)", (pk,))
        con.execute("DELETE FROM sessions WHERE id=?", (pk,))
    for run_id in run_ids:
        for table in ("runs", "predictions", "task_classifications", "project_snapshots", "benchmarks", "prompts"):
            con.execute(f"DELETE FROM {table} WHERE run_id=?", (run_id,))


def purge_expired(con, days):
    """Retention: remove whole sessions and runs older than the limit, and old cache rows."""
    if not days or days < 0:
        return 0
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat().replace("+00:00", "Z")
    pks = [r[0] for r in con.execute("SELECT id FROM sessions WHERE COALESCE(ended_at, started_at) < ?", (cutoff,))]
    runs = [r[0] for r in con.execute("SELECT run_id FROM runs WHERE started_at < ?", (cutoff,))]
    delete_sessions(con, pks, runs)
    con.execute("DELETE FROM classifier_cache WHERE created_at < ?", (cutoff,))
    con.execute("DELETE FROM task_classifications WHERE at < ?", (cutoff,))
    return len(pks) + len(runs)
