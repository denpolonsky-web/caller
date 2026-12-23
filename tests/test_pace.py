"""Оставшееся время: часы в проверках свои, поэтому ждать не нужно."""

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

    def test_slow_start_does_not_scare(self):
        self.pace.begin("asr")
        self.now = 50
        self.pace.move("asr", 0.01)
        self.assertLess(self.pace.left(), 70)

    def test_trusts_what_it_sees_and_learns(self):
        self.pace.begin("asr")
        self.now = 50
        self.pace.move("asr", 0.25)  # вдвое медленнее обычного
        self.assertAlmostEqual(self.pace.left(), 160)
        self.now = 200
        self.pace.end("asr")
        self.assertAlmostEqual(self.pace.speed["asr|m"], 0.15)
        self.pace.begin("assemble")
        self.now = 500
        self.assertEqual(self.pace.left(), 0)


if __name__ == "__main__":
    unittest.main()
