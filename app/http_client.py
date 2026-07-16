"""A single shared outbound HTTP client for forwarding to backends.

Reusing one ``httpx.AsyncClient`` keeps a connection pool alive so we don't pay
the TCP/TLS handshake cost on every forwarded request. It is created lazily and
reused for the process lifetime.
"""

import httpx

from . import config

_client: httpx.AsyncClient | None = None


def get_client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(timeout=config.FORWARD_TIMEOUT_SECONDS)
    return _client
