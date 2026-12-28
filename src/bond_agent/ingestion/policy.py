"""Source update round limits; independent of per-HTTP provider throttling."""

from datetime import datetime, timedelta
from math import ceil

from bond_agent.errors import AppError

MIN_INTERVAL_MINUTES = 20
MAX_RUNS_PER_HOUR = 3


def recent_starts(state, now):
    return sorted(
        stamp
        for value in state.get("starts", [])
        if (stamp := datetime.fromisoformat(value)) > now - timedelta(hours=1)
    )


def next_allowed(
    state,
    now,
    *,
    min_interval_seconds=MIN_INTERVAL_MINUTES * 60,
    max_runs_per_hour=MAX_RUNS_PER_HOUR,
):
    starts = recent_starts(state, now)
    due = now
    if starts:
        due = max(due, starts[-1] + timedelta(seconds=min_interval_seconds))
    if len(starts) >= max_runs_per_hour:
        due = max(due, starts[-max_runs_per_hour] + timedelta(hours=1))
    return due


def require_allowed(
    state,
    now,
    *,
    min_interval_seconds=MIN_INTERVAL_MINUTES * 60,
    max_runs_per_hour=MAX_RUNS_PER_HOUR,
):
    due = next_allowed(
        state,
        now,
        min_interval_seconds=min_interval_seconds,
        max_runs_per_hour=max_runs_per_hour,
    )
    if due > now:
        raise AppError(
            "SOURCE_RATE_LIMITED",
            f"已達來源更新限制；每小時最多 {max_runs_per_hour} 輪，兩輪至少間隔 {min_interval_seconds} 秒，請依下次允許時間重試。",
            429,
            {
                "next_allowed_at": due.isoformat(),
                "retry_after_seconds": max(1, ceil((due - now).total_seconds())),
            },
        )


def consume(state, now, **limits):
    require_allowed(state, now, **limits)
    return {
        "starts": [stamp.isoformat() for stamp in recent_starts(state, now)]
        + [now.isoformat()]
    }
