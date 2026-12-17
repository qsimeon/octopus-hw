"""A two-tool FastMCP server for the run-record tests: python mcp_two_tools.py PORT."""
import sys

from fastmcp import FastMCP

mcp = FastMCP("run-record-test")


@mcp.tool()
def ping() -> str:
    return "pong"


@mcp.tool()
def add(a: int, b: int) -> int:
    return a + b


if __name__ == "__main__":
    print("two-tool server starting", flush=True)
    mcp.run(transport="http", host="127.0.0.1", port=int(sys.argv[1]), show_banner=False)
