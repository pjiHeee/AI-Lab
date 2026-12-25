import argparse
import json
import subprocess
from unittest.mock import patch

import planner
from tokenguard import analyzer, classifier, db, evaluate, predictor, router, runner, settings
from . import fixtures as fx
from .test_telemetry import add_run

CONFIG = settings.DEFAULTS["classifier"]
PROMPT = "로그인 기능을 구현하고 테스트를 추가해줘"


def answer(**changes):
    return dict(classifier.rules(PROMPT), classification_confidence="medium", **changes)


def process(features, tool=False, code=0):
    events = [{"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps(features)}},
              {"type": "turn.completed", "usage": {"input_tokens": 2791, "output_tokens": 102}}]
    if tool:
        events.insert(0, {"type": "item.completed", "item": {"type": "command_execution"}})
    return subprocess.CompletedProcess([], code, "\n".join(map(json.dumps, events)), "")


class ClassifierTest(fx.Isolated):
    def run_with(self, result, prompt=PROMPT):
        with patch.object(classifier, "preflight", return_value=None), \
                patch.object(classifier.subprocess, "run", side_effect=[result]) as call:
            features, info = classifier.classify(prompt, {}, CONFIG)
        return features, info, call

    def test_schema_validation(self):
        classifier.validate(answer())
        for bad in ({**answer(), "complexity": 9}, {**answer(), "extra": 1}, {**answer(), "requires_tests": "yes"},
                    {k: v for k, v in answer().items() if k != "scope"}):
            self.assertRaises(ValueError, classifier.validate, bad)

    def test_model_result_is_cached_and_overhead_recorded(self):
        features, info, call = self.run_with(process(answer(complexity=4)))
        self.assertEqual((info["method"], features["complexity"]), ("llm", 4))
        argv = call.call_args.args[0]
        self.assertIn("--ephemeral", argv)
        self.assertNotIn("--service-tier", argv)
        self.assertEqual(argv[argv.index("-s") + 1], "read-only")
        _, info, call = self.run_with(process(answer()))
        self.assertTrue(info["cache_hit"])
        call.assert_not_called()
        with db.connect() as con:
            rows = con.execute("SELECT method, total_tokens FROM task_classifications ORDER BY id").fetchall()
        self.assertEqual([tuple(r) for r in rows], [("llm", 2893), ("cache", None)])

    def test_prompt_is_masked_and_simple_task_skips_model(self):
        _, _, call = self.run_with(process(answer()), prompt=PROMPT + " password=hunter2hunter2")
        self.assertNotIn("hunter2", call.call_args.kwargs["input"])
        _, info, call = self.run_with(process(answer()), prompt="README 오타 고쳐줘")
        self.assertEqual(info["method"], "rules")
        call.assert_not_called()

    def test_timeout_bad_output_and_tool_use_fall_back_once(self):
        for i, result in enumerate((subprocess.TimeoutExpired("codex", 1), process({"nope": 1}),
                                    process(answer(), tool=True), process(answer(), code=1))):
            _, info, call = self.run_with(result, prompt=f"{PROMPT} {i}")
            self.assertEqual(info["method"], "rules_fallback")
            self.assertEqual(call.call_count, 1)

    def test_no_classifier(self):
        with patch.object(classifier.subprocess, "run") as call:
            classifier.classify(PROMPT, {}, CONFIG, allow_model=False)
        call.assert_not_called()


class AnalyzerTest(fx.Isolated):
    def test_exclusions_symlinks_and_cache(self):
        project = self.root / "proj"
        outside = self.root / "outside"
        for name, text in {"app.py": "x = 1\n" * 10, "tests/test_app.py": "def test(): pass\n",
                           ".env": "KEY=1", "node_modules/a.js": "var a", "model.gguf": "x",
                           "CLAUDE.md": "notes", "skip/me.py": "y = 2", "pyproject.toml": "[project]"}.items():
            (project / name).parent.mkdir(parents=True, exist_ok=True)
            (project / name).write_text(text)
        outside.mkdir()
        (outside / "leak.py").write_text("secret = 1")
        (project / "link.py").symlink_to(outside / "leak.py")
        (project / "linkdir").symlink_to(outside)
        with db.connect() as con:
            first = analyzer.analyze(project, con, ["skip"])
            paths = {r[0] for r in con.execute("SELECT path FROM file_cache")}
            self.assertEqual(paths, {"app.py", "tests/test_app.py", "CLAUDE.md", "pyproject.toml"})
            self.assertEqual(first["languages"], {"python": 11})
            self.assertEqual((first["test_files"], first["claude_md"], first["git"]), (1, True, False))
            with patch.object(analyzer.tokens, "count", side_effect=AssertionError("not cached")):
                self.assertEqual(analyzer.analyze(project, con, ["skip"])["code_tokens_est"],
                                 first["code_tokens_est"])
        small = analyzer.analyze(project, limits=dict(analyzer.LIMITS, files=1))
        self.assertTrue(small["truncated"])


def feats(**changes):
    labels = classifier.rules(PROMPT)
    return dict(predictor.features("codex", "gpt-x", "low", labels,
                                   {"code_tokens_est": 5000, "analyzed_files": 5, "text_tokens_est": 6000}, 20),
                **changes)


class PredictorTest(fx.Isolated):
    def history(self, n, size=1000):
        """n finished runs, one per day, each with a stored pre-run prediction."""
        for i in range(n):
            day = i + 1
            fx.codex_log(self.root, f"s{i}", [fx.codex_turn(f"t{i}", 10, "p", [(size + i * 10, 100)], day=day)],
                         day=day)
            with db.connect() as con:
                add_run(con, f"r{i}", sid=f"s{i}", day=day)
                predictor.save(con, f"r{i}", "turn", feats(), predictor.predict(con, feats(), before=fx.ts(0, day)))
                con.commit()
            from tokenguard import link
            link.link_run(f"r{i}")

    def test_cold_start(self):
        with db.connect() as con:
            p = predictor.predict(con, feats())
        self.assertEqual((p["method"], p["confidence"], p["samples"]), ("cold_start", "low", 0))
        self.assertIsNone(p["p80"])
        self.assertIsNone(p["calls"])
        self.assertEqual(p["total"], p["input"] + p["output"])

    def test_history_thresholds_and_no_future_leak(self):
        self.history(12)
        with db.connect() as con:
            p = predictor.predict(con, feats(), before=fx.ts(0, 28))
            self.assertEqual((p["method"], p["samples"]), ("historical", 12))
            self.assertTrue(1100 <= p["total"] <= 1210)
            self.assertIsNotNone(p["p80"])
            self.assertIsNone(p["p95"])
            self.assertEqual(p["calls"], 1)
            early = predictor.predict(con, feats(), before=fx.ts(0, 3))
            self.assertEqual(early["samples"], 2)
            self.assertEqual(early["method"], "blend")

    def test_predictions_are_immutable(self):
        self.history(1)
        with db.connect() as con:
            with self.assertRaises(Exception):
                con.execute("UPDATE predictions SET total_tokens=1")

    def test_evaluation_is_time_ordered_and_excludes_imported(self):
        self.history(6)
        fx.codex_log(self.root, "imp", [fx.codex_turn("ti", 10, "p", [(9999, 1)], day=7)], day=7)
        with db.connect() as con:
            from tokenguard import ingest
            ingest.ingest_file(con, "codex", self.root / "codex/sessions/2026/01/rollout-imp.jsonl", imported=True)
            seen = []
            original = predictor.predict

            def spy(con_, f, before=None, history=None):
                seen.append((before, [x["started_at"] for x in predictor.samples(con_, before)]))
                return original(con_, f, before, history)
            with patch.object(predictor, "predict", spy):
                report = evaluate.report(con)
        self.assertEqual(report["completed"]["n"], 6)
        self.assertTrue(all(start < before for before, starts in seen for start in starts))
        self.assertEqual(seen[0][1], [])

    def test_metrics(self):
        m = evaluate.metrics([(110, 100), (80, 100)])
        self.assertEqual((m["mae"], m["wape"], m["over_rate"], m["under_rate"]), (15, 0.15, 0.5, 0.5))


class FlowTest(fx.Isolated):
    def args(self, **changes):
        prompt = self.root / "prompt.txt"
        prompt.write_text("README 오타 고쳐줘")
        base = dict(profile="claude-mid", provider=None, classify=False, no_classifier=False, estimate_only=False,
                    policy="auto", scope=None, prompt_file=str(prompt), send_prompt=False, copy=False, resume=None,
                    allow_concurrent=False, limit=None)
        return argparse.Namespace(**dict(base, **changes))

    def test_estimate_only_calls_no_ai(self):
        real = subprocess.run

        def git_only(argv, **kwargs):
            self.assertEqual(argv[0], "git")
            return real(argv, **kwargs)
        with patch.object(subprocess, "run", git_only), \
                patch.object(classifier, "call_model", side_effect=AssertionError), \
                patch.object(runner, "cli_version", return_value="1"), \
                patch("builtins.input", side_effect=AssertionError("must not ask for tokens")):
            self.assertEqual(runner.run(self.args(estimate_only=True)), 0)

    def test_declined_approval_does_not_launch(self):
        with patch.object(runner, "cli_version", return_value="1"), \
                patch.object(runner.shutil, "which", return_value="/bin/claude"), \
                patch.object(planner, "auth_conflicts", return_value=[]), \
                patch.object(runner, "start_run", side_effect=AssertionError), \
                patch("builtins.input", return_value="n"):
            self.assertEqual(runner.run(self.args()), 0)

    def test_approved_run_is_recorded_and_collected(self):
        real = subprocess.run

        def fake_cli(argv, **kwargs):
            if argv[0] != "claude":
                return real(argv, **kwargs)
            self.assertNotIn("--", argv)  # default delivery is manual typing
            sid = argv[argv.index("--session-id") + 1]
            with patch.object(fx, "ts", lambda *_: db.now()):
                fx.claude_log(self.root, sid, prompt="README 오타 고쳐줘")
            return subprocess.CompletedProcess(argv, 0)
        with patch.object(runner, "cli_version", return_value="1"), \
                patch.object(runner.shutil, "which", return_value="/bin/claude"), \
                patch.object(planner, "auth_conflicts", return_value=[]), \
                patch.object(subprocess, "run", fake_cli), \
                patch.object(runner.sys.stdin, "isatty", return_value=False), \
                patch("builtins.input", return_value="y"):
            self.assertEqual(runner.run(self.args()), 0)
        with db.connect() as con:
            run = con.execute("SELECT link_status, status, baseline_v03 FROM runs").fetchone()
            self.assertEqual(tuple(run)[:2], ("linked", "exit:0"))
            self.assertGreater(run[2], 0)
            self.assertEqual(con.execute("SELECT COUNT(*) FROM predictions").fetchone()[0], 2)
            self.assertEqual(con.execute("SELECT COUNT(*) FROM prompts WHERE matches_planned=1").fetchone()[0], 1)

    def test_launch_argv(self):
        claude_item = planner.DEFAULT["claude-mid"]
        self.assertEqual(runner.launch_argv(claude_item, "ID", prompt="-x")[-4:], ["--session-id", "ID", "--", "-x"])
        codex_item = dict(provider="codex", model="m", effort="low")
        self.assertEqual(runner.launch_argv(codex_item, resume="ID")[:2], ["codex", "resume"])

    def test_router(self):
        hard = dict(classifier.rules(PROMPT), complexity=4)
        self.assertEqual(router.recommend(hard, "gpt"), "gpt-high")
        self.assertEqual(router.recommend(hard, "claude", "economy"), "claude-mid")
        self.assertEqual(router.recommend(hard, "claude", "quality"), "claude-max")
