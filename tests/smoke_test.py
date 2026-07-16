"""End-to-end smoke test.

Prerequisites (each in its own terminal):
  1. A MongoDB running locally:     docker run -p 27017:27017 mongo
  2. The dummy backend:             python tests/dummy_backend.py
  3. The forwarder:                 uvicorn app.main:app --port 8000

Then run:                           python tests/smoke_test.py

It (a) registers the dummy backend under two aliases, (b) calls a tool through
the forwarder to prove forwarding works, and (c) hammers a tightly-limited alias
to prove the per-alias rate limit returns 429.
"""

import asyncio

import httpx
from fastmcp import Client

FORWARDER = "http://127.0.0.1:8000"
BACKEND = "http://127.0.0.1:9000/mcp"


async def main() -> None:
    async with httpx.AsyncClient() as http:
        # (a) Register the backend twice: one generous alias for the functional
        #     test, one tightly limited alias for the rate-limit test.
        r = await http.post(
            f"{FORWARDER}/register",
            json={"alias": "dummy", "targetUrl": BACKEND},
        )
        r.raise_for_status()
        print("registered:", r.json())

        r = await http.post(
            f"{FORWARDER}/register",
            json={
                "alias": "throttled",
                "targetUrl": BACKEND,
                "rateLimit": {"requests": 2, "windowSeconds": 60},
            },
        )
        r.raise_for_status()
        print("registered:", r.json())

    # (b) Talk to the backend THROUGH the forwarder using a real MCP client.
    async with Client(f"{FORWARDER}/mcp/dummy/mcp") as client:
        tools = await client.list_tools()
        print("tools via proxy:", [t.name for t in tools])
        assert any(t.name == "hello" for t in tools), "expected 'hello' tool"

        result = await client.call_tool("hello", {"name": "world"})
        print("hello result:", result.data)
        assert "Hello, world!" in str(result.data)

    # (c) Rate limit: 'throttled' allows 2 requests / 60s. Fire raw MCP POSTs and
    #     expect a 429 once the window is used up.
    async with httpx.AsyncClient() as http:
        got_429 = False
        for i in range(10):
            resp = await http.post(
                f"{FORWARDER}/mcp/throttled/mcp",
                json={"jsonrpc": "2.0", "id": i, "method": "tools/list", "params": {}},
                headers={
                    "content-type": "application/json",
                    "accept": "application/json, text/event-stream",
                },
            )
            print(f"  throttled call {i}: HTTP {resp.status_code}")
            if resp.status_code == 429:
                got_429 = True
                break
        assert got_429, "expected a 429 from the per-alias rate limit"

    print("\nSMOKE TEST PASSED ✅")


if __name__ == "__main__":
    asyncio.run(main())
