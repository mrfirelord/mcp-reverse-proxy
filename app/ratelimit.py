"""Per-alias, distributed rate limiting backed by DocumentDB.

Why not FastMCP's built-in ``RateLimitingMiddleware``? That one keeps its
counters in memory, so with several app machines each machine would count
independently and the real limit would be N times too high. Storing the counter
in the database makes the limit correct across every instance.

Algorithm: a fixed window. Time is chopped into ``window``-second buckets. Each
alias gets one counter document per bucket. We atomically increment it and check
the result. Old buckets auto-delete via the TTL index (see db.ensure_indexes).
"""

import time
from datetime import datetime, timedelta, timezone

from pymongo import ReturnDocument

from . import config, db


async def check_rate_limit(alias: str, rate_limit: dict | None = None) -> tuple[bool, int, int]:
    """Count one request against ``alias``'s limit.

    Returns ``(allowed, limit, window_seconds)``. ``allowed`` is False when this
    request pushes the alias over its limit for the current window.
    """
    if rate_limit:
        limit = int(rate_limit.get("requests", config.DEFAULT_RATE_REQUESTS))
        window = int(rate_limit.get("windowSeconds", config.DEFAULT_RATE_WINDOW_SECONDS))
    else:
        limit = config.DEFAULT_RATE_REQUESTS
        window = config.DEFAULT_RATE_WINDOW_SECONDS

    now = int(time.time())
    bucket_start = now - (now % window)  # start of the current window
    bucket_id = f"{alias}:{window}:{bucket_start}"

    # Let the document live a bit past the window end so a slightly lagging clock
    # on another machine still sees it. The TTL index deletes it afterward.
    expire_at = datetime.now(timezone.utc) + timedelta(seconds=window * 2)

    # Atomic increment + read-back. Because this is a single atomic DB operation,
    # concurrent requests from any machine are counted correctly.
    doc = await db.rate_limits_collection().find_one_and_update(
        {"_id": bucket_id},
        {"$inc": {"count": 1}, "$setOnInsert": {"expireAt": expire_at}},
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )

    allowed = doc["count"] <= limit
    return allowed, limit, window
