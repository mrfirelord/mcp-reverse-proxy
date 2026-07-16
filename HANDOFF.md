# MCP Forwarder — Session Handoff

> Read this first if you're a Claude session continuing this project on a new machine.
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

The trailing `/mcp` in the incoming path is the MCP-client convention and is
**dropped** — requests go to *exactly* the stored `targetUrl` (it is the backend's
complete endpoint, not a prefix).

## Decisions made (agreed with the user — don't relitigate)

- **Forwarding = transparent HTTP reverse proxy.** We do NOT parse MCP; we forward
  the raw request byte-for-byte and stream the response back (incl. SSE). Safe
  because all incoming requests are valid MCP and every target is a real FastMCP
  endpoint. (User chose this over FastMCP's protocol-parsing `as_proxy`.)
- **Stateless & horizontally scalable.** Runs on many machines behind a load
  balancer. No shared in-app state; all state lives in the database. It's fine to
  hit the DB on every request in v1 (no caching).
- **Persistence = AWS DocumentDB** (MongoDB-API compatible). Also used for the
  rate limiter. The architect prefers DocDB over Redis for operability.
- **Sessions disabled** for v1 — callers may send MCP requests without
  `initialize`. We forward `mcp-session-id` and all other headers, so a backend
  that *does* use sessions still works end-to-end; the proxy itself keeps none.
- **Forward all headers** except hop-by-hop (`host`, `content-length`,
  `connection`, `keep-alive`, `transfer-encoding`, `upgrade`, `proxy-*`, `te`,
  `trailer`). `Authorization`, tracing, etc. pass straight through.
- **Rate limiting = per target alias** (protect each backend from overload),
  DocDB-backed atomic fixed-window counter so the limit is correct across all
  machines (FastMCP's built-in limiter is in-memory/per-process → wrong here).

### "Based on FastMCP" nuance
The app owns the whole `/mcp/*` namespace to route by alias, so it's served as a
Starlette/ASGI app — the same stack FastMCP produces via `http_app()`. We keep a
`FastMCP` instance as the base (its own MCP endpoint moved to `/_internal/mcp` so
it never collides with `/mcp/{alias}/...`). Backends and the test server are
FastMCP. The forwarding path itself is a transparent HTTP proxy.

## Current state: WORKING & VERIFIED end-to-end ✅

Ran MongoDB + a dummy FastMCP backend + the forwarder and the smoke test passed:
- Registration → aliases stored in DB.
- A real MCP `Client` called the `hello` tool **through the proxy** → got
  `Hello, world!` back from the backend, session-less.
- Per-alias rate limit (`throttled`, 2/60s) returned `200, 200, 429`.
- DB verified: registry docs correct, rate-limit buckets present, TTL `expireAt`
  index created.

### Environment facts discovered on the original machine
- Installed **FastMCP 3.4.4** (NOT 2.x). APIs used and confirmed present in 3.x:
  `mcp.custom_route(...)`, `mcp.http_app(path=..., stateless_http=...)`, and
  `mcp.run(transport="http", **transport_kwargs)` (host/port/stateless_http go
  through `**transport_kwargs`). `from fastmcp import Client` works.
- PyMongo **4.17** (native async `AsyncMongoClient`; we deliberately avoid Motor).
- The dev machine had a **native brew `mongod` on 127.0.0.1:27017**; a Docker
  Mongo on `*:27017` was redundant and the app used the host one over loopback.
  On the new machine just run one MongoDB (Docker is fine).

## Project layout

```
app/
  config.py       # env-driven config (MONGODB_URI, DB_NAME, DOCDB_CA_PATH, rate defaults, timeout)
  db.py           # PyMongo AsyncMongoClient (lazy singleton), collections, ensure_indexes_once() (TTL + unique)
  registry.py     # register / get / list / delete alias  (collection: registry)
  ratelimit.py    # check_rate_limit(alias) atomic fixed-window counter (collection: rate_limits)
  http_client.py  # shared httpx.AsyncClient (lazy singleton)
  forwarder.py    # forward(request): 404 unknown alias, 429 over limit, else stream to targetUrl
  main.py         # FastMCP instance + @custom_route routes; `app = mcp.http_app(path="/_internal/mcp", stateless_http=True)`
tests/
  dummy_backend.py  # FastMCP server on :9000 with a `hello(name)` tool
  smoke_test.py     # end-to-end: register, call via proxy, prove 429
pyproject.toml    # deps: fastmcp>=2.3, httpx, pymongo>=4.9, uvicorn ; dev extra: anyio
.env.example
README.md         # step-by-step run guide (novice-friendly)
```

### HTTP surface
| Method & path | Purpose |
|---|---|
| `POST /register` | body `{"alias","targetUrl","rateLimit?":{"requests","windowSeconds"}}` |
| `GET /registrations` | list aliases |
| `DELETE /register/{alias}` | remove alias |
| `GET /health` | liveness |
| `ANY /mcp/{alias}/{tail:path}` | the proxy MCP clients connect to |

## How to get running on the new machine

The user is **new to Python** — give exact commands. `.venv/` is gitignored, so
recreate it. FastMCP + PyMongo async are safest on **Python 3.12/3.13** (avoid
3.14 for now).

```bash
cd mcp-forwarder
python3.12 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"          # or: uv venv --python 3.12 && uv pip install -e ".[dev]"
cp .env.example .env

# Terminal 1: MongoDB (DocumentDB is API-compatible; local Mongo proves the logic)
docker run --rm -p 27017:27017 mongo
# Terminal 2: dummy backend
python tests/dummy_backend.py
# Terminal 3: the forwarder
uvicorn app.main:app --port 8000
# Terminal 4: end-to-end test → prints "SMOKE TEST PASSED ✅"
python tests/smoke_test.py
```

## What's left / next steps (v1 gaps, by design)

1. **Auth on `/register`** — currently open. Add a guard before any shared env.
   *(User was asked and hasn't answered yet — offer this first.)*
2. **AWS DocumentDB wiring** — set `MONGODB_URI` to the cluster string and
   `DOCDB_CA_PATH` to the Amazon RDS `global-bundle.pem`; the app enables TLS
   automatically when `DOCDB_CA_PATH` is set. Test connectivity against a real
   cluster (DocDB has some MongoDB feature gaps — verify TTL index + `find_one_and_update`
   upsert behave; they're standard and expected to work).
3. No registry caching yet (hits DB every request) — fine for v1; revisit if hot.
4. Rate limiting is per-alias only (not per-caller/IP).
5. Not yet a git repo, no CI, no Dockerfile for the app itself — add if desired.

## Notes for the continuing session
- There is a plan file at `~/.claude/plans/shiny-doodling-flask.md` on the
  original machine (won't transfer) — this HANDOFF supersedes it.
- Verify behavior by actually running the smoke test, not just reading code.
- Keep code heavily commented; the user is learning Python.
