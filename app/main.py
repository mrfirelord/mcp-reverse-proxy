"""The MCP Forwarder application (FastMCP-native, protocol-aware design).

Each backend alias is served by a real FastMCP **proxy** built with
``create_proxy(targetUrl)``. The proxy speaks MCP to the backend, so FastMCP
handles the protocol, and our DB-backed rate-limit *middleware* runs inside its
pipeline.

Run it with:  uvicorn app.main:app --port 8000

Architecture
------------
- **Parent app = plain Starlette.** It owns the ``/mcp/{alias}/...`` URL
  namespace and the small management API. (A FastMCP instance as the base would
  add little here and only complicate lifespan handling — the FastMCP value now
  lives in the per-alias *proxies*, which is exactly what we wanted.)
- **Children = FastMCP proxies**, one per alias, built lazily and cached.

Distributed & stateless
-----------------------
Proxies live in *this* process's memory only. Another machine (or this one after
a restart) rebuilds them from the database on demand. We never preload at
startup; we build on first use and re-check the DB after a short TTL, so a
``/register`` or ``/register DELETE`` on any machine propagates everywhere within
``PROXY_TTL_SECONDS``. Each proxy keeps no session (``stateless_http=True`` +
fresh backend session per request), so any instance can serve any request.

Note on rate-limit rejection
----------------------------
Because this path is protocol-aware, hitting the limit surfaces as an MCP tool
error (the client gets an exception), not an HTTP 429. That is the MCP-native
behaviour.
"""

import asyncio
import contextlib
import time
from typing import AsyncIterator

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route

from fastmcp.server import create_proxy

from . import db, registry
from .ratelimit_middleware import DbRateLimitMiddleware

# How long a built proxy is trusted before we re-check the DB for changes
# (new targetUrl, changed rate limit, or deletion). Small = changes propagate
# quickly across the fleet; larger = fewer DB reads. 30s is fine for v1.
PROXY_TTL_SECONDS = 30


class _ProxyEntry:
    """One cached, running per-alias proxy plus the machinery to stop it."""

    def __init__(self, app, task, shutdown_event, registration):
        self.app = app                      # the proxy's ASGI sub-app (lifespan running)
        self.task = task                    # background task holding the lifespan open
        self.shutdown_event = shutdown_event
        self.registration = registration    # the DB doc we built this from
        self.built_at = time.monotonic()    # for the TTL check


# Per-process cache and the locks that keep us from building the same alias twice.
_proxies: dict[str, _ProxyEntry] = {}
_locks: dict[str, asyncio.Lock] = {}


async def _build_proxy(alias: str, reg: dict) -> _ProxyEntry:
    """Create, start, and return a running proxy sub-app for one alias."""
    # A protocol-aware proxy to the backend. Built from the URL => a fresh
    # backend session per request (stateless on our side).
    proxy = create_proxy(reg["targetUrl"])
    # Our DB-backed limiter for this alias runs inside the proxy's pipeline.
    proxy.add_middleware(DbRateLimitMiddleware(alias, reg.get("rateLimit")))
    # The ASGI sub-app. stateless_http => no per-connection session kept.
    app = proxy.http_app(path="/mcp", stateless_http=True)

    # A FastMCP http_app needs its ASGI *lifespan* running (it starts a session
    # manager task group). We run that lifespan in its own background task so the
    # task group is entered AND exited in the same task (anyio requires this).
    # The task just starts it, signals ready, and waits until we ask it to stop.
    ready = asyncio.Event()
    shutdown_event = asyncio.Event()

    async def _runner():
        async with app.router.lifespan_context(app):
            ready.set()
            await shutdown_event.wait()

    task = asyncio.create_task(_runner())
    await ready.wait()  # don't serve until the session manager is up
    return _ProxyEntry(app, task, shutdown_event, reg)


async def _teardown(entry: _ProxyEntry) -> None:
    """Stop a proxy's lifespan and wait for its task to finish."""
    entry.shutdown_event.set()
    with contextlib.suppress(Exception):
        await entry.task


async def _get_proxy(alias: str) -> _ProxyEntry | None:
    """Return a running proxy for ``alias``, building/refreshing from the DB as
    needed. Returns ``None`` if the alias is not registered."""
    entry = _proxies.get(alias)
    # Fast path: cached and still within its TTL.
    if entry is not None and (time.monotonic() - entry.built_at) < PROXY_TTL_SECONDS:
        return entry

    # Slow path: (re)validate against the DB. Lock per alias so concurrent
    # requests for the same alias build it only once.
    lock = _locks.setdefault(alias, asyncio.Lock())
    async with lock:
        # Re-check after acquiring the lock — someone may have built it already.
        entry = _proxies.get(alias)
        if entry is not None and (time.monotonic() - entry.built_at) < PROXY_TTL_SECONDS:
            return entry

        reg = await registry.get_registration(alias)

        if reg is None:
            # Alias was deleted: tear down any stale proxy we still hold.
            if entry is not None:
                await _teardown(entry)
                _proxies.pop(alias, None)
            return None

        if entry is not None:
            if entry.registration == reg:
                # Unchanged — just extend the TTL, keep the running proxy.
                entry.built_at = time.monotonic()
                return entry
            # Changed (new URL or rate limit): replace it.
            await _teardown(entry)
            _proxies.pop(alias, None)

        new_entry = await _build_proxy(alias, reg)
        _proxies[alias] = new_entry
        return new_entry


# --- The dynamic proxy dispatch (raw ASGI) --------------------------------
# Mounted at "/mcp". Note: Starlette's Mount does NOT rewrite scope["path"] for a
# bare ASGI app — it leaves the path absolute ("/mcp/jira/mcp") and sets
# root_path="/mcp". So we strip root_path ourselves to get the alias.


async def _dispatch(scope, receive, send) -> None:
    if scope["type"] != "http":
        return
    root = scope.get("root_path", "")          # "/mcp"
    full = scope["path"]                        # "/mcp/jira/mcp"
    rel = full[len(root):] if full.startswith(root) else full  # "/jira/mcp"
    rel = rel.lstrip("/")                       # "jira/mcp"
    alias, _, _tail = rel.partition("/")        # alias="jira", tail="mcp"

    if not alias:
        await JSONResponse({"error": "missing alias"}, status_code=404)(scope, receive, send)
        return

    entry = await _get_proxy(alias)
    if entry is None:
        await JSONResponse(
            {"error": f"No MCP server registered for alias '{alias}'"},
            status_code=404,
        )(scope, receive, send)
        return

    # Rewrite the path so the sub-app sees a clean request at its own endpoint
    # "/mcp". The trailing segment of the incoming path (the client "/mcp"
    # convention) is intentionally dropped; the proxy already targets the exact
    # backend URL. Query string and body pass through untouched.
    sub_scope = dict(scope)
    sub_scope["path"] = "/mcp"
    sub_scope["raw_path"] = b"/mcp"
    sub_scope["root_path"] = ""
    await entry.app(sub_scope, receive, send)


# --- Management API -------------------------------------------------------


async def register(request: Request) -> JSONResponse:
    data = await request.json()
    alias = data.get("alias")
    target_url = data.get("targetUrl")
    if not alias or not target_url:
        return JSONResponse(
            {"error": "both 'alias' and 'targetUrl' are required"}, status_code=400
        )
    doc = await registry.register_alias(alias, target_url, data.get("rateLimit"))
    return JSONResponse(doc, status_code=201)


async def registrations(request: Request) -> JSONResponse:
    return JSONResponse(await registry.list_registrations())


async def unregister(request: Request) -> JSONResponse:
    alias = request.path_params["alias"]
    deleted = await registry.delete_alias(alias)
    # Also drop any locally-cached running proxy for this alias right away.
    entry = _proxies.pop(alias, None)
    if entry is not None:
        await _teardown(entry)
    return JSONResponse({"deleted": deleted}, status_code=200 if deleted else 404)


async def health(request: Request) -> JSONResponse:
    return JSONResponse({"status": "ok"})


# --- App assembly ---------------------------------------------------------


@contextlib.asynccontextmanager
async def _lifespan(app: Starlette) -> AsyncIterator[None]:
    # Create the DB indexes once, at startup. This is the only place it runs;
    # handlers assume the indexes already exist.
    await db.ensure_indexes_once()
    try:
        yield
    finally:
        # On shutdown, stop every running proxy cleanly.
        for alias in list(_proxies):
            await _teardown(_proxies.pop(alias))


app = Starlette(
    lifespan=_lifespan,
    routes=[
        Route("/health", health, methods=["GET"]),
        Route("/register", register, methods=["POST"]),
        Route("/registrations", registrations, methods=["GET"]),
        Route("/register/{alias}", unregister, methods=["DELETE"]),
        Mount("/mcp", app=_dispatch),  # everything under /mcp/{alias}/...
    ],
)
