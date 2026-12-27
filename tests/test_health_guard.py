import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import health_guard as hg


class HealthGuardTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 26, 8, 0, tzinfo=timezone.utc)  # 16:00 BJ
        self.ok_rec = {
            "last_run_bj": "2026-12-26 14:05:17",
            "success": 1,
            "failed": 0,
            "lottery_failed": False,
            "result": "ALREADY_CLAIMED",
        }

    def test_success_today_never_alerts(self):
        alert, reason, state = hg.decide_alert(self.ok_rec, {}, now=self.now)
        self.assertFalse(alert)
        self.assertEqual(reason, "claimed today")
        self.assertEqual(state["last_ok_date"], "2026-12-26")

    def test_yesterday_success_but_no_run_today_alerts_once(self):
        rec = dict(self.ok_rec, last_run_bj="2026-12-25 14:05:17")
        alert, reason, state = hg.decide_alert(rec, {}, now=self.now)
        self.assertTrue(alert)
        self.assertEqual(reason, "no successful run today")
        self.assertEqual(state["alert_date"], "2026-12-26")
        again, _, _ = hg.decide_alert(rec, state, now=self.now)
        self.assertFalse(again)

    def test_alert_dedup_even_if_later_run_fails(self):
        rec = dict(self.ok_rec, success=0, failed=1, result="ERROR")
        state = {"alert_date": "2026-12-26"}
        alert, _, _ = hg.decide_alert(rec, state, now=self.now)
        self.assertFalse(alert)

    def test_wait_before_threshold_for_missed_runs(self):
        rec = dict(self.ok_rec, last_run_bj="2026-12-25 14:05:17")
        early = datetime(2026, 12, 26, 2, 0, tzinfo=timezone.utc)  # 10:00 BJ
        alert, reason, _ = hg.decide_alert(rec, {}, now=early)
        self.assertFalse(alert)
        self.assertEqual(reason, "waiting for scheduled runs")

    def test_explicit_failure_alerts_before_threshold(self):
        rec = dict(self.ok_rec, success=0, failed=1, result="ERROR")
        early = datetime(2026, 12, 26, 2, 0, tzinfo=timezone.utc)  # 10:00 BJ
        alert, reason, state = hg.decide_alert(rec, {}, now=early)
        self.assertTrue(alert)
        self.assertEqual(reason, "last run failed")
        self.assertEqual(state["alert_date"], "2026-12-26")

    def test_main_writes_guard_state_without_duplicate_alerts(self):
        # 固定「现在」为北京时间 2026-12-26 16:00；否则早上（<12 点）运行时，
        # 未到告警阈值会静默，测试随真实时钟变成偶发失败。
        fixed_now = datetime(2026, 12, 26, 16, 0, tzinfo=hg.BJ)
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            (cwd / "last-run.json").write_text(
                json.dumps(dict(self.ok_rec, last_run_bj="2026-12-25 14:05:17")),
                encoding="utf-8",
            )
            old_cwd = Path.cwd()
            try:
                os.chdir(cwd)
                with patch.dict("os.environ", {"FEISHU_WEBHOOK": "https://example.invalid/hook"}), \
                     patch.object(hg, "now_bj", return_value=fixed_now), \
                     patch.object(hg, "send_feishu", return_value=True) as send:
                    self.assertEqual(hg.main([]), 0)
                    self.assertEqual(hg.main([]), 0)
                self.assertEqual(send.call_count, 1)
                state = json.loads((cwd / ".guard-state.json").read_text(encoding="utf-8"))
                self.assertEqual(state["alert_date"], "2026-12-26")
            finally:
                os.chdir(old_cwd)


if __name__ == "__main__":
    unittest.main()
