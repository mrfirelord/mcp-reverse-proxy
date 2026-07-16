"""End-to-end smoke test.

Prerequisites (each in its own terminal):
  1. A MongoDB running locally:     docker run -p 27017:27017 mongo
  2. A backend MCP server:          python tests/dummy_backend.py   (serves :9000)
  3. The forwarder:                 uvicorn app.main:app --port 8000

Then run:                           python tests/smoke_test.py

It (a) registers the backend under two aliases, (b) calls a tool through the
forwarder with a real MCP client to prove protocol-aware forwarding works, and
(c) hammers a tightly-limited alias to prove the per-alias rate limit rejects
the call.

Note: because the forwarder is protocol-aware (each alias is a FastMCP proxy),
a rate-limit rejection surfaces as an MCP tool error (an exception on the
client), not an HTTP 429.
"""

import asyncio

import httpx
from fastmcp import Client

FORWARDER = "http://127.0.0.1:8000"
BACKEND = "http://127.0.0.1:9000/mcp"


async def main() -> None:
    # (a) Register the backend twice: one generous alias for the functional
    #     test, one tightly limited alias for the rate-limit test.
    async with httpx.AsyncClient() as http:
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
    #     The bundled dummy_backend exposes `hello(name)`.
    async with Client(f"{FORWARDER}/mcp/dummy/mcp") as client:
        tools = await client.list_tools()
        print("tools via proxy:", [t.name for t in tools])
        assert any(t.name == "hello" for t in tools), "expected 'hello' tool"

        result = await client.call_tool("hello", {"name": "world"})
        print("hello via proxy ->", result.data)
        assert "Hello, world!" in str(result.data)

    # (c) Rate limit: 'throttled' allows 2 tool calls / 60s. The 3rd call should
    #     be rejected with an MCP error mentioning the rate limit.
    async with Client(f"{FORWARDER}/mcp/throttled/mcp") as client:
        rejected = False
        for i in range(1, 5):
            try:
                await client.call_tool("hello", {"name": f"call{i}"})
                print(f"  throttled call {i}: OK")
            except Exception as e:
                print(f"  throttled call {i}: REJECTED -> {str(e)[:70]}")
                rejected = True
                break
        assert rejected, "expected a rate-limit rejection on the throttled alias"

    print("\nSMOKE TEST PASSED ✅")


if __name__ == "__main__":
    asyncio.run(main())
