"""Per-account search volume control for the X collector.

The biggest account-safety lever is how many SearchTimeline requests the login
makes. This module keeps that number low and steady:

* keyword queries rotate (a slice per run) instead of all running every cycle,
* a daily cap bounds the worst case,
* a login seen for the first time ramps up over two days instead of going
  straight to full volume (a fresh account at full speed is the usual way to
  get it limited).

State lives in data/search_budget.json and holds only a short hash of the
auth token, never the cookie.
"""
from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_KEYWORDS_PER_RUN = 8
DEFAULT_DAILY_BUDGET = 1500
MIN_VIRAL_WHEN_EXHAUSTED = 2


def state_path() -> Path:
    return Path(os.environ.get("X_SEARCH_BUDGET_PATH", "data/search_budget.json"))


def account_id(auth_token: str) -> str:
    return hashlib.sha256(auth_token.encode("utf-8")).hexdigest()[:12]


def load(path: Path | None = None) -> dict[str, Any]:
    try:
        value = json.loads((path or state_path()).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def save(state: dict[str, Any], path: Path | None = None) -> None:
    target = path or state_path()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    except OSError as exc:
        print(f"[budget] could not write search budget: {exc}")


def _iso(now: datetime) -> str:
    return now.astimezone(timezone.utc).isoformat()


def _fresh(account: str, now: datetime) -> dict[str, Any]:
    return {"account": account, "since": _iso(now), "day": now.date().isoformat(),
            "used_today": 0, "cursor": 0}


def ramp_factor(age_days: float) -> float:
    if age_days < 1:
        return 0.5
    if age_days < 2:
        return 0.75
    return 1.0


def plan(
    keyword: list,
    viral: list,
    state: dict[str, Any],
    account: str,
    *,
    now: datetime | None = None,
    per_run: int = DEFAULT_KEYWORDS_PER_RUN,
    daily_budget: int = DEFAULT_DAILY_BUDGET,
) -> tuple[list, list, dict[str, Any], str]:
    """Return (keyword_queries, viral_queries, new_state, note)."""
    now = now or datetime.now(timezone.utc)
    if state.get("account") != account:
        state = _fresh(account, now)
    state = dict(state)
    today = now.astimezone(timezone.utc).date().isoformat()
    if state.get("day") != today:
        state["day"], state["used_today"] = today, 0

    try:
        since = datetime.fromisoformat(str(state.get("since")))
        age_days = max(0.0, (now - since).total_seconds() / 86400)
    except ValueError:
        age_days = 0.0
        state["since"] = _iso(now)

    n = max(1, round(per_run * ramp_factor(age_days)))
    remaining = daily_budget - int(state.get("used_today") or 0)
    chosen_viral = list(viral)
    if remaining <= 0:
        n, chosen_viral = 0, list(viral[:MIN_VIRAL_WHEN_EXHAUSTED])
        note = "daily search budget used up; minimal discovery only"
    elif remaining < len(viral):
        n, chosen_viral = 0, list(viral[:remaining])
        note = f"daily budget nearly used; {len(chosen_viral)} discovery searches"
    else:
        n = min(n, remaining - len(viral))
        note = f"{n}/{len(keyword)} keyword groups, ramp x{ramp_factor(age_days):g}"

    chosen: list = []
    if keyword and n > 0:
        start = int(state.get("cursor") or 0) % len(keyword)
        chosen = [keyword[(start + i) % len(keyword)] for i in range(min(n, len(keyword)))]
        state["cursor"] = (start + len(chosen)) % len(keyword)
    return chosen, chosen_viral, state, note


def record_usage(state: dict[str, Any], used: int) -> dict[str, Any]:
    state = dict(state)
    state["used_today"] = int(state.get("used_today") or 0) + max(0, int(used))
    return state
