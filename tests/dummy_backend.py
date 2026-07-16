"""A tiny FastMCP server used as a fake backend for local testing.

It exposes one tool, `hello`. Run it, register it with the forwarder, then call
it *through* the forwarder to prove end-to-end forwarding works.

    python tests/dummy_backend.py     # serves on http://127.0.0.1:9000/mcp
"""

from fastmcp import FastMCP

mcp = FastMCP("dummy-backend")


@mcp.tool
def hello(name: str) -> str:
    """Return a friendly greeting."""
    return f"Hello, {name}!"


if __name__ == "__main__":
    # stateless_http mirrors how real backends run in this setup (no sessions).
    mcp.run(transport="http", host="127.0.0.1", port=9000, stateless_http=True)
