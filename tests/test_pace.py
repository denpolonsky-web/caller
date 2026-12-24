"""Тесты pace с подставными часами."""

import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from protokol import pace  # noqa: E402


class TestPace(unittest.TestCase):
    def setUp(self):
        self.now = 0.0
        usual = {"asr|m": 0.1, "voices|exact": 0.1, "assemble|": 0.01}
        with mock.patch.object(pace, "read_json", return_value=usual):
            self.pace = pace.Pace(1000, {"asr": "m", "voices": "exact", "assemble": ""}, clock=lambda: self.now)

    def test_parallel_steps_count_once(self):
        self.assertAlmostEqual(self.pace.left(), 110)
        self.pace.begin("asr"), self.pace.begin("voices")
        self.now = 50
        self.assertAlmostEqual(self.pace.left(), 60)

    def test_voices_alone_are_counted(self):
        with mock.patch.object(pace, "read_json", return_value={"voices|fast": 0.02}):
            again = pace.Pace(1000, {"voices": "fast"}, clock=lambda: self.now)
        self.assertAlmostEqual(again.left(), 20)

    def test_slow_start(self):
        self.pace.begin("asr")
        self.now = 50
        self.pace.move("asr", 0.01)
        self.assertLess(self.pace.left(), 70)

    def test_updates_speed(self):
        self.pace.begin("asr")
        self.now = 50
        self.pace.move("asr", 0.25)
        self.assertAlmostEqual(self.pace.left(), 160)
        self.now = 200
        self.pace.end("asr")
        self.assertAlmostEqual(self.pace.speed["asr|m"], 0.15)
        self.pace.begin("assemble")
        self.now = 500
        self.assertEqual(self.pace.left(), 0)

    def test_forecast_for_files(self):
        speed = {"asr|m|auto": 0.05, "voices|exact": 0.02, "import|": 0.001, "audio|file": 0.002, "assemble|file": 0.003}
        with mock.patch.object(pace, "read_json", return_value=speed):
            start, rate = pace.forecast("m", "auto", "exact")
        self.assertEqual(start, pace.START)
        self.assertAlmostEqual(rate, 0.056)  # голоса идут вместе с речью и ждать не заставляют

    def test_files_have_their_own_speed(self):
        self.assertEqual(pace.usual({"audio|": 1.0}, "audio", "file"), pace.FILE["audio"])
        self.assertEqual(pace.usual({"audio|file": 0.5}, "audio", "file"), 0.5)


if __name__ == "__main__":
    unittest.main()
