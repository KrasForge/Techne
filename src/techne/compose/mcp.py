"""COMPOSE-04 MCP authoring bridge: ``python -m techne.compose.mcp --project DIR --workspace DIR --noesis DIR``.

Five tools over stdio for Techne: ``inspect_outline``, ``patch_block``, ``audit_citations``,
``render_preview`` and ``stage_publication``. Rendering stays out of the worker process. Techne
reaches them through ``invoke_capability`` with executor grants for ``mcp:techne-compose/<tool>``.
A contract error comes back as ``{"error": code, "detail": ...}``, so the model can correct itself.
"""

import argparse
import json
import os
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP

from techne.compose.authoring import Authoring
from techne.compose.citations import FixtureNoesis, NoesisSource
from techne.compose.noesis import DEFAULT_NOESIS_TOKEN_ENV, LiveNoesis, NoesisTLSConfig
from techne.contract import ContractError


def _safe(call: Any) -> dict[str, Any]:
    try:
        result: dict[str, Any] = call()
        return result
    except ContractError as exc:
        return {"error": exc.code, "detail": exc.detail}


def build(authoring: Authoring) -> FastMCP:
    server = FastMCP("techne-compose")

    @server.tool()
    def inspect_outline() -> dict[str, Any]:
        """Blocks of the draft with depth, epistemic role, citations and a short preview."""
        return _safe(authoring.inspect_outline)

    @server.tool()
    def patch_block(block_id: str, text: str | None = None, caption: str | None = None, role: str | None = None,
                    cites: list[str] | None = None, new_citations: dict[str, str] | None = None,
                    asset: str | None = None, new_assets: dict[str, dict[str, str]] | None = None,
                    audit_reason: str | None = None) -> dict[str, Any]:
        """Edit one block. new_citations maps a citation key to a Noesis claim id; new_assets adds pinned
        assets ({path, media_type, sha256}). Removing a citation or moving a cited_fact/quote to another
        role needs an audit_reason (recorded as an audit delta)."""
        return _safe(lambda: authoring.patch_block(block_id, text=text, caption=caption, role=role, cites=cites,
                                                   new_citations=new_citations, asset=asset, new_assets=new_assets,
                                                   audit_reason=audit_reason))

    @server.tool()
    def audit_citations() -> dict[str, Any]:
        """Lock new citations, re-check every citation against Noesis and check the layout."""
        return _safe(authoring.audit_citations)

    @server.tool()
    def render_preview(page: int = 1) -> dict[str, Any]:
        """Typeset one page to an SVG in the workspace; overflowing lines are outlined in red."""
        return _safe(lambda: authoring.render_preview(page))

    @server.tool()
    def stage_publication(key: str, target: str = "modulo:reviewer-inbox") -> dict[str, Any]:
        """Build the gated release and stage a praxis.effect-proposal for Reviewer Inbox approval."""
        return _safe(lambda: authoring.stage_publication(key, target))

    return server


def main() -> None:
    parser = argparse.ArgumentParser(prog="techne-compose-mcp")
    parser.add_argument("--project", type=Path, required=True)
    parser.add_argument("--workspace", type=Path, required=True)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--noesis", type=Path)
    source.add_argument("--noesis-url")
    parser.add_argument("--noesis-token-env", default=DEFAULT_NOESIS_TOKEN_ENV)
    parser.add_argument("--noesis-cert", type=Path)
    parser.add_argument("--noesis-key", type=Path)
    parser.add_argument("--noesis-ca", type=Path)
    parser.add_argument("--keys-env", default="TECHNE_OVERRIDE_KEYS")
    args = parser.parse_args()
    raw = os.environ.get(args.keys_env)
    keys = {k: str(v).encode() for k, v in json.loads(raw).items()} if raw else {}
    tls_given = any((args.noesis_cert, args.noesis_key, args.noesis_ca))
    noesis: NoesisSource
    if args.noesis is not None:
        if tls_given:
            raise ContractError("invalid_tls_config", "--noesis-cert/--noesis-key/--noesis-ca require --noesis-url")
        noesis = FixtureNoesis(args.noesis)
    else:
        token_env = str(args.noesis_token_env or DEFAULT_NOESIS_TOKEN_ENV)
        raw_token = os.environ.get(token_env)
        token = raw_token.strip() if raw_token and raw_token.strip() else None
        if token is None and token_env != DEFAULT_NOESIS_TOKEN_ENV:
            raise ContractError("noesis_auth_failed", f"{token_env} is not set")
        tls = NoesisTLSConfig(cert=args.noesis_cert, key=args.noesis_key, ca=args.noesis_ca) if tls_given else None
        noesis = LiveNoesis(args.noesis_url, token=token, tls=tls)
    build(Authoring(args.project, args.workspace, noesis, keys)).run()


if __name__ == "__main__":
    main()
