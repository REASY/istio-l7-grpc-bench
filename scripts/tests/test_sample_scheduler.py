"""Regression checks for units and missing Linux accounting counters."""

import runpy
import unittest
from pathlib import Path

interval = runpy.run_path(str(Path(__file__).resolve().parents[1] / "sample-scheduler.py"))["interval"]


class IntervalTests(unittest.TestCase):
    def test_separate_worker_pressure_and_steal_denominators(self):
        task = ("14", "wrk:worker_0")
        before = (0, {"server": {task: (20, 10, 1)}}, {"host": 40}, {"cpu0": (300, 2)})
        after = (2_000_000_000, {"server": {task: (500_000_020, 150_000_010, 7)}},
                 {"host": 200_040}, {"cpu0": (500, 12)})
        row = interval(before, after)
        worker, = row["workers"]["server"]
        self.assertEqual(worker["cpu_pct"], 25)
        self.assertEqual(worker["runqueue_wait_pct"], 7.5)
        self.assertEqual(worker["runqueue_wait_ms"], 150)
        self.assertEqual(row["cpu_psi_some_pct"]["host"], 10)
        self.assertEqual(row["cpu_steal_pct"]["cpu0"], 5)

    def test_missing_counters_are_distinct_from_observed_zero(self):
        task = ("14", "wrk:worker_0")
        before = (0, {"server": {task: None}}, {"host": None}, {"cpu0": (400, 0)})
        after = (1_000_000_000, {"server": {task: (90, 0, 2)}}, {"host": 200}, {"cpu0": (500, 0)})
        row = interval(before, after)
        self.assertIsNone(row["workers"]["server"][0]["runqueue_wait_pct"])
        self.assertIsNone(row["cpu_psi_some_pct"]["host"])
        self.assertEqual(row["cpu_steal_pct"]["cpu0"], 0)
