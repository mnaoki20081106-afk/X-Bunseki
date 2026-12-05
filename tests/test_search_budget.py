import unittest
from datetime import datetime, timedelta, timezone

import search_budget as sb

T0 = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
KW = [f"k{i}" for i in range(20)]
VIRAL = [f"v{i}" for i in range(8)]


class SearchBudgetTests(unittest.TestCase):
    def mature(self):
        return {"account": "a", "since": (T0 - timedelta(days=5)).isoformat(),
                "day": T0.date().isoformat(), "used_today": 0, "cursor": 0}

    def test_rotation_covers_every_group_without_repeats(self):
        state, seen = self.mature(), []
        for _ in range(2):
            kw, vir, state, _ = sb.plan(KW, VIRAL, state, "a", now=T0, per_run=10)
            seen += kw
            self.assertEqual(len(vir), 8)
        self.assertEqual(sorted(seen), sorted(KW))

    def test_new_account_ramps_up(self):
        kw, _, state, _ = sb.plan(KW, VIRAL, {}, "new", now=T0, per_run=10)
        self.assertEqual(len(kw), 5)
        later = T0 + timedelta(hours=30)
        kw, _, _, _ = sb.plan(KW, VIRAL, state, "new", now=later, per_run=10)
        self.assertEqual(len(kw), 8)
        kw, _, _, _ = sb.plan(KW, VIRAL, state, "new", now=T0 + timedelta(days=3), per_run=10)
        self.assertEqual(len(kw), 10)

    def test_account_change_resets_ramp_and_cursor(self):
        state = self.mature() | {"cursor": 7, "used_today": 900}
        kw, _, state, _ = sb.plan(KW, VIRAL, state, "other", now=T0, per_run=10)
        self.assertEqual(len(kw), 5)
        self.assertEqual(kw[0], "k0")
        self.assertEqual(state["used_today"], 0)

    def test_daily_cap_shrinks_then_keeps_minimal_discovery(self):
        state = self.mature() | {"used_today": 1495}
        kw, vir, _, _ = sb.plan(KW, VIRAL, state, "a", now=T0, daily_budget=1500)
        self.assertEqual((kw, len(vir)), ([], 5))
        state = self.mature() | {"used_today": 1600}
        kw, vir, _, note = sb.plan(KW, VIRAL, state, "a", now=T0, daily_budget=1500)
        self.assertEqual((kw, len(vir)), ([], 2))
        self.assertIn("used up", note)
        state = self.mature() | {"used_today": 1490}
        kw, vir, _, _ = sb.plan(KW, VIRAL, state, "a", now=T0, daily_budget=1500)
        self.assertEqual((len(kw), len(vir)), (2, 8))

    def test_new_day_resets_usage(self):
        state = self.mature() | {"used_today": 1600}
        kw, _, state, _ = sb.plan(KW, VIRAL, state, "a", now=T0 + timedelta(days=1), daily_budget=1500, per_run=10)
        self.assertEqual(len(kw), 10)
        self.assertEqual(state["used_today"], 0)

    def test_record_usage_and_account_id(self):
        self.assertEqual(sb.record_usage({"used_today": 5}, 12)["used_today"], 17)
        self.assertEqual(len(sb.account_id("tok")), 12)
        self.assertNotIn("tok", sb.account_id("tok"))


if __name__ == "__main__":
    unittest.main()
