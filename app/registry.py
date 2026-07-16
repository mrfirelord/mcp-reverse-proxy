"""The alias registry: which backend MCP server each alias points at.

A registration document looks like:

    {
        "alias": "jira",
        "targetUrl": "https://atlassian.jira.com/map",
        "rateLimit": { "requests": 100, "windowSeconds": 60 }   # optional
    }
"""

from . import db


async def register_alias(alias: str, target_url: str, rate_limit: dict | None = None) -> dict:
    """Create or update the registration for ``alias``. Returns the stored doc."""
    doc: dict = {"alias": alias, "targetUrl": target_url}
    if rate_limit is not None:
        doc["rateLimit"] = rate_limit
    # Upsert keyed by alias so re-registering an alias overwrites it.
    await db.registry_collection().replace_one({"alias": alias}, doc, upsert=True)
    return doc


async def get_registration(alias: str) -> dict | None:
    """Look up a single registration, or None if the alias is unknown."""
    doc = await db.registry_collection().find_one({"alias": alias})
    return _clean(doc) if doc else None


async def list_registrations() -> list[dict]:
    """Return all registrations (handy for debugging / an admin view)."""
    cursor = db.registry_collection().find({})
    return [_clean(doc) async for doc in cursor]


async def delete_alias(alias: str) -> bool:
    """Remove a registration. Returns True if something was deleted."""
    result = await db.registry_collection().delete_one({"alias": alias})
    return result.deleted_count > 0


def _clean(doc: dict) -> dict:
    """Drop Mongo's internal ``_id`` so the doc is plain JSON."""
    doc.pop("_id", None)
    return doc
