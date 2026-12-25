from pathlib import Path
from unittest.mock import patch

from streamlit.testing.v1 import AppTest

import core
import planner
from . import fixtures as fx
from .test_predict import PredictorTest

APP = str(Path(__file__).resolve().parent.parent / "app.py")


class DashboardTest(fx.Isolated):
    def render(self):
        with patch.object(core, "DB", self.root / "api.sqlite3"), patch.object(planner, "DB", self.root / "v03.db"):
            app = AppTest.from_file(APP, default_timeout=60).run()
        self.assertFalse(app.exception, [e.value for e in app.exception])
        return app

    def test_empty_shows_no_invented_data(self):
        messages = [i.value for i in self.render().info]
        self.assertTrue(any("아직 없습니다" in m for m in messages))

    def test_with_measurements(self):
        PredictorTest.history(self, 3)
        app = self.render()
        self.assertTrue(any("Usage Overview" == t.label for t in app.tabs))
        self.assertGreater(len(app.dataframe), 8)
