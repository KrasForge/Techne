"""Stdio MCP stand-in for the Noesis gateway: claim_get serves noesis-evidence.v1 bundles from a directory."""

import json
import sys
from pathlib import Path

from mcp.server.fastmcp import FastMCP

ROOT = Path(sys.argv[1])
mcp = FastMCP("noesis")


@mcp.tool()
def claim_get(claim_id: str) -> dict:
    """Return the evidence bundle for a claim."""
    path = ROOT / (claim_id.replace("/", "__") + ".json")
    return json.loads(path.read_text()) if path.is_file() else {"error": "claim_not_found"}


if __name__ == "__main__":
    mcp.run()
