"""Distributed, per-alias rate limiting as a FastMCP *middleware*.

Instead of calling ``check_rate_limit`` by hand, FastMCP runs this middleware
automatically in the request pipeline of each per-alias proxy.

Why not FastMCP's built-in ``RateLimitingMiddleware``? It keeps its token
buckets *in memory, per process*. With several app machines behind a load
balancer, each machine would count on its own and the real limit would be N
times too high. We keep the counter in the database (see ``ratelimit.py``), so
the limit is correct across every instance. This class is just the thin FastMCP
"adapter" around that shared, stateless DB logic.

One instance of this middleware is created *per alias* (each per-alias proxy
gets its own), so the alias to count is baked in at construction time.
"""

from typing import Any

# The base class we extend, plus the type of the object each hook receives.
from fastmcp.server.middleware import Middleware, MiddlewareContext

# Raising this from a hook makes FastMCP return a proper MCP protocol error to
# the caller (it is an McpError subclass). This is how the built-in limiter
# rejects requests, so we reuse it for consistent behaviour.
from fastmcp.server.middleware.rate_limiting import RateLimitError

from . import ratelimit


class DbRateLimitMiddleware(Middleware):
    """Reject requests for one alias once its DB-backed window limit is hit.

    Args:
        alias: which registered backend this middleware guards.
        rate_limit: optional ``{"requests", "windowSeconds"}`` override stored
            with the registration; ``None`` means "use the app defaults".
    """

    def __init__(self, alias: str, rate_limit: dict | None = None):
        # No per-request state is stored on the instance — everything that
        # actually counts lives in the database. These two fields are just the
        # configuration for *which* alias/limit this instance guards.
        self.alias = alias
        self.rate_limit = rate_limit

    async def on_call_tool(self, context: MiddlewareContext, call_next) -> Any:
        """Runs once per **tool call**, before it reaches the backend.

        We hook ``on_call_tool`` (not the broader ``on_request``) on purpose:
        tool calls are the real backend load we want to protect. Protocol
        chatter like the ``initialize`` handshake and ``tools/list`` discovery
        would otherwise burn the budget without hitting the backend hard.

        ``call_next(context)`` is "let the call continue down the pipeline (and
        ultimately to the backend)". If we *don't* call it and raise instead,
        the call is rejected and never touches the backend.
        """
        # Atomic increment-and-check against the shared DB counter (see
        # ratelimit.py) so the limit is correct across every app instance.
        allowed, limit, window = await ratelimit.check_rate_limit(
            self.alias, self.rate_limit
        )

        if not allowed:
            # Rejected: surface a clear MCP error. The request is dropped here
            # and the backend is never contacted.
            raise RateLimitError(
                f"rate limit exceeded for alias '{self.alias}' "
                f"({limit} requests / {window}s)"
            )

        # Allowed: hand off to the next stage (eventually the backend), and
        # return whatever it produces back up the pipeline unchanged.
        return await call_next(context)
