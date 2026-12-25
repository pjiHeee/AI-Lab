import json
import shutil
import sqlite3
from unittest.mock import patch

from tokenguard import admin, db, ingest, link, masking, predictor, settings
from tokenguard.collectors import claude, codex
from . import fixtures as fx


def add_run(con, run_id, provider="codex", start=0, end=600, cwd="/proj", sid=None, planned=None, day=1):
    db.insert(con, "runs", {"run_id": run_id, "provider": provider, "cwd": cwd, "started_at": fx.ts(start, day),
                            "ended_at": fx.ts(end, day), "status": "exit:0", "requested_session_id": sid,
                            "planned_hash": planned})
    con.commit()


class MaskingTest(fx.Isolated):
    def test_secrets_are_masked(self):
        secrets = ["sk-abcdefghijklmnop1234", "ghp_abcdefghijklmnopqrstuvwx", "hunter2hunter2",
                   "me@example.com", "s3cr3tpass"]
        text = (f"key {secrets[0]} {secrets[1]} password={secrets[2]} {secrets[3]} "
                f"postgres://u:{secrets[4]}@db/x")
        masked = masking.mask(text)
        for value in secrets:
            self.assertNotIn(value, masked)
        self.assertEqual(masking.mask("토큰 사용량을 줄여줘"), "토큰 사용량을 줄여줘")

    def test_stored_prompt_is_masked_and_can_be_disabled(self):
        path = fx.claude_log(self.root, "s1", prompt="use sk-abcdefghijklmnop1234")
        with db.connect() as con:
            ingest.ingest_file(con, "claude", path)
            text = con.execute("SELECT text_masked FROM prompts").fetchone()[0]
        self.assertEqual(text, "use [API_KEY]")
        settings.save(dict(settings.load(), prompt_logging=False))
        other = fx.claude_log(self.root, "s2", prompt="private words")
        with db.connect() as con:
            pk = ingest.ingest_file(con, "claude", other)
            row = con.execute("SELECT text_masked, hash FROM prompts WHERE session_pk=?", (pk,)).fetchone()
        self.assertIsNone(row[0])
        self.assertTrue(row[1])


class CollectorTest(fx.Isolated):
    def test_codex_parse_and_normalization(self):
        path = fx.codex_log(self.root, "a", [fx.codex_turn("t1", 10, "hi", [(100, 10), (200, 20)],
                                                           command="pytest", output="Ran 5 tests\nOK")])
        session = codex.parse(path)
        self.assertEqual(len(session["usage"]), 2)  # token_count duplicates are not added
        first = session["usage"][0]
        self.assertEqual((first["input_tokens"], first["cached_tokens"], first["total_tokens"]), (100, 50, 110))
        self.assertEqual(session["auth_mode"], "subscription")
        self.assertEqual(session["files"], [])  # 'unknown' commands are not guessed to be reads
        self.assertEqual((session["tools"][0]["tests_passed"], session["tools"][0]["tests_failed"]), (5, 0))
        self.assertNotIn("SYSTEM", json.dumps(session))

    def test_codex_cumulative_fallback(self):
        def count(total, last):
            return {"type": "event_msg", "timestamp": fx.ts(1), "payload": {"type": "token_count", "info": {
                "total_token_usage": {"total_tokens": total, "input_tokens": total},
                "last_token_usage": {"total_tokens": last, "input_tokens": last, "output_tokens": 0}}}}
        path = fx.write(self.root / "codex/sessions/x.jsonl", [count(100, 100), count(100, 100), count(250, 150)])
        usage = codex.parse(path)["usage"]
        self.assertEqual([u["input_tokens"] for u in usage], [100, 150])
        self.assertEqual(usage[0]["quality"], "derived")

    def test_missing_values_stay_null(self):
        event = {"type": "token_usage_record", "timestamp": fx.ts(1),
                 "payload": {"response_id": "r", "turn_id": "t", "usage": {"output_tokens": 0}}}
        usage = codex.parse(fx.write(self.root / "codex/sessions/y.jsonl", [event]))["usage"][0]
        self.assertIsNone(usage["input_tokens"])
        self.assertIsNone(usage["total_tokens"])
        self.assertEqual(usage["output_tokens"], 0)
        self.assertEqual(usage["completeness"], "partial")

    def test_claude_parse(self):
        session = claude.parse(fx.claude_log(self.root, "s1"))
        self.assertEqual(len(session["prompts"]), 1)  # commands and tool results are not prompts
        self.assertEqual(len(session["usage"]), 4)  # repeated lines of one request count once
        usage = session["usage"][0]
        self.assertEqual((usage["input_tokens"], usage["cached_tokens"], usage["total_tokens"]), (152, 100, 182))
        self.assertEqual(usage["reasoning_tokens"], 10)
        read, edit = session["files"]
        self.assertEqual((read["path"], read["access"], read["read_lines"]), ("a.py", "read", 1))
        self.assertGreater(read["read_tokens"], 0)
        self.assertEqual((edit["access"], edit["lines_added"], edit["lines_deleted"]), ("edit", 2, 1))
        test = [t for t in session["tools"] if t["kind"] == "test"][0]
        self.assertEqual((test["tests_passed"], test["tests_failed"]), (3, 1))
        self.assertEqual(session["turns"]["p1"]["status"], "completed")
        dumped = json.dumps(session)
        for hidden in ("HIDDEN", "BODY", "x = 2"):
            self.assertNotIn(hidden, dumped)

    def test_reingest_does_not_double_count(self):
        path = fx.claude_log(self.root, "s1")
        with db.connect() as con:
            for force in (True, True, False):
                ingest.ingest_file(con, "claude", path, force=force)
            row = con.execute("SELECT COUNT(*), SUM(total_tokens) FROM usage_events").fetchone()
            tools = con.execute("SELECT COUNT(*) FROM tool_events").fetchone()[0]
        self.assertEqual(tuple(row), (4, 728))
        self.assertEqual(tools, 3)

    def test_subagent_usage_counts_once_in_parent_turn(self):
        parent = fx.codex_log(self.root, "p", [fx.codex_turn("t1", 10, "go", [(100, 10)])])
        child_turn = fx.codex_turn("t1", 12, "sub", [(50, 5)])
        for event in child_turn:
            if event["type"] == "token_usage_record":
                event["payload"]["response_id"] = "child-resp"
        child = fx.codex_log(self.root, "c", [child_turn], parent_thread_id="p")
        with db.connect() as con:
            pk = ingest.ingest_file(con, "codex", parent)
            ingest.ingest_file(con, "codex", child)
            self.assertEqual(predictor.turn_usage(con, pk, "t1")["t"], 165)


class LinkTest(fx.Isolated):
    def test_concurrent_sessions_are_ambiguous_unless_prompt_matches(self):
        fx.codex_log(self.root, "a", [fx.codex_turn("ta", 10, "first task", [(100, 10)])])
        fx.codex_log(self.root, "b", [fx.codex_turn("tb", 12, "second task", [(900, 90)])])
        fx.codex_log(self.root, "other", [fx.codex_turn("to", 13, "elsewhere", [(1, 1)])], cwd="/else")
        with db.connect() as con:
            add_run(con, "r1")
        self.assertEqual(link.link_run("r1"), "ambiguous")
        with db.connect() as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM usage_events").fetchone()[0], 0)
            add_run(con, "r2", planned=masking.prompt_hash("second task"))
        self.assertEqual(link.link_run("r2"), "linked_by_prompt")
        with db.connect() as con:
            total = con.execute("SELECT SUM(total_tokens) FROM usage_events WHERE run_id='r2'").fetchone()[0]
            self.assertEqual(total, 990)

    def test_resume_attributes_only_new_turns(self):
        fx.codex_log(self.root, "a", [fx.codex_turn("old", 10, "before", [(100, 10)]),
                                      fx.codex_turn("new", 100, "after", [(300, 30)])])
        with db.connect() as con:
            add_run(con, "r1", start=90, end=200, sid="a")
        self.assertEqual(link.link_run("r1"), "linked")
        with db.connect() as con:
            run = con.execute("SELECT SUM(total_tokens) FROM usage_events WHERE run_id='r1'").fetchone()[0]
            session = con.execute("SELECT SUM(total_tokens) FROM usage_events").fetchone()[0]
        self.assertEqual((run, session), (330, 440))

    def test_claude_links_by_session_id_and_records_prompt_match(self):
        fx.claude_log(self.root, "mine")
        fx.claude_log(self.root, "someone-else")
        with db.connect() as con:
            add_run(con, "r1", "claude", sid="mine", planned=masking.prompt_hash("planned differently"))
        self.assertEqual(link.link_run("r1"), "linked")
        with db.connect() as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM sessions").fetchone()[0], 1)
            self.assertEqual(con.execute("SELECT matches_planned FROM prompts").fetchone()[0], 0)

    def test_unlinked_run_can_be_reprocessed(self):
        with db.connect() as con:
            add_run(con, "r1")
        self.assertEqual(admin.collect(), {"r1": "unlinked"})
        fx.codex_log(self.root, "a", [fx.codex_turn("t", 10, "x", [(1, 1)])])
        self.assertEqual(admin.collect(), {"r1": "linked"})


    def test_older_external_session_is_not_claimed(self):
        fx.codex_log(self.root, "ext", [fx.codex_turn("t", 100, "someone else", [(5, 5)])])
        with db.connect() as con:
            add_run(con, "r1", start=50, end=200, planned=masking.prompt_hash("mine"))
        self.assertEqual(link.link_run("r1"), "unlinked")

    def test_run_of_a_killed_wrapper_is_recovered(self):
        fx.codex_log(self.root, "a", [fx.codex_turn("t", 10, "x", [(1, 1)])])
        with db.connect() as con:
            add_run(con, "r1")
            con.execute("UPDATE runs SET status='running', ended_at=NULL, wrapper_pid=999999999")
            con.commit()
        self.assertEqual(admin.collect(), {"r1": "linked"})


class AdminTest(fx.Isolated):
    def test_dry_run_stores_nothing_then_apply(self):
        fx.codex_log(self.root, "a", [fx.codex_turn("t", 10, "x", [(1, 1)])])
        settings.save(dict(settings.load(), retention_days=0))
        self.assertEqual(admin.import_history()["codex"]["new_sessions"], 1)
        with db.connect() as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM sessions").fetchone()[0], 0)
        admin.import_history(apply=True)
        with db.connect() as con:
            self.assertEqual(con.execute("SELECT imported FROM sessions").fetchone()[0], 1)

    def test_delete_export_retention_and_permissions(self):
        fx.claude_log(self.root, "s1", prompt="secret plan")
        with db.connect() as con:
            add_run(con, "r1", "claude", sid="s1")
        link.link_run("r1")
        out = self.root / "out.json"
        admin.export(out)
        text = out.read_text()
        self.assertNotIn("secret plan", text)
        self.assertNotIn("/proj", text)
        self.assertEqual(db.db_path().stat().st_mode & 0o777, 0o600)
        self.assertEqual((self.root / "data").stat().st_mode & 0o777, 0o700)
        self.assertEqual(admin.delete(session="s1"), {"sessions": 1, "runs": 0})
        with db.connect() as con:
            for table in ("sessions", "runs", "usage_events", "prompts", "tool_events", "file_events"):
                self.assertEqual(con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0, table)
        fx.claude_log(self.root, "s2")
        with db.connect() as con:
            ingest.ingest_file(con, "claude", self.root / "claude/projects/-proj/s2.jsonl")
            self.assertEqual(db.purge_expired(con, 1), 1)


class MigrationTest(fx.Isolated):
    def test_schema_is_versioned_and_data_survives_reopen(self):
        with db.connect() as con:
            add_run(con, "keep")
        with db.connect() as con:
            self.assertEqual(con.execute("PRAGMA user_version").fetchone()[0], len(db.MIGRATIONS))
            self.assertEqual(con.execute("SELECT run_id FROM runs").fetchone()[0], "keep")

    def test_next_migration_keeps_rows_and_newer_db_is_refused(self):
        with db.connect() as con:
            add_run(con, "keep")
        with patch.object(db, "MIGRATIONS", db.MIGRATIONS + ["CREATE TABLE extra(x);"]):
            with db.connect() as con:
                self.assertEqual(con.execute("SELECT COUNT(*) FROM runs").fetchone()[0], 1)
        with self.assertRaises(RuntimeError):
            db.connect()

    def test_v03_database_is_untouched(self):
        import planner
        old = self.root / "dev_sessions.sqlite3"
        with patch.object(planner, "DB", old):
            planner.record_start("claude-mid", planner.DEFAULT["claude-mid"],
                                 planner.estimate_tokens(10, 10, 1, "low"))
            before = old.read_bytes()
            with db.connect():
                pass
            self.assertEqual(old.read_bytes(), before)
            self.assertEqual(len(planner.history()), 1)
