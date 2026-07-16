# MCP Forwarder

A dynamic, stateless **reverse proxy for MCP servers**, built on
[FastMCP](https://gofastmcp.com). You register backend MCP servers under short
aliases, then reach any of them through a single front door:

```
register  { "alias": "jira", "targetUrl": "https://atlassian.jira.com/map" }

client → http://<app>/mcp/jira/mcp   ⇒   forwarded to https://atlassian.jira.com/map
```

## How it works

- **Transparent forwarding.** An incoming request to `/mcp/<alias>/…` is
  forwarded byte-for-byte to that alias's `targetUrl`, and the response
  (including streaming SSE) is streamed straight back. The app does not parse
  MCP — it treats it as opaque HTTP. All headers are forwarded (auth, tracing,
  `mcp-session-id`) except connection-specific hop-by-hop headers.
- **Stateless & horizontally scalable.** The app keeps no request state in
  memory. All shared state (the registry, rate-limit counters) lives in
  **AWS DocumentDB**, so any instance behind a load balancer can serve any
  request. Sessions are disabled — callers may send MCP requests without
  `initialize`.
- **Per-alias rate limiting** using an atomic DocumentDB fixed-window counter,
  so the limit is correct across every machine (not per-process).

## Project layout

| File | Purpose |
|------|---------|
| `app/config.py` | Environment-driven configuration |
| `app/db.py` | DocumentDB/MongoDB async client + indexes |
| `app/registry.py` | alias → targetUrl storage |
| `app/ratelimit.py` | per-alias distributed rate limiter |
| `app/http_client.py` | shared outbound HTTP client |
| `app/forwarder.py` | the transparent reverse proxy |
| `app/main.py` | FastMCP app + routes (`app` is the ASGI entrypoint) |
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

- Every request hits DocumentDB (registry lookup + rate-limit update); no
  caching yet.
- `/register` is unauthenticated — add auth before any shared environment.
- Rate limiting is per-alias only (not per-caller / per-IP).
- DocumentDB is used for rate limiting per the team's operability preference;
  a Redis-style store would cut per-request latency if that ever matters.
