import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import planner

class PlannerTest(unittest.TestCase):
    def test_estimate(self):
        e = planner.estimate_tokens(1000, 100, 3, "high")
        self.assertEqual(e["planned_total"], 3900)
        self.assertEqual(e["stress_total"], 7800)
    def test_commands(self):
        self.assertEqual(planner.command(dict(provider="codex",model="test-model",effort="high")), ["codex","--model","test-model","-c",'model_reasoning_effort="high"'])
        self.assertEqual(planner.command(planner.DEFAULT["claude-fast"]), ["claude","--model","haiku"])
        self.assertRaises(ValueError, planner.command, planner.DEFAULT["gpt-fast"])
    def test_auth(self):
        with patch.dict(os.environ, {"OPENAI_API_KEY":"not-a-real-key"}, clear=True):
            self.assertEqual(planner.auth_conflicts("codex"), ["OPENAI_API_KEY"])
    def test_history(self):
        with tempfile.TemporaryDirectory() as d, patch.object(planner, "DB", Path(d)/"db.sqlite3"):
            item = planner.DEFAULT["claude-mid"]
            n = planner.record_start("claude-mid", item, planner.estimate_tokens(100,10,1,"medium"))
            planner.record_end(n, "exit:0", 150, 20)
            self.assertEqual(planner.history()[0]["actual_output"],20)
    def test_limit_no_launch(self):
        import argparse
        args=argparse.Namespace(profile="claude-mid", limit=1, estimate_only=False)
        with patch("builtins.input",side_effect=["2","","",""]), patch("planner.subprocess.run") as call:
            self.assertEqual(planner.run(args),2)
            call.assert_not_called()
    def test_configure(self):
        with tempfile.TemporaryDirectory() as d, patch.object(planner,"CONFIG",Path(d)/"config.json"), patch("sys.argv",["planner.py","configure","gpt-mid","test-model","medium"]):
            self.assertEqual(planner.main(),0)
            self.assertEqual(planner.profiles()["gpt-mid"]["model"],"test-model")
            self.assertEqual(planner.profiles()["gpt-fast"]["model"],"")

if __name__ == "__main__":
    unittest.main()
