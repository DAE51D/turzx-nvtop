"""Idle blanking: the panel goes dark while the GPU is quiet and comes back the
moment it does work. Covers the decision logic, the utilisation accessor on
State, and the [idle] config wiring."""

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from turzx_nvtop.config import Config  # noqa: E402
from turzx_nvtop.idle import IdlePolicy  # noqa: E402
from turzx_nvtop.source import State  # noqa: E402


class IdlePolicyTest(unittest.TestCase):
    def policy(self, **kw):
        defaults = dict(
            below_pct=5.0, above_pct=15.0, after_seconds=120.0, stale_seconds=60.0
        )
        defaults.update(kw)
        return IdlePolicy(**defaults)

    def test_busy_gpu_keeps_the_panel_on(self):
        p = self.policy()
        self.assertFalse(p.update(0.0, 80.0, 1.0))

    def test_quiet_gpu_blanks_after_the_quiet_period(self):
        p = self.policy(after_seconds=10.0)
        self.assertFalse(p.update(0.0, 0.0, 0.5))
        self.assertFalse(p.update(5.0, 0.0, 0.5))
        self.assertTrue(p.update(10.0, 0.0, 0.5))

    def test_exactly_at_the_quiet_threshold_counts_as_quiet(self):
        p = self.policy(below_pct=5.0, above_pct=15.0, after_seconds=10.0)
        self.assertFalse(p.update(0.0, 5.0, 0.5))
        self.assertTrue(p.update(10.0, 5.0, 0.5))

    def test_wakes_at_once_above_the_wake_threshold(self):
        p = self.policy(after_seconds=0.0)
        self.assertTrue(p.update(0.0, 0.0, 0.5))  # idle at once
        self.assertFalse(p.update(1.0, 20.0, 0.5))  # work shows up -> on at once

    def test_exactly_at_the_wake_threshold_does_not_wake(self):
        p = self.policy(after_seconds=0.0, below_pct=5.0, above_pct=15.0)
        self.assertTrue(p.update(0.0, 0.0, 0.5))
        self.assertTrue(p.update(1.0, 15.0, 0.5))  # 15 == above -> band, stays blank

    def test_the_band_between_thresholds_holds_the_state(self):
        p = self.policy(after_seconds=0.0)
        self.assertTrue(p.update(0.0, 0.0, 0.5))
        self.assertTrue(p.update(1.0, 8.0, 0.5))  # ambient 8%: stay blank
        p2 = self.policy()
        self.assertFalse(p2.update(0.0, 80.0, 0.5))
        self.assertFalse(p2.update(1.0, 8.0, 0.5))  # ambient while on: stay on

    def test_a_wake_resets_the_quiet_timer(self):
        p = self.policy(after_seconds=10.0)
        p.update(0.0, 0.0, 0.5)  # quiet_since = 0
        p.update(5.0, 80.0, 0.5)  # wake -> timer resets
        self.assertFalse(p.update(15.0, 0.0, 0.5))  # quiet restarts at 15
        self.assertFalse(p.update(24.0, 0.0, 0.5))  # only 9 s quiet -> not yet
        self.assertTrue(p.update(25.0, 0.0, 0.5))  # 10 s quiet -> blank

    def test_no_data_holds_what_is_shown(self):
        p = self.policy()
        self.assertFalse(
            p.update(0.0, None, None)
        )  # never had a sample: on (NO DATA is visible)
        p = self.policy(after_seconds=0.0)
        self.assertTrue(p.update(0.0, 0.0, 0.5))  # blanked
        self.assertTrue(
            p.update(1.0, None, None)
        )  # nvstats vanished: stay dark (burn-in safe)

    def test_stale_data_never_drives_the_decision(self):
        p = self.policy(after_seconds=0.0, stale_seconds=30.0)
        self.assertTrue(p.update(0.0, 0.0, 0.5))
        self.assertTrue(p.update(1.0, 0.0, 99.0))  # sample 99 s old: hold blank
        p2 = self.policy(stale_seconds=30.0)
        self.assertFalse(p2.update(0.0, 0.0, 99.0))  # stale alone never blanks
        self.assertFalse(p2.idle)
        p3 = self.policy(after_seconds=5.0, stale_seconds=30.0)
        self.assertFalse(
            p3.update(0.0, 0.0, 99.0)
        )  # stale: hold, and do not count quiet time
        self.assertFalse(p3.update(6.0, 0.0, 0.5))  # fresh again: quiet restarts at 6
        self.assertTrue(p3.update(11.0, 0.0, 0.5))  # 5 s of genuine quiet -> blank


class StateUtilNow(unittest.TestCase):
    def limits_state(self):
        return State({"power_max_w": 120, "temp_max_c": 100}, 10)

    def test_no_sample_is_none(self):
        util, age = self.limits_state().util_now()
        self.assertIsNone(util)
        self.assertIsNone(age)

    def test_reports_the_busiest_accelerator_and_its_age(self):
        st = self.limits_state()
        st.push({"gpu": {"util": 40}, "npu": {"util": 10}, "sys": {}})
        util, age = st.util_now()
        self.assertEqual(util, 40.0)
        self.assertGreaterEqual(age, 0.0)
        st.push({"gpu": {"util": 5}, "npu": {"util": 70}, "sys": {}})
        self.assertEqual(st.util_now()[0], 70.0)

    def test_missing_utilisation_is_none(self):
        st = self.limits_state()
        st.push({"gpu": {}, "sys": {}})
        self.assertIsNone(st.util_now()[0])


class IdleConfigTest(unittest.TestCase):
    def write_config(self, text):
        fd, path = tempfile.mkstemp(suffix=".ini")
        with os.fdopen(fd, "w") as f:
            f.write(text)
        self.addCleanup(os.unlink, path)
        return path

    def test_idle_defaults_are_on(self):
        cfg = Config(self.write_config(""))
        self.assertTrue(cfg.b("idle", "enabled"))
        self.assertEqual(cfg.f("idle", "below_pct"), 5.0)
        self.assertEqual(cfg.f("idle", "above_pct"), 15.0)
        self.assertEqual(cfg.f("idle", "after_seconds"), 120.0)
        self.assertEqual(cfg.f("idle", "stale_seconds"), 60.0)

    def test_a_file_can_turn_idle_mode_off_and_tune_it(self):
        cfg = Config(self.write_config("[idle]\nenabled = no\nbelow_pct = 2\n"))
        self.assertFalse(cfg.b("idle", "enabled"))
        self.assertEqual(cfg.f("idle", "below_pct"), 2.0)
        self.assertEqual(
            cfg.f("idle", "above_pct"), 15.0
        )  # untouched keys keep defaults


if __name__ == "__main__":
    unittest.main()
