"""The MCP Forwarder application.

This is a FastMCP app whose job is to route incoming MCP traffic to registered
backend MCP servers, based on the alias in the URL path:

    POST http://<app>/mcp/<alias>/mcp   ->   forwarded to that alias's targetUrl

It also exposes a small management API to register / list / remove aliases.

Run it with:  uvicorn app.main:app --host 0.0.0.0 --port 8000
"""

from fastmcp import FastMCP
from starlette.requests import Request
from starlette.responses import JSONResponse

from . import db, registry
from .forwarder import forward

# The forwarder is itself a FastMCP server. We do not expose any tools of our
# own; we only use FastMCP as the app framework and attach custom HTTP routes.
mcp = FastMCP("mcp-forwarder")


# --- Management API -------------------------------------------------------


@mcp.custom_route("/register", methods=["POST"])
async def register(request: Request) -> JSONResponse:
    """Register (or overwrite) an alias -> backend mapping.

    Body: {"alias": "jira", "targetUrl": "https://...",
           "rateLimit": {"requests": 100, "windowSeconds": 60}}  # rateLimit optional
    """
    await db.ensure_indexes_once()
    requestData = await request.json()
    alias = requestData.get("alias")
    target_url = requestData.get("targetUrl")
    if not alias or not target_url:
        return JSONResponse(
            {"error": "both 'alias' and 'targetUrl' are required"}, status_code=400
        )
    doc = await registry.register_alias(alias, target_url, data.get("rateLimit"))
    return JSONResponse(doc, status_code=201)


@mcp.custom_route("/registrations", methods=["GET"])
async def registrations(request: Request) -> JSONResponse:
    """List every registered alias."""
    await db.ensure_indexes_once()
    return JSONResponse(await registry.list_registrations())


@mcp.custom_route("/register/{alias}", methods=["DELETE"])
async def unregister(request: Request) -> JSONResponse:
    """Remove a single alias."""
    alias = request.path_params["alias"]
    deleted = await registry.delete_alias(alias)
    return JSONResponse({"deleted": deleted}, status_code=200 if deleted else 404)


@mcp.custom_route("/health", methods=["GET"])
async def health(request: Request) -> JSONResponse:
    """Liveness probe for the load balancer."""
    return JSONResponse({"status": "ok"})


# --- The proxy itself -----------------------------------------------------
# The {tail:path} captures the rest of the path (e.g. the trailing "mcp") so the
# whole /mcp/<alias>/... namespace is handled here.


@mcp.custom_route("/mcp/{alias}/{tail:path}", methods=["POST", "GET", "DELETE"])
async def proxy(request: Request):
    return await forward(request)


# The ASGI entrypoint. We move FastMCP's own MCP endpoint to /_internal/mcp so it
# never collides with the /mcp/<alias>/... proxy routes above. stateless_http
# means no per-connection session state is kept in memory.
app = mcp.http_app(path="/_internal/mcp", stateless_http=True)
