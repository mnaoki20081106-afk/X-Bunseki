import unittest
from datetime import datetime, timezone

from monitor_pacing import decide_pacing


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


class MonitorPacingTests(unittest.TestCase):
    def test_runs_without_previous_status(self):
        self.assertEqual(decide_pacing({}, now_ts=1_000_000)[0], "run")

    def test_skips_close_duplicate_dispatch(self):
        now = 1_000_000
        mode, wait, _ = decide_pacing(
            {"updated_at": iso(now - 8 * 60)},
            now_ts=now,
        )
        self.assertEqual((mode, wait), ("skip", 0))

    def test_waits_to_keep_fallback_window_separated(self):
        now = 1_000_000
        mode, wait, _ = decide_pacing(
            {"updated_at": iso(now - 14 * 60)},
            now_ts=now,
        )
        self.assertEqual(mode, "wait")
        self.assertEqual(wait, 2 * 60)

    def test_runs_after_fallback_interval(self):
        now = 1_000_000
        self.assertEqual(
            decide_pacing({"updated_at": iso(now - 17 * 60)}, now_ts=now)[0],
            "run",
        )

    def test_prefers_recorded_x_reset_and_waits_with_grace(self):
        now = 1_000_000
        status = {
            "updated_at": iso(now - 60),
            "collection_health": {
                "search_rate_limit": {"limit": 50, "remaining": 14, "reset": now + 100}
            },
        }
        mode, wait, _ = decide_pacing(status, now_ts=now)
        self.assertEqual(mode, "wait")
        self.assertEqual(wait, 120)

    def test_skips_when_recorded_reset_is_beyond_wait_budget(self):
        now = 1_000_000
        status = {
            "collection_health": {
                "search_rate_limit": {"limit": 50, "remaining": 14, "reset": now + 500}
            }
        }
        self.assertEqual(decide_pacing(status, now_ts=now)[0], "skip")

    def test_runs_when_recorded_reset_has_passed(self):
        now = 1_000_000
        status = {
            "updated_at": iso(now - 60),
            "collection_health": {
                "search_rate_limit": {"limit": 50, "remaining": 50, "reset": now - 30}
            },
        }
        self.assertEqual(decide_pacing(status, now_ts=now)[0], "run")


if __name__ == "__main__":
    unittest.main()


class SessionGuardTests(unittest.TestCase):
    NOW = 1_000_000

    def guard(self, code, age_hours, fingerprint="aaa"):
        return {
            "fingerprint": fingerprint,
            "error_code": code,
            "at": iso(self.NOW - age_hours * 3600),
        }

    def test_clear_guard_runs(self):
        from monitor_pacing import decide_session_guard
        self.assertEqual(decide_session_guard({}, "aaa", now_ts=self.NOW)[0], "run")
        self.assertEqual(
            decide_session_guard(self.guard(None, 0), "aaa", now_ts=self.NOW)[0], "run"
        )

    def test_same_login_after_restriction_is_not_retried(self):
        from monitor_pacing import decide_session_guard
        for code in ("session_expired", "account_restricted"):
            self.assertEqual(
                decide_session_guard(self.guard(code, 1), "aaa", now_ts=self.NOW)[0], "skip"
            )
        self.assertEqual(
            decide_session_guard(self.guard("access_denied", 1), "aaa", now_ts=self.NOW)[0], "skip"
        )

    def test_new_login_runs_immediately(self):
        from monitor_pacing import decide_session_guard
        mode, reason = decide_session_guard(
            self.guard("account_restricted", 0.1), "bbb", now_ts=self.NOW
        )
        self.assertEqual(mode, "run")
        self.assertIn("replaced", reason)

    def test_one_probe_after_cooldown(self):
        from monitor_pacing import decide_session_guard
        self.assertEqual(
            decide_session_guard(self.guard("account_restricted", 7), "aaa", now_ts=self.NOW)[0], "run"
        )
        self.assertEqual(
            decide_session_guard(self.guard("access_denied", 2), "aaa", now_ts=self.NOW)[0], "skip"
        )
        self.assertEqual(
            decide_session_guard(self.guard("access_denied", 4), "aaa", now_ts=self.NOW)[0], "run"
        )

    def test_guarded_error_reads_status(self):
        from monitor_pacing import guarded_error
        self.assertEqual(guarded_error({"status": "session_expired"}), "session_expired")
        self.assertEqual(
            guarded_error({"status": "error", "collection_health": {"error_code": "account_restricted"}}),
            "account_restricted",
        )
        self.assertIsNone(guarded_error({"status": "error", "collection_health": {"error_code": "rate_limited"}}))
        self.assertIsNone(guarded_error({"status": "success"}))

    def test_fingerprint_is_short_and_not_the_secret(self):
        from monitor_pacing import session_fingerprint
        fp = session_fingerprint("secret-cookie-value")
        self.assertEqual(len(fp), 12)
        self.assertNotIn("secret", fp)
        self.assertEqual(session_fingerprint(""), "")

    def test_record_round_trip(self):
        import json, os, tempfile
        from pathlib import Path
        import monitor_pacing
        with tempfile.TemporaryDirectory() as d:
            st, gd = Path(d, "status.json"), Path(d, "g.json")
            st.write_text(json.dumps({"status": "error", "collection_health": {"error_code": "account_restricted"}}))
            env = {"X_MONITOR_STATUS_PATH": str(st), "X_SESSION_GUARD_PATH": str(gd), "X_SESSION_STATE_B64": "abc"}
            old = {k: os.environ.get(k) for k in env}
            os.environ.update(env)
            try:
                monitor_pacing.record(self.NOW)
                g = json.loads(gd.read_text())
                self.assertEqual(g["error_code"], "account_restricted")
                self.assertEqual(g["fingerprint"], monitor_pacing.session_fingerprint("abc"))
                st.write_text(json.dumps({"status": "success"}))
                monitor_pacing.record(self.NOW)
                self.assertIsNone(json.loads(gd.read_text())["error_code"])
            finally:
                for k, v in old.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v
