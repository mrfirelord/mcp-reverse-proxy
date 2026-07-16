"""DocumentDB / MongoDB access.

We use PyMongo's native async client (``AsyncMongoClient``, PyMongo 4.9+). AWS
DocumentDB speaks the MongoDB wire protocol, so the same code works against a
local MongoDB in development and DocumentDB in production.

The client is created lazily and reused for the process lifetime. That is the
only "state" the app keeps, and it is just a connection pool that any instance
can rebuild — so the app remains effectively stateless and horizontally
scalable. Every request reads/writes the database directly (no caching in v1).
"""

from pymongo import AsyncMongoClient

from . import config

_client: AsyncMongoClient | None = None
_indexes_ready = False


def get_client() -> AsyncMongoClient:
    """Return the shared async Mongo client, creating it on first use."""
    global _client
    if _client is None:
        kwargs: dict = {}
        if config.DOCDB_CA_PATH:
            # AWS DocumentDB requires TLS using the Amazon RDS CA bundle.
            kwargs["tls"] = True
            kwargs["tlsCAFile"] = config.DOCDB_CA_PATH
        _client = AsyncMongoClient(config.MONGODB_URI, **kwargs)
    return _client


def registry_collection():
    """Alias -> targetUrl records."""
    return get_client()[config.DB_NAME]["registry"]


def rate_limits_collection():
    """Per-alias fixed-window counters (auto-expiring)."""
    return get_client()[config.DB_NAME]["rate_limits"]


async def ensure_indexes_once() -> None:
    """Create required indexes. Safe to call repeatedly; runs the work once.

    ``create_index`` is idempotent, so it is also safe for many app instances to
    call this concurrently on startup.
    """
    global _indexes_ready
    if _indexes_ready:
        return
    # One registration per alias.
    await registry_collection().create_index("alias", unique=True)
    # TTL index: MongoDB/DocumentDB delete a rate-limit bucket once its
    # ``expireAt`` timestamp passes, so old counters clean themselves up.
    await rate_limits_collection().create_index("expireAt", expireAfterSeconds=0)
    _indexes_ready = True
