"""The transparent reverse proxy.

An incoming request to ``/mcp/{alias}/...`` is forwarded byte-for-byte to the
backend registered under ``alias``. We do NOT parse the MCP protocol — we treat
the request and response as opaque HTTP. This is safe because every incoming
request is a valid MCP request and every target is a real FastMCP endpoint.

Because we forward all headers (including ``mcp-session-id``) and keep no state
of our own, the proxy is fully stateless: any app instance can serve any
request, and sessions (if a backend uses them) still work end-to-end.

MCP Streamable HTTP responses may be a single JSON body OR a long-lived
``text/event-stream`` (SSE). We therefore stream the backend response straight
back to the caller rather than buffering it.
"""

from starlette.background import BackgroundTask
from starlette.requests import Request
from starlette.responses import JSONResponse, StreamingResponse

from . import db, http_client, ratelimit, registry

# Hop-by-hop headers are connection-specific and must not be blindly copied.
# httpx recomputes Host/Content-Length for us from the outbound request.
_HOP_BY_HOP = {
    "host",
    "content-length",
    "connection",
    "keep-alive",
    "transfer-encoding",
    "upgrade",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
}


def _forwardable(headers) -> list[tuple[str, str]]:
    """Copy headers except hop-by-hop ones. Everything else (Authorization,
    Accept, mcp-session-id, tracing headers, ...) passes straight through."""
    return [(k, v) for k, v in headers if k.lower() not in _HOP_BY_HOP]


async def forward(request: Request) -> StreamingResponse | JSONResponse:
    await db.ensure_indexes_once()

    alias = request.path_params["alias"]

    # 1. Which backend does this alias point at?
    reg = await registry.get_registration(alias)
    if reg is None:
        return JSONResponse(
            {"error": f"No MCP server registered for alias '{alias}'"},
            status_code=404,
        )

    # 2. Per-alias rate limit (shared across all machines via the database).
    allowed, limit, window = await ratelimit.check_rate_limit(alias, reg.get("rateLimit"))
    if not allowed:
        return JSONResponse(
            {
                "error": "rate limit exceeded",
                "alias": alias,
                "limit": limit,
                "windowSeconds": window,
            },
            status_code=429,
        )

    # 3. Forward to exactly the registered targetUrl. The stored URL is the
    #    backend's complete MCP endpoint; the trailing "/mcp" segment in the
    #    incoming path is the client convention and is intentionally dropped.
    target_url = reg["targetUrl"]
    body = await request.body()
    client = http_client.get_client()

    backend_request = client.build_request(
        method=request.method,
        url=target_url,
        params=request.url.query or None,  # preserve any query string
        headers=_forwardable(request.headers.items()),
        content=body,
    )
    # stream=True: start receiving without buffering the whole (possibly SSE) body.
    backend_response = await client.send(backend_request, stream=True)

    # 4. Relay status + headers + streamed body back to the caller. aiter_raw()
    #    yields undecoded bytes, and we keep the backend's Content-Encoding, so
    #    the payload stays consistent.
    return StreamingResponse(
        backend_response.aiter_raw(),
        status_code=backend_response.status_code,
        headers=dict(_forwardable(backend_response.headers.items())),
        background=BackgroundTask(backend_response.aclose),
    )
