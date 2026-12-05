import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import main


class TrendingFeedAgeTests(unittest.TestCase):
    def test_age_is_recomputed_from_posted_at(self):
        age = main._age_minutes_at(
            "2026-09-26T01:20:15+00:00",
            "2026-09-26T13:20:15+00:00",
        )
        self.assertAlmostEqual(age, 720.0, places=2)

    def test_invalid_posted_at_is_not_eligible(self):
        self.assertIsNone(main._age_minutes_at("bad-date", "2026-09-26T13:20:15+00:00"))

    def test_trending_excludes_actual_age_over_24h_even_when_last_age_is_stale(self):
        started = "2026-09-26T13:20:15+00:00"
        watch_state = {
            "old": {
                "post_id": "old",
                "author_handle": "old_author",
                "posted_at": "2026-09-22T22:31:00+00:00",
                "last_age_minutes": 481.3,
                "last_impressions": 10_316_117,
                "last_impressions_per_min": 500,
                "text_snippet": "stale row",
                "url": "https://x.com/i/status/1",
            },
            "fresh": {
                "post_id": "fresh",
                "author_handle": "fresh_author",
                "posted_at": "2026-09-26T01:20:15+00:00",
                "last_age_minutes": 300,
                "last_impressions": 2_000_000,
                "last_impressions_per_min": 100,
                "text_snippet": "fresh row",
                "url": "https://x.com/i/status/2",
            },
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            hits_json = root / "hits.json"
            hits_md = root / "hits.md"
            with patch.object(main, "HITS_JSON_PATH", hits_json), patch.object(main, "HITS_FILE_PATH", hits_md):
                main._write_hits([], [], started, watch_state)
            payload = json.loads(hits_json.read_text(encoding="utf-8"))

        self.assertEqual([p["post_id"] for p in payload["trending_posts"]], ["fresh"])
        self.assertAlmostEqual(payload["trending_posts"][0]["age_minutes"], 720.0, places=2)


PHOTO = {"type": "photo", "url": "https://pbs.twimg.com/media/AAA.jpg", "w": 1200, "h": 800}


class MediaInFeedTests(unittest.TestCase):
    """Attached photos/videos must survive collection -> watchlist -> hits.json."""

    def _write(self, surviving, watch_state, started="2026-09-26T13:20:15+00:00"):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            hits_json = root / "hits.json"
            with patch.object(main, "HITS_JSON_PATH", hits_json), patch.object(main, "HITS_FILE_PATH", root / "hits.md"):
                main._write_hits(surviving, surviving, started, watch_state)
            return json.loads(hits_json.read_text(encoding="utf-8"))

    def test_trending_posts_carry_media_and_sensitivity(self):
        watch_state = {
            "m": {
                "post_id": "m", "author_handle": "a", "posted_at": "2026-09-26T01:20:15+00:00",
                "last_impressions": 2_000_000, "last_impressions_per_min": 100,
                "text_snippet": "with photo", "url": "https://x.com/i/status/3",
                "media": [PHOTO], "sensitive": True,
            },
            "t": {
                "post_id": "t", "author_handle": "b", "posted_at": "2026-09-26T01:21:15+00:00",
                "last_impressions": 1_900_000, "last_impressions_per_min": 90,
                "text_snippet": "text only", "url": "https://x.com/i/status/4",
            },
        }
        payload = self._write([], watch_state)
        by_id = {p["post_id"]: p for p in payload["trending_posts"]}
        self.assertEqual(by_id["m"]["media"], [PHOTO])
        self.assertTrue(by_id["m"]["sensitive"])
        # Rows written before this field existed keep working.
        self.assertEqual(by_id["t"]["media"], [])
        self.assertFalse(by_id["t"]["sensitive"])

    def test_early_posts_carry_media(self):
        surviving = [{
            "post_id": "e", "author_handle": "a", "posted_at": "2026-09-26T13:00:00+00:00",
            "growth": {"age_minutes": 20}, "predicted_final_impressions": 3_000_000,
            "buzz_score": 70, "text_snippet": "early", "url": "https://x.com/i/status/5",
            "media": [PHOTO], "sensitive": False,
        }]
        payload = self._write(surviving, {})
        self.assertEqual([p["post_id"] for p in payload["early_posts"]], ["e"])
        self.assertEqual(payload["early_posts"][0]["media"], [PHOTO])
        self.assertEqual(payload["posts"], payload["early_posts"])

    def test_media_survives_detector_and_watchlist(self):
        import detector
        import watchlist
        now = datetime(2026, 9, 26, 13, 20, 15, tzinfo=timezone.utc)
        post = {
            "post_id": "w", "author_handle": "a", "author_name": "A",
            "posted_at": (now - timedelta(minutes=30)).isoformat(),
            "text_snippet": "photo post", "url": "https://x.com/i/status/6",
            "likes": 5000, "retweets": 900, "replies": 80, "quotes": 10, "bookmarks": 300,
            "impressions": 900_000, "discovery_source": "viral_search",
            "media": [PHOTO], "sensitive": True,
        }
        evaluated = detector.evaluate_all([post], {}, now=now)
        self.assertEqual(evaluated[0]["media"], [PHOTO])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "watchlist.json"
            with patch.object(watchlist, "PATH", path):
                state = watchlist.update(evaluated, now=now)
                self.assertIn("w", state, "fixture must be tracked for the assertion below to mean anything")
                self.assertEqual(state["w"]["media"], [PHOTO])
                self.assertTrue(state["w"]["sensitive"])
                # A later observation without media keeps the last known media.
                later = dict(evaluated[0]); later["media"] = []; later["sensitive"] = False
                state = watchlist.update([later], now=now + timedelta(minutes=15))
                self.assertEqual(state["w"]["media"], [PHOTO])


if __name__ == "__main__":
    unittest.main()
