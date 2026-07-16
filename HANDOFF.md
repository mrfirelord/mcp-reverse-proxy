# MCP Forwarder — Session Handoff

> Read this first if you're a Claude session continuing this project.
> It captures the goal, decisions, current state, and what's left.

## Goal

Build a Python app (on **FastMCP**) that acts as a **dynamic reverse proxy for MCP
servers**. Teams run many FastMCP backends (Jira MCP, Elasticsearch MCP, …).
Instead of clients knowing each backend URL, they register an alias once and then
reach any backend through a single front door, routed by URL path:

```
register  { "alias": "jira",          "targetUrl": "https://atlassian.jira.com/map" }
register  { "alias": "hellomcpserver", "targetUrl": "http://mypetproject.com/mcp" }

client → http://<app>/mcp/jira/mcp            ⇒ forwarded to https://atlassian.jira.com/map
client → http://<app>/mcp/hellomcpserver/mcp  ⇒ forwarded to http://mypetproject.com/mcp
```

The trailing `/mcp` in the incoming path is the MCP-client convention; the
per-alias proxy targets *exactly* the stored `targetUrl`.

## Decisions made (agreed with the user — don't relitigate)

- **Forwarding = protocol-aware FastMCP proxy.** Each alias is served by a real
  FastMCP proxy built with `create_proxy(targetUrl)` (FastMCP 3.x; `as_proxy` is
  the deprecated alias). The proxy speaks MCP to the backend, so FastMCP handles
  the protocol and our rate-limit *middleware* runs inside its pipeline. (This
  replaced an earlier transparent byte-for-byte HTTP proxy — that approach and
  its files were removed. See git history if you need it.)
- **Parent app = plain Starlette; children = FastMCP proxies.** The parent owns
  the `/mcp/{alias}/...` URL namespace and the management API. A FastMCP instance
  as the base added little and complicated lifespan handling — the FastMCP value
  lives in the per-alias proxies.
- **Stateless & horizontally scalable.** Proxies live in one process's memory
  and are built **lazily** from the DB on first use, cached per process with a
  short TTL (`PROXY_TTL_SECONDS`, 30s) so `register`/`delete` on any machine
  propagates fleet-wide. Each proxy keeps no session (`stateless_http=True` +
  fresh backend session per request), so any instance serves any request.
- **Persistence = AWS DocumentDB** (MongoDB-API compatible). Also used for the
  rate limiter. The architect prefers DocDB over Redis for operability.
- **Rate limiting = per target alias**, implemented as a FastMCP `Middleware`
  (`DbRateLimitMiddleware`) hooking `on_call_tool`, backed by a DocDB atomic
  fixed-window counter (correct across all machines; FastMCP's built-in limiter
  is in-memory/per-process → wrong here). It counts **tool calls** only, so the
  `initialize` handshake and `tools/list` discovery don't burn the budget.
  Rejection surfaces as an **MCP error** to the client, not an HTTP 429.

## Current state: WORKING & VERIFIED end-to-end ✅

Ran MongoDB + a FastMCP backend + the forwarder and the smoke test passed:
- Registration → aliases stored in DB.
- A real MCP `Client` called a tool **through the per-alias proxy** and got the
  backend's real result back.
- Per-alias rate limit (`throttled`, 2 tool calls / 60s) allowed calls 1–2 and
  rejected call 3 with an MCP rate-limit error.

### Environment facts
- **FastMCP 3.4.4**. Use `from fastmcp.server import create_proxy` (not the
  deprecated `FastMCP.as_proxy`). `proxy.add_middleware(...)`,
  `proxy.http_app(path="/mcp", stateless_http=True)`, `from fastmcp import Client`.
- A FastMCP `http_app` needs its **ASGI lifespan running** (it starts a session
  manager task group). We run each per-alias proxy's lifespan in its own
  background task (entered + exited in the same task — anyio requires this) and
  dispatch requests into the already-started sub-app.
- PyMongo **4.17** (native async `AsyncMongoClient`; we deliberately avoid Motor).
- The user runs a scratch **user-management FastMCP backend on `:9000`** for
  testing (tools: `list_users`, etc.). `tests/dummy_backend.py` also defaults to
  `:9000`, so run it on another port if the scratch server is up.

## Project layout

```
app/
  config.py                # env-driven config (MONGODB_URI, DB_NAME, DOCDB_CA_PATH, rate defaults)
  db.py                    # PyMongo AsyncMongoClient (lazy singleton), collections, ensure_indexes_once()
  registry.py              # register / get / list / delete alias  (collection: registry)
  ratelimit.py             # check_rate_limit(alias) atomic fixed-window counter (collection: rate_limits)
  ratelimit_middleware.py  # DbRateLimitMiddleware: the limiter as a FastMCP middleware
  main.py                  # Starlette app: lazy per-alias create_proxy() + management routes; `app` is the ASGI entrypoint
tests/
  dummy_backend.py         # FastMCP server with a `hello(name)` tool
  smoke_test.py            # end-to-end: register, call via proxy, prove rate-limit rejection
pyproject.toml             # deps: fastmcp, httpx, pymongo>=4.9, uvicorn ; dev extra: anyio
.env.example
README.md                  # step-by-step run guide (novice-friendly)
```

### HTTP surface
| Method & path | Purpose |
|---|---|
| `POST /register` | body `{"alias","targetUrl","rateLimit?":{"requests","windowSeconds"}}` |
| `GET /registrations` | list aliases |
| `DELETE /register/{alias}` | remove alias (also evicts the local cached proxy) |
| `GET /health` | liveness |
| `ANY /mcp/{alias}/{tail}` | the proxy MCP clients connect to |

## How to get running

The user is **new to Python** — give exact commands. `.venv/` is gitignored, so
recreate it. Safest on **Python 3.12/3.13**.

```bash
cd mcp-forwarder
python3.12 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"          # or: uv venv --python 3.12 && uv pip install -e ".[dev]"
cp .env.example .env

# Terminal 1: MongoDB (DocumentDB is API-compatible; local Mongo proves the logic)
docker run --rm -p 27017:27017 mongo
# Terminal 2: a backend (use another port if :9000 is taken)
python tests/dummy_backend.py
# Terminal 3: the forwarder
uvicorn app.main:app --port 8000
# Terminal 4: end-to-end test → prints "SMOKE TEST PASSED ✅"
python tests/smoke_test.py
```

## What's left / next steps (v1 gaps, by design)

1. **Auth on `/register`** — currently open. Add a guard before any shared env.
   *(Was asked, still unanswered — offer this first.)*
2. **AWS DocumentDB wiring** — set `MONGODB_URI` to the cluster string and
   `DOCDB_CA_PATH` to the Amazon RDS `global-bundle.pem`; TLS enables
   automatically when `DOCDB_CA_PATH` is set. Verify TTL index + `find_one_and_update`
   upsert behave on a real cluster.
3. **Error handling in the proxy path** — decide behaviour when a backend is
   unreachable / slow (timeouts, surfaced error shape).
4. **Rate-limit granularity** — currently counts tool calls only; consider also
   counting resource reads / prompt gets if backends need protecting there.
5. Rate limiting is per-alias only (not per-caller/IP).
6. No CI or app Dockerfile yet.

## Who the user is / how to work with them (IMPORTANT — memory does not transfer)

These were saved to Claude's local memory on the previous machine, which does
**not** sync to a new machine. So they live here:

- **New to Python.** Explain Python fundamentals as they come up (venvs, async/
  await, imports, packaging). No question is too basic. Give exact commands.
- **Comes from Java; wants type hints everywhere.** Fully annotate signatures
  (params + return types) and prefer explicit over inferred. Java analogies land
  well when explaining Python concepts.
- **Keep code heavily commented.**
- The user has a scratch **user-management FastMCP backend on `:9000`** for
  testing (tools `list_users`, `get_user`, `create_user`, `update_user`,
  `delete_user`). It may or may not be running on the new machine.

## Where we left off (session 2026-07-16)

**Code state:** the pivot to the protocol-aware design (above) is complete and
verified end-to-end. Then we consolidated `ensure_indexes_once()` to run only in
the startup lifespan, and started adding type hints (`_lifespan` is annotated:
`(app: Starlette) -> AsyncIterator[None]`).

> ⚠️ **If continuing on a different machine, these changes must be committed and
> pushed first** — otherwise the new machine won't have them. A commit message
> was drafted; check `git log`/`git status` to see whether it landed.

**In-progress activity:** we're doing a **function-by-function walkthrough of
`app/main.py`**, with the user, explaining each in depth (Python concepts + Java
analogies). Covered so far: `register`, `_lifespan`, `_teardown`. 

**Next up in the walkthrough:** `_ProxyEntry` / `_build_proxy` / `_dispatch`
(and `_get_proxy`). Pick up there.

**Pending type-hint cleanup** (user wants these): `_ProxyEntry.__init__` params
(`app`, `task`, `shutdown_event`, `registration`) and the locals/inner funcs in
`_build_proxy` are still unannotated. Offer to annotate each function as you
review it.

## Notes for the continuing session
- Verify behavior by actually running the smoke test, not just reading code.
- Housekeeping: `.idea/` is untracked and probably should be gitignored;
  `uv.lock` is untracked and probably should be committed.
