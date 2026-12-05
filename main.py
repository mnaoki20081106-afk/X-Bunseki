"""
main.py (v4)
1回分の監視サイクルを実行する。GitHub Actionsから定期的に呼び出す想定。

2026-09: 通知無効。条件通過投稿は hits.md / hits.json に一覧出力。
"""

import json
import os
import sys
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path

import clustering
import content_scorer
import db
import detector
import keyword_filter
import line_notifier
import notification_text
import notify_state
import pushover_notifier
import watchlist
import feature_engineering
import shadow_predictor
import training_store
from playwright_collector import CollectionError, SessionExpiredError, fetch_posts

SESSION_ALERT_COOLDOWN_HOURS = 24
ZERO_POSTS_ALERT_THRESHOLD = 3
ZERO_POSTS_ALERT_COOLDOWN_HOURS = 24
OBSERVATION_KEEP_HOURS = int(os.environ.get("OBSERVATION_KEEP_HOURS") or 24)
LLM_MAX_POSTS = int(os.environ.get("LLM_MAX_POSTS") or 3)

BASE_DIR = Path(__file__).parent
STATUS_FILE_PATH = BASE_DIR / "status.json"
HITS_FILE_PATH = BASE_DIR / "hits.md"
HITS_JSON_PATH = BASE_DIR / "hits.json"
LOG_DIR = BASE_DIR / "data" / "log"


def _write_status(**kwargs):
    status = {"updated_at": datetime.now(timezone.utc).isoformat(), **kwargs}
    try:
        STATUS_FILE_PATH.write_text(
            json.dumps(status, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(f"status.json を書き出しました (status={status.get('status')})")
    except Exception as e:
        print(f"[ERROR] status.json の書き出しに失敗: {e}")


def _validate_session_file() -> str | None:
    """storage_state が壊れていればエラーメッセージを返す。"""
    path = Path(os.environ.get("X_SESSION_STATE_PATH") or "storage_state.json")
    if not path.exists():
        return f"セッションファイルがありません: {path}"
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as e:
        return f"セッションファイルがUTF-8ではありません（壊れた base64 の可能性）: {e}"
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        return f"セッションファイルがJSONではありません: {e}"
    if not isinstance(data, dict):
        return "セッションファイルのルートがオブジェクトではありません"
    cookies = data.get("cookies")
    if cookies is not None and not isinstance(cookies, list):
        return "cookies が配列ではありません"
    if isinstance(cookies, list) and len(cookies) == 0 and not data.get("origins"):
        return "セッションに cookies が空です。X_SESSION_STATE を再発行してください"
    return None


def _age_minutes_at(posted_at: str | None, reference_iso: str) -> float | None:
    """Return post age at the feed generation time.

    Watchlist's last_age_minutes is the age at the last successful observation,
    so it can become stale when TweetDetail stops refreshing. Trending freshness
    must be derived from posted_at instead.
    """
    if not posted_at:
        return None
    try:
        posted = datetime.fromisoformat(str(posted_at).replace("Z", "+00:00"))
        reference = datetime.fromisoformat(str(reference_iso).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if posted.tzinfo is None:
        posted = posted.replace(tzinfo=timezone.utc)
    if reference.tzinfo is None:
        reference = reference.replace(tzinfo=timezone.utc)
    return max(0.0, (reference - posted).total_seconds() / 60.0)


def _write_hits(surviving: list[dict], candidates: list[dict], started_iso: str, watch_state: dict | None = None):
    lines = [
        "# 条件通過ポスト一覧",
        "",
        f"更新: `{started_iso}`（UTC）",
        "",
        f"- 足切り通過: **{len(surviving)}** 件",
        f"- スコア {detector.NOTIFY_SCORE:.0f} 点以上: **{len(candidates)}** 件",
        "",
        "判定の主軸は数値（分速・返信・RT・引用・加速度）。キーワードは収集の参考のみ。",
        "",
        "## スコア順（上位30）",
        "",
        "| 点 | 経過 | いいね | /分 | 返信 | RT | 加速 | 投稿 |",
        "|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for p in surviving[:30]:
        g = p.get("growth") or {}
        age = g.get("age_minutes")
        age_s = f"{age:.0f}m" if age is not None else "-"
        lpm = g.get("likes_per_min")
        lpm_s = f"{lpm:.1f}" if lpm is not None else "-"
        accel = g.get("acceleration")
        accel_s = f"{accel:.2f}" if accel is not None else "-"
        text = (p.get("text_snippet") or "(文なし/画像など)").replace("|", "\\|").replace("\n", " ")
        text = text[:80]
        url = p.get("url") or ""
        author = p.get("author_handle") or ""
        flag = " ★" if p.get("should_notify") else ""
        lines.append(
            f"| **{p.get('buzz_score', 0):.0f}**{flag} | {age_s} | "
            f"{p.get('likes') or 0:,} | {lpm_s} | {p.get('replies') or 0:,} | "
            f"{p.get('retweets') or 0:,} | {accel_s} | "
            f"[@{author}]({url}) {text} |"
        )

    if candidates:
        lines += ["", "## 候補（スコア到達）", ""]
        for p in candidates[:15]:
            g = p.get("growth") or {}
            lines.append(
                f"- **{p.get('buzz_score', 0):.0f}点** "
                f"[ @{p.get('author_handle')} ]({p.get('url')}) "
                f"いいね{p.get('likes') or 0:,} / "
                f"{g.get('likes_per_min', 0):.1f}/分 / "
                f"経過{g.get('age_minutes', 0):.0f}分  "
                f"{(p.get('text_snippet') or '')[:100]}"
            )
    else:
        lines += ["", "## 候補", "", "（今回スコア到達なし）", ""]

    lines += ["", "---", "★ = 通知スコア到達。通知送信は無効化中（記録のみ）。", ""]
    try:
        HITS_FILE_PATH.write_text("\n".join(lines), encoding="utf-8")
        print(f"hits.md を書き出しました（通過{len(surviving)} / 候補{len(candidates)}）")
    except Exception as e:
        print(f"[ERROR] hits.md の書き出しに失敗: {e}")

    # Separate early discovery from posts that are already actively viral.
    # UIの早期発見は「最終100万imp以上の予測」に限定。
    # 収集・Watchlist・学習コホート自体は絞らず、100万未満も裏で保持する。
    early = [
        p for p in surviving
        if float((p.get("growth") or {}).get("age_minutes") or 0) <= 240
        and int(p.get("predicted_final_impressions") or 0) >= 1_000_000
    ]
    early.sort(key=lambda p: (p.get("predicted_final_impressions") or 0, p.get("buzz_score") or 0), reverse=True)

    trending = []
    for row in (watch_state or {}).values():
        # Recompute age from the original post timestamp. last_age_minutes can be
        # hours or days stale when an old Watchlist row stops refreshing.
        age = _age_minutes_at(row.get("posted_at"), started_iso)
        if age is None:
            continue
        imp = int(row.get("last_impressions") or 0)
        ipm = float(row.get("last_impressions_per_min") or 0)
        mega = age <= 960 and imp >= 8_500_000
        # "Trending" only contains posts that are actually 4-24 hours old at
        # this monitor run, regardless of when the row was last observed.
        if not (240 < age <= 1440 and imp >= 1_500_000):
            continue
        trending.append({
            "post_id": row.get("post_id"),
            "author": row.get("author_handle"),
            "author_name": row.get("author_name") or row.get("author_handle"),
            "posted_at": row.get("posted_at"),
            "score": row.get("last_buzz_score"),
            "likes": row.get("last_likes"), "impressions": imp,
            "predicted_final_impressions": row.get("last_predicted_final_impressions"),
            "prediction_confidence": row.get("last_prediction_confidence"),
            "impressions_per_min": row.get("last_impressions_per_min"),
            "impressions_acceleration": row.get("last_impressions_acceleration"),
            "replies": row.get("last_replies"), "retweets": row.get("last_retweets"),
            "quotes": row.get("last_quotes"), "bookmarks": row.get("last_bookmarks"),
            "likes_per_min": row.get("last_likes_per_min"),
            "age_minutes": age, "candidate": True,
            "discovery_source": row.get("discovery_source") or "watchlist",
            "million_imp_bypass": bool(row.get("million_imp_bypass")),
            "million_imp_bypass_detail": row.get("million_imp_bypass_detail") or "",
            "mega_viral": mega, "text": (row.get("text_snippet") or "")[:120],
            "url": row.get("url") or "",
            "media": row.get("media") or [], "sensitive": bool(row.get("sensitive")),
        })
    trending.sort(key=lambda p: (p.get("impressions_per_min") or 0, p.get("impressions") or 0), reverse=True)

    payload = {
        "schema_version": 2,
        "updated_at": started_iso,
        "surviving": len(surviving),
        "candidates": len(candidates),
        "notify_score": detector.NOTIFY_SCORE,
        "trending_posts": trending[:50],
        "early_posts": [
            {
                "post_id": p.get("post_id"),
                "author": p.get("author_handle"),
                "author_name": p.get("author_name") or p.get("author_handle"),
                "posted_at": p.get("posted_at"),
                "score": p.get("buzz_score"),
                "likes": p.get("likes"),
                "impressions": p.get("impressions"),
                "predicted_final_impressions": p.get("predicted_final_impressions"),
                "prediction_confidence": p.get("prediction_confidence"),
                "impressions_per_min": (p.get("growth") or {}).get("impressions_per_min"),
                "impressions_acceleration": (p.get("growth") or {}).get("impressions_acceleration"),
                "replies": p.get("replies"),
                "retweets": p.get("retweets"),
                "quotes": p.get("quotes"),
                "bookmarks": p.get("bookmarks"),
                "likes_per_min": (p.get("growth") or {}).get("likes_per_min"),
                "acceleration": (p.get("growth") or {}).get("acceleration"),
                "age_minutes": (p.get("growth") or {}).get("age_minutes"),
                "candidate": bool(p.get("should_notify")),
                "discovery_source": p.get("discovery_source") or "keyword",
                "million_imp_bypass": bool(p.get("million_imp_bypass")),
                "million_imp_bypass_detail": p.get("million_imp_bypass_detail") or "",
                "text": (p.get("text_snippet") or "")[:120],
                "url": p.get("url") or "",
                "media": p.get("media") or [], "sensitive": bool(p.get("sensitive")),
            }
            for p in early[:30]
        ],
    }
    payload["posts"] = payload["early_posts"]  # backward compatibility
    try:
        HITS_JSON_PATH.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(f"hits.json を書き出しました（{len(payload['posts'])}件）")
    except Exception as e:
        print(f"[ERROR] hits.json の書き出しに失敗: {e}")



def _append_training_snapshots(posts: list[dict], observed_at: str, watch_state: dict | None = None):
    """Long-term raw observations for future ML.

    Store enough raw/context data to recompute features later. Do not fabricate
    missing historical snapshots; first-observation metadata comes from watchlist.
    """
    rows = []
    watch_state = watch_state or {}

    # Existing raw rows are used only to construct the optional Gen1 shadow
    # trajectory. Sharded storage keeps every historical row while avoiding
    # GitHub's per-file size ceiling.
    historical = {}
    if shadow_predictor.ARTIFACT.exists():
        try:
            for r in training_store.iter_snapshot_rows():
                if r.get("post_id"):
                    historical.setdefault(str(r["post_id"]), []).append(r)
        except Exception as e:
            print(f"[shadow] snapshot history load failed: {e}")
            historical = {}

    # Persist the exact contemporaneous production ordering for later Recall@K/NDCG.
    early_ranked = sorted(
        [p for p in posts if float((p.get("growth") or {}).get("age_minutes") or 9999) <= 240],
        key=lambda p: (p.get("predicted_final_impressions") or 0, p.get("buzz_score") or 0),
        reverse=True,
    )
    early_rank = {p.get("post_id"): i + 1 for i, p in enumerate(early_ranked) if p.get("post_id")}

    model_path = BASE_DIR / "data" / "impression_model.json"
    model_version = "gen0-prior"
    if model_path.exists():
        try:
            meta = json.loads(model_path.read_text(encoding="utf-8"))
            model_version = f"gen0-multiplier-v{meta.get('version', 'unknown')}-n{meta.get('completed_posts', 'unknown')}"
        except Exception:
            model_version = "gen0-model-unreadable"

    for p in posts:
        imp = int(p.get("impressions") or 0)
        pid = p.get("post_id")
        if imp <= 0 or not pid:
            continue
        g = p.get("growth") or {}
        w = watch_state.get(pid) or {}
        shadow_pred = None
        if shadow_predictor.ARTIFACT.exists():
            current_raw = {
                "post_id": pid, "observed_at": observed_at, "age_minutes": g.get("age_minutes"),
                "impressions": imp, "likes": p.get("likes") or 0,
                "retweets": p.get("retweets") or 0, "replies": p.get("replies") or 0,
                "quotes": p.get("quotes") or 0, "bookmarks": p.get("bookmarks") or 0,
                "was_early_observed": w.get("was_early_observed"),
                "is_rescue_only": w.get("is_rescue_only"),
                "discovery_source": p.get("discovery_source") or "keyword",
            }
            trajectory = list(historical.get(str(pid), [])) + [current_raw]
            try:
                feats = feature_engineering.make_features(trajectory)
                if feats:
                    shadow_pred = shadow_predictor.predict(feats[-1])
            except Exception as e:
                print(f"[shadow] feature/predict failed for {pid}: {e}")
        rows.append({
            "schema_version": 2,
            "post_id": pid,
            "observed_at": observed_at,
            "posted_at": p.get("posted_at"),
            "age_minutes": g.get("age_minutes"),
            "first_observed_at": w.get("first_observed_at"),
            "first_observed_elapsed_min": w.get("first_observed_elapsed_min"),
            "first_discovery_source": w.get("first_discovery_source"),
            "was_early_observed": w.get("was_early_observed"),
            "is_rescue_only": w.get("is_rescue_only"),
            "learning_cohort": w.get("learning_cohort"),
            "discovery_source": p.get("discovery_source") or "keyword",
            "discovery_sources": p.get("discovery_sources") or [],
            "discovery_query_hits": p.get("discovery_query_hits") or 0,
            "impressions": imp,
            "likes": p.get("likes") or 0,
            "retweets": p.get("retweets") or 0,
            "replies": p.get("replies") or 0,
            "quotes": p.get("quotes") or 0,
            "bookmarks": p.get("bookmarks") or 0,
            "window_minutes": g.get("window_minutes"),
            "is_measured": g.get("is_measured"),
            "samples": g.get("samples"),
            "impressions_per_min": g.get("impressions_per_min"),
            "prev_impressions_per_min": g.get("prev_impressions_per_min"),
            "impressions_acceleration": g.get("impressions_acceleration"),
            "likes_per_min": g.get("likes_per_min"),
            "retweets_per_min": g.get("retweets_per_min"),
            "replies_per_min": g.get("replies_per_min"),
            "bookmarks_per_min": g.get("bookmarks_per_min"),
            "quotes_per_min": g.get("quotes_per_min"),
            "likes_delta": g.get("likes_delta"),
            "retweets_delta": g.get("retweets_delta"),
            "replies_delta": g.get("replies_delta"),
            "bookmarks_delta": g.get("bookmarks_delta"),
            "impressions_delta": g.get("impressions_delta"),
            "predicted_final_impressions": p.get("predicted_final_impressions"),
            "prediction_confidence": p.get("prediction_confidence"),
            "prediction_basis": p.get("prediction_basis"),
            "production_model_version": model_version,
            "production_early_rank": early_rank.get(pid),
            "shadow_gen1_predicted_24h": shadow_pred,
            "prediction_remaining_multiplier": p.get("prediction_remaining_multiplier"),
            "prediction_accel_adjustment": p.get("prediction_accel_adjustment"),
            "prediction_quality_adjustment": p.get("prediction_quality_adjustment"),
            "buzz_score": p.get("buzz_score"),
            "rejected_reason": p.get("rejected_reason"),
            "million_imp_bypass": bool(p.get("million_imp_bypass")),
            "million_imp_bypass_detail": p.get("million_imp_bypass_detail") or "",
        })
    if not rows:
        return
    written, touched = training_store.append_snapshot_rows(rows)
    print(
        f"学習用スナップショット(v2): {written}件追記 "
        f"({', '.join(p.name for p in touched)})"
    )

def _append_log(rows: list[dict]):
    if not rows:
        return
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        path = LOG_DIR / f"{datetime.now(timezone.utc):%Y-%m-%d}.jsonl"
        with path.open("a", encoding="utf-8") as f:
            for row in rows:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        print(f"分析用ログに{len(rows)}件追記しました: {path.name}")
    except Exception as e:
        print(f"[ERROR] 分析用ログの書き出しに失敗: {e}")


def _log_row(post: dict, notified: bool) -> dict:
    g = post.get("growth") or {}
    return {
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "post_id": post.get("post_id"),
        "url": post.get("url"),
        "author": post.get("author_handle"),
        "text": (post.get("text_snippet") or "")[:150],
        "age_minutes": g.get("age_minutes"),
        "likes": post.get("likes"),
        "retweets": post.get("retweets"),
        "replies": post.get("replies"),
        "bookmarks": post.get("bookmarks"),
        "impressions": post.get("impressions"),
        "likes_per_min": g.get("likes_per_min"),
        "acceleration": g.get("acceleration"),
        "is_measured": g.get("is_measured"),
        "samples": g.get("samples"),
        "buzz_score": post.get("buzz_score"),
        "score_breakdown": post.get("score_breakdown"),
        "genre": post.get("genre"),
        "tiktok_fit": post.get("tiktok_fit"),
        "scoop_score": post.get("scoop_score"),
        "notified": notified,
    }


def _send_system_alert(text: str):
    print(f"[SYSTEM ALERT] {text}")


def _alert_with_cooldown(meta_key: str, cooldown_hours: float, text: str):
    now = datetime.now(timezone.utc)
    last = db.get_meta(meta_key)
    if last:
        try:
            if now - datetime.fromisoformat(last) < timedelta(hours=cooldown_hours):
                print(f"({meta_key} はクールダウン中のためスキップ)")
                return
        except ValueError:
            pass
    _send_system_alert(text)
    db.set_meta(meta_key, now.isoformat())


def _check_zero_posts_streak(posts_count: int):
    if posts_count > 0:
        db.set_meta("zero_posts_streak", "0")
        return
    streak = int(db.get_meta("zero_posts_streak") or "0") + 1
    db.set_meta("zero_posts_streak", str(streak))
    print(f"(取得0件が{streak}回連続)")
    if streak < ZERO_POSTS_ALERT_THRESHOLD:
        return
    _alert_with_cooldown(
        "zero_posts_alert_at",
        ZERO_POSTS_ALERT_COOLDOWN_HOURS,
        f"⚠️ {streak}回連続で投稿を0件しか取得できていません。\n"
        "Xのページ構造が変わったか、検索クエリが厳しすぎる可能性があります。",
    )


def run_once():
    started_at = datetime.now(timezone.utc)
    started_iso = started_at.isoformat()
    db.init_db()

    print(f"=== 実行開始 {started_iso} ===")
    print(f"判定設定: {detector.config_summary()}")

    session_err = _validate_session_file()
    if session_err:
        print(f"[ERROR] {session_err}")
        db.log_run(started_iso, datetime.now(timezone.utc).isoformat(), 0, 0, "session_expired", session_err)
        _write_status(
            status="session_expired",
            started_at=started_iso,
            posts_scanned=0,
            posts_flagged=0,
            notified_count=0,
            error_message=session_err,
        )
        sys.exit(1)

    try:
        posts = fetch_posts()
    except SessionExpiredError as e:
        print(f"[ERROR] {e}")
        db.log_run(started_iso, datetime.now(timezone.utc).isoformat(), 0, 0, "session_expired", str(e))
        _alert_with_cooldown(
            "session_expired_alert_at",
            SESSION_ALERT_COOLDOWN_HOURS,
            "⚠️ Xのログインセッションが切れました。\n"
            "X_SESSION_STATE を再発行してください。",
        )
        _write_status(status="session_expired", started_at=started_iso,
                      posts_scanned=0, posts_flagged=0, notified_count=0,
                      error_message=str(e))
        sys.exit(1)
    except CollectionError as e:
        # Leave hits, watchlist, observations and learning data untouched when
        # no trustworthy observations are available. Failure is not zero hits.
        print(f"[ERROR] X収集を中断: {e}")
        db.log_run(started_iso, datetime.now(timezone.utc).isoformat(), 0, 0, "error", str(e))
        _write_status(status="error", started_at=started_iso,
                      posts_scanned=0, posts_flagged=0, notified_count=0,
                      error_message=str(e), collection_health=e.health)
        sys.exit(1)
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        msg = f"セッションファイルの読み込みに失敗: {e}"
        print(f"[ERROR] {msg}")
        db.log_run(started_iso, datetime.now(timezone.utc).isoformat(), 0, 0, "session_expired", msg)
        _write_status(status="session_expired", started_at=started_iso,
                      posts_scanned=0, posts_flagged=0, notified_count=0,
                      error_message=msg)
        sys.exit(1)
    except Exception as e:
        print(f"[ERROR] データ収集に失敗しました: {e}")
        traceback.print_exc()
        # Playwright の utf-8 失敗もセッション扱いに寄せる
        msg = str(e)
        status = "session_expired" if "utf-8" in msg.lower() or "storage" in msg.lower() else "error"
        db.log_run(started_iso, datetime.now(timezone.utc).isoformat(), 0, 0, status, msg)
        _write_status(status=status, started_at=started_iso,
                      posts_scanned=0, posts_flagged=0, notified_count=0,
                      error_message=msg)
        sys.exit(1)

    print(f"収集した投稿数: {len(posts)}")
    _check_zero_posts_streak(len(posts))

    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()

    history_map = db.get_observation_history([p["post_id"] for p in posts])
    measured = sum(1 for h in history_map.values() if h)
    print(f"過去の観測がある投稿: {measured}/{len(posts)}件")

    evaluated = detector.evaluate_all(
        posts,
        history_map,
        relevance_fn=lambda p: keyword_filter.relevance_score(p.get("text_snippet", "")),
        now=now,
    )

    watch_state = watchlist.update(evaluated, now=now)
    active_watch = sum(1 for row in watch_state.values() if not row.get("completed"))
    rescue_count = sum(1 for p in evaluated if p.get("million_imp_bypass"))
    viral_count = sum(1 for p in posts if p.get("discovery_source") == "viral_search")
    print(f"Viral Discovery: {viral_count}件 / Million Rescue: {rescue_count}件 / watchlist active: {active_watch}件")

    _append_training_snapshots(evaluated, now_iso, watch_state)
    db.record_observations(posts, now_iso)

    reasons: dict[str, int] = {}
    for p in evaluated:
        if p["rejected_reason"]:
            key = p["rejected_reason"].split("(")[0]
            reasons[key] = reasons.get(key, 0) + 1
    if reasons:
        print(f"足切りの内訳: {reasons}")

    surviving = [p for p in evaluated if not p["rejected_reason"]]
    print(f"足切り通過: {len(surviving)}件")
    for p in surviving[:8]:
        g = p["growth"]
        print(
            f"  {p['buzz_score']:5.1f}点 @{p['author_handle'][:18]:18s} "
            f"いいね{p['likes']:6,} {g['likes_per_min']:6.1f}/分 "
            f"{'実測' if g['is_measured'] else '推定'} "
            f"加速{g['acceleration']} {p['score_breakdown']}"
        )

    candidates = [p for p in surviving if p["should_notify"]]
    print(f"通知スコア({detector.NOTIFY_SCORE:.0f}点)到達: {len(candidates)}件")

    _write_hits(surviving, candidates, started_iso, watch_state)

    state = notify_state.NotifyState.load()

    filtered = []
    for post in candidates:
        ng = keyword_filter.find_ng_keyword(post.get("text_snippet", ""))
        if ng:
            print(f"  (NGワード'{ng}'のため除外: {post['url']})")
            continue
        if state.is_notified(post["post_id"]):
            continue
        last = state.last_notified_at_for_author(post.get("author_handle", ""))
        if detector.is_in_cooldown(post.get("author_handle", ""), last, now=now):
            print(f"  (アカウントクールダウン中: @{post['author_handle']})")
            continue
        filtered.append(post)

    representatives = clustering.pick_representatives(filtered)
    if len(filtered) != len(representatives):
        print(f"話題まとめ: {len(filtered)}件 → {len(representatives)}話題")

    recent_texts = state.recent_texts(hours=detector.TOPIC_COOLDOWN_HOURS)
    fresh_topics = []
    for post in representatives:
        similar = clustering.is_similar_to_any(post.get("text_snippet", ""), recent_texts)
        if similar:
            print(f"  (直近に同じ話題を通知済みのため除外: {post['url']})")
            continue
        fresh_topics.append(post)

    sent_today = state.count_last_24h()
    remaining_today = max(detector.NOTIFY_MAX_PER_DAY - sent_today, 0)
    limit = min(detector.NOTIFY_MAX_PER_RUN, remaining_today)

    since_last = state.minutes_since_last()
    if remaining_today == 0 and fresh_topics:
        print(f"[上限] 直近24時間で既に{sent_today}件通知しているため、今回は送信しません")
        limit = 0

    to_notify = []
    for post in fresh_topics[:limit]:
        allowed, reason = detector.can_notify_now(post["buzz_score"], since_last)
        if not allowed:
            print(f"[間隔] {post['buzz_score']:.0f}点の投稿を見送ります: {reason}")
            continue
        to_notify.append(post)

    to_notify = content_scorer.enrich(to_notify, limit=LLM_MAX_POSTS)

    notified_count = 0
    notified_ids: set[str] = set()
    for post in to_notify:
        db.upsert_post(post)
        for name, notifier in (("LINE", line_notifier), ("Pushover", pushover_notifier)):
            try:
                notifier.send_notification(post)
            except Exception as e:
                print(f"[ERROR] {name}通知に失敗 (post_id={post['post_id']}): {e}")
        db.mark_notified(post["post_id"])
        state.record(post)
        notified_count += 1
        notified_ids.add(post["post_id"])
        print(f"  → 候補記録(通知無効): {post['buzz_score']:.0f}点 {post['url']}")

    log_targets = list(surviving[:10])
    logged_ids = {p["post_id"] for p in log_targets}
    log_targets += [p for p in to_notify if p["post_id"] not in logged_ids]
    _append_log([_log_row(p, p["post_id"] in notified_ids) for p in log_targets])

    if notified_count:
        state.save()

    deleted = db.prune_observations(keep_hours=OBSERVATION_KEEP_HOURS)
    stats = db.observation_stats()
    print(f"観測DB: {stats.get('posts')}投稿 / {stats.get('total')}レコード(古い{deleted}件を削除)")

    finished_at = datetime.now(timezone.utc).isoformat()
    collection_health = getattr(posts, "health", {"status": "success"})
    run_status = "degraded" if collection_health.get("status") == "degraded" else "success"
    db.log_run(started_iso, finished_at, len(posts), len(candidates), run_status)

    print(
        f"\n[まとめ] 収集{len(posts)} → 足切り通過{len(surviving)} "
        f"→ スコア{detector.NOTIFY_SCORE:.0f}点到達{len(candidates)} "
        f"→ 話題まとめ{len(representatives)} → 候補{notified_count}"
        f"  (24時間で{sent_today + notified_count}/{detector.NOTIFY_MAX_PER_DAY}件)"
    )

    _write_status(
        status=run_status,
        collection_health=collection_health,
        started_at=started_iso,
        finished_at=finished_at,
        posts_scanned=len(posts),
        posts_with_history=measured,
        posts_flagged=len(candidates),
        notified_count=notified_count,
        notified_last_24h=sent_today + notified_count,
        minutes_since_last_notification=(
            None if since_last is None else round(since_last)
        ),
        reject_reasons=reasons,
        config=detector.config_summary(),
        observation_db=stats,
        viral_discovery_posts=viral_count,
        million_imp_rescued=rescue_count,
        watchlist_active=active_watch,
        top5=[
            {
                "author": p.get("author_handle"),
                "score": p.get("buzz_score"),
                "likes": p.get("likes"),
                "likes_per_min": (p.get("growth") or {}).get("likes_per_min"),
                "acceleration": (p.get("growth") or {}).get("acceleration"),
                "measured": (p.get("growth") or {}).get("is_measured"),
                "age_minutes": (p.get("growth") or {}).get("age_minutes"),
                "text": (p.get("text_snippet") or "")[:60],
                "url": p.get("url", ""),
            }
            for p in surviving[:5]
        ],
    )


def run_test_notification():
    print("=== テスト通知モード ===")
    print("通知は無効化されています(LINE / Pushover 送信しません)")


if __name__ == "__main__":
    if os.environ.get("TEST_NOTIFICATION") == "true":
        run_test_notification()
    else:
        run_once()
