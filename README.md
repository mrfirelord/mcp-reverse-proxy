# MCP Forwarder

A dynamic, stateless **reverse proxy for MCP servers**, built on
[FastMCP](https://gofastmcp.com). You register backend MCP servers under short
aliases, then reach any of them through a single front door:

```
register  { "alias": "jira", "targetUrl": "https://atlassian.jira.com/map" }

client → http://<app>/mcp/jira/mcp   ⇒   forwarded to https://atlassian.jira.com/map
```

## How it works

- **Protocol-aware proxying.** Each alias is served by a real FastMCP proxy
  (`create_proxy(targetUrl)`). An incoming request to `/mcp/<alias>/…` is routed
  to that alias's proxy, which speaks MCP to the backend. Proxies are built
  **lazily** from the database on first use and cached per process with a short
  TTL, so a `register` / `delete` on any machine propagates fleet-wide.
- **Stateless & horizontally scalable.** Each proxy keeps no session
  (`stateless_http=True`, plus a fresh backend session per request), and all
  shared state (the registry, rate-limit counters) lives in **AWS DocumentDB**,
  so any instance behind a load balancer can serve any request.
- **Per-alias rate limiting** as a FastMCP middleware backed by an atomic
  DocumentDB fixed-window counter, so the limit is correct across every machine
  (not per-process). It counts tool calls; when the limit is hit the caller
  receives an MCP error (not an HTTP 429), which is the MCP-native behaviour.

## Project layout

| File | Purpose |
|------|---------|
| `app/config.py` | Environment-driven configuration |
| `app/db.py` | DocumentDB/MongoDB async client + indexes |
| `app/registry.py` | alias → targetUrl storage |
| `app/ratelimit.py` | per-alias distributed rate-limit logic (DB counter) |
| `app/ratelimit_middleware.py` | that limiter wired in as a FastMCP middleware |
| `app/main.py` | the Starlette app: lazy per-alias proxies + management API (`app` is the ASGI entrypoint) |
| `tests/dummy_backend.py` | a fake FastMCP backend for local testing |
| `tests/smoke_test.py` | end-to-end test |

## Setup (new to Python? follow these exactly)

We use [`uv`](https://docs.astral.sh/uv/) — a fast Python package manager. Install
it once: `curl -LsSf https://astral.sh/uv/install.sh | sh`.

```bash
cd mcp-forwarder

# Create an isolated environment. FastMCP + PyMongo async are safest on
# Python 3.12/3.13; pin it in case your system Python is newer.
uv venv --python 3.12
source .venv/bin/activate

# Install dependencies (incl. the dev extra for the smoke test).
uv pip install -e ".[dev]"

# Copy the example config.
cp .env.example .env
```

> No `uv`? The plain-Python equivalent is:
> `python3.12 -m venv .venv && source .venv/bin/activate && pip install -e ".[dev]"`

## Run it locally

Open **four terminals** (all with the venv activated where relevant):

```bash
# 1) A local MongoDB (DocumentDB is API-compatible, so this proves the logic).
docker run --rm -p 27017:27017 mongo

# 2) A dummy backend MCP server on :9000.
python tests/dummy_backend.py

# 3) The forwarder on :8000. `--env-file .env` loads your config.
uvicorn app.main:app --port 8000 --env-file .env

# 4) The end-to-end smoke test.
python tests/smoke_test.py
```

A successful run prints the registered aliases, the tool call result coming back
from the backend through the proxy, the rate-limit responses, and finally
`SMOKE TEST PASSED ✅`.

## Management API

| Method & path | Purpose |
|---------------|---------|
| `POST /register` | `{"alias","targetUrl","rateLimit?":{"requests","windowSeconds"}}` |
| `GET /registrations` | list all aliases |
| `DELETE /register/{alias}` | remove an alias |
| `GET /health` | liveness probe |
| `ANY /mcp/{alias}/…` | the proxy endpoint MCP clients connect to |

## Deploying against AWS DocumentDB

Set `MONGODB_URI` to your DocumentDB connection string and `DOCDB_CA_PATH` to the
downloaded [Amazon RDS CA bundle](https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem)
(`global-bundle.pem`). The app enables TLS automatically when `DOCDB_CA_PATH` is
set. Run multiple instances behind a load balancer — they share all state via
DocumentDB.

## Known limitations (v1, by design)

- Every tool call hits DocumentDB for the rate-limit update. Registry lookups
  are cached per process for `PROXY_TTL_SECONDS`, so they don't hit the DB on
  every request.
- `/register` is unauthenticated — add auth before any shared environment.
- Rate limiting is per-alias only (not per-caller / per-IP).
- DocumentDB is used for rate limiting per the team's operability preference;
  a Redis-style store would cut per-request latency if that ever matters.
