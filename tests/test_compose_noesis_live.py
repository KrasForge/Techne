"""TECHNE-101: live Noesis v2.1 HTTP/MCP binding for ``techne compose lock`` and ``audit``."""

from __future__ import annotations

import asyncio
import copy
import datetime
import ipaddress
import json
import shutil
import socket
import ssl
import threading
import time
from contextlib import contextmanager
from typing import Any

import pytest
import uvicorn
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError

from compose_fixtures import project, write_evidence
from techne.cli import build_parser, main
from techne.compose.citations import FixtureNoesis, Project, audit, lock, verify_export
from techne.compose.noesis import (
    DEFAULT_NOESIS_TOKEN_ENV,
    NOESIS_ANSWER_SCHEMA,
    NOESIS_ARTIFACT_SCHEMA,
    NOESIS_BUNDLE_SCHEMA,
    LiveNoesis,
    NoesisTLSConfig,
    normalize_noesis_bundle,
    normalize_noesis_url,
    verify_citation_span_response,
    verify_noesis_bundle,
)
from techne.contract import ContractError, canonical, sha256_bytes


def _noesis_sha(text: str) -> str:
    return sha256_bytes(text.encode("utf-8"))


def _identify(obj: dict[str, Any]) -> str:
    return sha256_bytes(canonical(obj))


def _make_bundle(
    claim: str,
    *,
    docs: list[tuple[str, str, str, int, str, str, bool]] | None = None,
    verdict: str = "SUPPORTED",
    min_origins: int = 1,
    effective_origins: int | None = None,
    as_of: str = "2026-12-20T12:00:00.000000Z",
    created_at: str = "2026-12-20T12:00:00.000000Z",
    contradictions: list[str] | None = None,
    table: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Construct a valid ``noesis.evidence-bundle-v1`` matching Noesis v2.1's exact schema and digests.

    Each entry in ``docs`` is ``(pub_id, source_key, body, revision, quote, stance, withdrawn)``.
    """
    if docs is None and table is None:
        quote = "Retail prices absorbed 42% of port tariff increases — roughly €18 per tonne."
        body = f"Café report — intro.\n{quote}\nAppendix."
        docs = [("pub-port-1", "ports/pass-through", body, 1, quote, "supports", False)]

    publications: list[dict[str, Any]] = []
    documents: dict[str, str] = {}
    citations: list[dict[str, Any]] = []

    for pub_id, source_key, body, revision, quote, stance, withdrawn in docs or []:
        doc_sha = _noesis_sha(body)
        documents[doc_sha] = body
        start = body.index(quote)
        end = start + len(quote)
        quote_sha = _noesis_sha(quote)
        recorded_at = f"2026-12-0{min(revision, 9)}T00:00:00.000000Z"
        valid_at = "2026-12-01T00:00:00.000000Z"
        publications.append(
            {
                "pub_id": pub_id,
                "source_key": source_key,
                "revision": revision,
                "doc_sha256": doc_sha,
                "area": "trade",
                "title": f"Report {source_key}",
                "url": f"https://data.example/{source_key}",
                "canonical_url": f"https://data.example/{source_key}",
                "publisher": f"Publisher {pub_id}",
                "upstream": [],
                "valid_at": valid_at,
                "recorded_at": recorded_at,
                "withdrawn": withdrawn,
            }
        )
        citations.append(
            {
                "pub_id": pub_id,
                "doc_sha256": doc_sha,
                "start_char": start,
                "end_char": end,
                "quote": quote,
                "quote_sha256": quote_sha,
                "stance": stance,
                "judged_by": "statement-v1",
                "source_key": source_key,
                "revision": revision,
                "title": f"Report {source_key}",
                "url": f"https://data.example/{source_key}",
                "publisher": f"Publisher {pub_id}",
                "valid_at": valid_at,
                "recorded_at": recorded_at,
            }
        )

    eff = effective_origins if effective_origins is not None else (len(citations) if table is None else 1)
    answer_body: dict[str, Any] = {
        "schema": NOESIS_ANSWER_SCHEMA,
        "claim": claim,
        "verdict": verdict,
        "reason": f"verdict {verdict} for {claim}",
        "as_of": {"valid_at": as_of, "recorded_at": as_of},
        "area": "trade",
        "min_independent_origins": min_origins,
        "effective_origins": eff,
        "citations": citations,
        "table": table,
        "origins": {
            "supports": {"method": "graph", "publications": len(citations), "effective_origins": eff, "clusters": [], "links": []},
            "refutes": {"method": "graph", "publications": 0, "effective_origins": 0, "clusters": [], "links": []},
        },
        "ledger": {
            "contradictions": list(contradictions or []),
            "missing": [] if verdict != "ABSTAIN" else ["more independent origins"],
            "undecided": [],
        },
    }
    answer = answer_body | {"answer_id": _identify(answer_body)}
    bundle_body: dict[str, Any] = {
        "schema": NOESIS_BUNDLE_SCHEMA,
        "created_at": created_at,
        "answer": answer,
        "publications": publications,
        "lineage": [],
        "documents": [{"doc_sha256": sha, "text": text} for sha, text in sorted(documents.items())],
    }
    return bundle_body | {"bundle_sha256": _identify(bundle_body)}


class MockNoesisState:
    """Mutable state backing our local FastMCP Streamable HTTP mock Noesis v2.1 server."""

    def __init__(self, *, required_tokens: dict[str, set[str]] | None = None) -> None:
        self.required_tokens = required_tokens
        self.bundles: dict[str, dict[str, Any]] = {}
        self.spans: dict[tuple[str, int, int], dict[str, Any]] = {}
        self.artifacts: dict[str, str] = {}
        self.force_spill: bool = False
        self.tamper_artifact_body: bool = False
        self.tamper_span_mode: str | None = None  # "quote", "unverified", "tool_error", "doc_sha"
        self.advance_clock: bool = True
        self.clock_tick: int = 0
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.last_scopes: set[str] | None = None

    def register_bundle(self, claim_id: str, bundle: dict[str, Any]) -> None:
        self.bundles[claim_id] = bundle
        docs = {d["doc_sha256"]: d["text"] for d in bundle["documents"]}
        for cit in bundle["answer"]["citations"]:
            body = docs[cit["doc_sha256"]]
            self.spans[(cit["pub_id"], cit["start_char"], cit["end_char"])] = {
                **cit,
                "verified": True,
                "before": body[max(0, cit["start_char"] - 20) : cit["start_char"]],
                "after": body[cit["end_char"] : cit["end_char"] + 20],
                "document_chars": len(body),
            }

    def next_timestamp(self) -> str:
        self.clock_tick += 1
        return f"2026-12-25T10:00:{self.clock_tick:02d}.000000Z"


def _build_mock_noesis_app(state: MockNoesisState) -> Any:
    mcp_server = FastMCP("noesis", stateless_http=True)

    def _require_read_scope() -> None:
        if state.last_scopes is not None and "knowledge:read" not in state.last_scopes:
            raise ToolError("missing_scope: this needs the scope knowledge:read")

    @mcp_server.tool()
    def export_evidence_bundle(claim: str) -> dict[str, Any]:
        _require_read_scope()
        state.calls.append(("export_evidence_bundle", {"claim": claim}))
        if claim not in state.bundles:
            raise ToolError(f"claim_not_found: no bundle for {claim}")
        bundle = copy.deepcopy(state.bundles[claim])
        if state.advance_clock and bundle.get("schema") == NOESIS_BUNDLE_SCHEMA:
            ts = state.next_timestamp()
            answer = dict(bundle["answer"])
            answer["as_of"] = {"valid_at": ts, "recorded_at": ts}
            answer.pop("answer_id", None)
            answer["answer_id"] = _identify(answer)
            bundle["created_at"] = ts
            bundle["answer"] = answer
            bundle.pop("bundle_sha256", None)
            bundle["bundle_sha256"] = _identify(bundle)
        if state.force_spill:
            text = json.dumps(bundle, ensure_ascii=False, indent=1)
            digest = _noesis_sha(text)
            state.artifacts[digest] = text + (" tampered" if state.tamper_artifact_body else "")
            return {
                "schema": NOESIS_ARTIFACT_SCHEMA,
                "uri": f"artifact://{digest}",
                "sha256": digest,
                "byte_size": len(text.encode("utf-8")),
                "lines": text.count("\n") + 1,
                "summary": {"claim": claim},
                "schema_summary": {"schema": "str"},
                "head_preview": text[:80],
            }
        return bundle

    @mcp_server.tool()
    def get_citation_span(
        pub_id: str,
        start_char: int,
        end_char: int,
        quote_sha256: str | None = None,
        context: int = 200,
    ) -> dict[str, Any]:
        _require_read_scope()
        state.calls.append(
            (
                "get_citation_span",
                {"pub_id": pub_id, "start_char": start_char, "end_char": end_char, "quote_sha256": quote_sha256},
            )
        )
        if state.tamper_span_mode == "tool_error":
            raise ToolError("quote_digest_mismatch: the text at span is not the one that was cited")
        key = (pub_id, start_char, end_char)
        if key not in state.spans:
            raise ToolError(f"unknown_publication: no span for {pub_id}")
        span = copy.deepcopy(state.spans[key])
        if quote_sha256 is not None and span["quote_sha256"] != quote_sha256 and state.tamper_span_mode is None:
            raise ToolError("quote_digest_mismatch: digest mismatch")
        if state.tamper_span_mode == "quote":
            span["quote"] = span["quote"] + " [TAMPERED]"
        elif state.tamper_span_mode == "unverified":
            span["verified"] = False
        elif state.tamper_span_mode == "doc_sha":
            span["doc_sha256"] = "0" * 64
        return span

    @mcp_server.resource("artifact://{sha256}", mime_type="application/json")
    def whole_artifact(sha256: str) -> str:
        _require_read_scope()
        if sha256 not in state.artifacts:
            raise ValueError(f"unknown_artifact: {sha256}")
        return state.artifacts[sha256]

    inner = mcp_server.streamable_http_app()

    async def app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] == "http" and state.required_tokens is not None:
            headers = {k.lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
            auth_header = headers.get(b"authorization", "")
            token = auth_header[7:].strip() if auth_header.lower().startswith("bearer ") else ""
            scopes = state.required_tokens.get(token)
            if scopes is None:
                body = b'{"detail":"unauthorized"}'
                await send(
                    {
                        "type": "http.response.start",
                        "status": 401,
                        "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())],
                    }
                )
                await send({"type": "http.response.body", "body": body})
                return
            state.last_scopes = scopes
        else:
            state.last_scopes = None
        await inner(scope, receive, send)

    return app


@contextmanager
def _serve_mock_noesis(
    state: MockNoesisState,
    *,
    ssl_certfile: str | None = None,
    ssl_keyfile: str | None = None,
    ssl_ca_certs: str | None = None,
    ssl_cert_reqs: int = ssl.CERT_NONE,
):
    app = _build_mock_noesis_app(state)
    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=0,
        log_level="error",
        ssl_certfile=ssl_certfile,
        ssl_keyfile=ssl_keyfile,
        ssl_ca_certs=ssl_ca_certs,
        ssl_cert_reqs=ssl_cert_reqs,
    )
    server = uvicorn.Server(config)
    error_box: list[BaseException] = []

    def run() -> None:
        try:
            asyncio.run(server.serve())
        except BaseException as exc:
            error_box.append(exc)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10.0
    while not server.started:
        if error_box:
            raise error_box[0]
        assert time.monotonic() < deadline, "mock Noesis server failed to start"
        time.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    scheme = "https" if ssl_certfile else "http"
    try:
        yield f"{scheme}://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10.0)


def _issue_pki(root):
    """Create a local CA, server cert (IP:127.0.0.1), and client cert for mTLS tests."""
    now = datetime.datetime.now(datetime.UTC)
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Test Noesis CA")])
    ca_ski = x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key())
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(ca_ski, critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(ca_ski), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    ca_path = root / "ca.crt"
    ca_path.write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))

    def issue_leaf(name: str, *, server_san: bool = False):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
        builder = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(ca_name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(minutes=5))
            .not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(ca_ski), critical=False)
        )
        if server_san:
            builder = builder.add_extension(
                x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
                critical=False,
            )
        cert = builder.sign(ca_key, hashes.SHA256())
        cert_path = root / f"{name}.crt"
        key_path = root / f"{name}.key"
        cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        key_path.write_bytes(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.TraditionalOpenSSL,
                serialization.NoEncryption(),
            )
        )
        return cert_path, key_path

    server_cert, server_key = issue_leaf("server", server_san=True)
    client_cert, client_key = issue_leaf("client")
    return ca_path, server_cert, server_key, client_cert, client_key


def _populate_essay_bundles(state: MockNoesisState) -> None:
    quote_1 = "Across twelve ports, retail prices absorbed 42% of tariff changes — €18/t on average."
    body_1 = f"Port Tariff Study (Résumé).\n{quote_1}\nMethodology follows."
    state.register_bundle(
        "claim/pass-through-042",
        _make_bundle(
            "claim/pass-through-042",
            docs=[("pub-pass-1", "ports/pass-through", body_1, 1, quote_1, "supports", False)],
        ),
    )
    quote_2 = "Perishables moved first and furthest across the 2014–2024 panel."
    body_2 = f"Fresh goods panel.\n{quote_2}\nEnd of extract."
    state.register_bundle(
        "claim/perishables",
        _make_bundle(
            "claim/perishables",
            docs=[("pub-perish-1", "ports/perishables", body_2, 1, quote_2, "supports", False)],
        ),
    )


# --- Pure unit tests for URL/TLS config, bundle verification, span verification, normalization ---


def test_normalize_noesis_url_and_tls_validation(tmp_path):
    assert normalize_noesis_url("http://127.0.0.1:8100") == "http://127.0.0.1:8100/mcp"
    assert normalize_noesis_url("http://127.0.0.1:8100/") == "http://127.0.0.1:8100/mcp"
    assert normalize_noesis_url("https://noesis.internal:8101/mcp") == "https://noesis.internal:8101/mcp"
    assert normalize_noesis_url("https://noesis.internal:8101/custom") == "https://noesis.internal:8101/custom"
    with pytest.raises(ContractError) as exc:
        normalize_noesis_url("ftp://127.0.0.1:8100")
    assert exc.value.code == "invalid_noesis_url"

    cert = tmp_path / "client.crt"
    key = tmp_path / "client.key"
    cert.write_text("dummy")
    key.write_text("dummy")
    with pytest.raises(ContractError) as exc:
        NoesisTLSConfig(cert=cert, key=None)
    assert exc.value.code == "invalid_tls_config"
    with pytest.raises(ContractError) as exc:
        NoesisTLSConfig(ca=tmp_path / "missing.crt")
    assert exc.value.code == "invalid_tls_config"
    with pytest.raises(ContractError) as exc:
        LiveNoesis("http://127.0.0.1:8100", tls=NoesisTLSConfig(cert=cert, key=key))
    assert exc.value.code == "invalid_tls_config"


def test_verify_noesis_bundle_valid_and_fail_closed_tampering():
    bundle = _make_bundle("claim/utf8-check")
    verified = verify_noesis_bundle(bundle, expected_claim="claim/utf8-check")
    normalized = normalize_noesis_bundle(verified, claim_id="claim/utf8-check")
    assert normalized["status"] == "supported"
    assert normalized["locator"]["kind"] == "noesis_span"
    assert "€18" in normalized["excerpt"]

    # 1. Tampered bundle_sha256
    bad_bundle_sha = copy.deepcopy(bundle)
    bad_bundle_sha["bundle_sha256"] = "0" * 64
    with pytest.raises(ContractError) as exc:
        verify_noesis_bundle(bad_bundle_sha)
    assert exc.value.code == "bundle_digest_mismatch"

    # 2. Tampered answer_id (even with recomputed bundle_sha256)
    bad_answer_id = copy.deepcopy(bundle)
    bad_answer_id["answer"]["answer_id"] = "1" * 64
    bad_answer_id["bundle_sha256"] = _identify({k: v for k, v in bad_answer_id.items() if k != "bundle_sha256"})
    with pytest.raises(ContractError) as exc:
        verify_noesis_bundle(bad_answer_id)
    assert exc.value.code == "answer_digest_mismatch"

    # 3. Tampered document text (recomputed bundle_sha256)
    bad_doc = copy.deepcopy(bundle)
    bad_doc["documents"][0]["text"] += " altered"
    bad_doc["bundle_sha256"] = _identify({k: v for k, v in bad_doc.items() if k != "bundle_sha256"})
    with pytest.raises(ContractError) as exc:
        verify_noesis_bundle(bad_doc)
    assert exc.value.code == "document_digest_mismatch"

    # 4. Tampered quote text / wrong UTF-8 span offsets (even with valid answer_id & bundle_sha256)
    bad_span = copy.deepcopy(bundle)
    bad_span["answer"]["citations"][0]["start_char"] += 1
    bad_span["answer"]["answer_id"] = _identify({k: v for k, v in bad_span["answer"].items() if k != "answer_id"})
    bad_span["bundle_sha256"] = _identify({k: v for k, v in bad_span.items() if k != "bundle_sha256"})
    with pytest.raises(ContractError) as exc:
        verify_noesis_bundle(bad_span)
    assert exc.value.code == "citation_span_mismatch"

    # 5. Tampered quote_sha256 (even with matching slice & valid outer digests)
    bad_quote_sha = copy.deepcopy(bundle)
    bad_quote_sha["answer"]["citations"][0]["quote_sha256"] = "f" * 64
    bad_quote_sha["answer"]["answer_id"] = _identify({k: v for k, v in bad_quote_sha["answer"].items() if k != "answer_id"})
    bad_quote_sha["bundle_sha256"] = _identify({k: v for k, v in bad_quote_sha.items() if k != "bundle_sha256"})
    with pytest.raises(ContractError) as exc:
        verify_noesis_bundle(bad_quote_sha)
    assert exc.value.code == "quote_digest_mismatch"

    # 6. Wrong claim returned
    with pytest.raises(ContractError) as exc:
        verify_noesis_bundle(bundle, expected_claim="claim/other")
    assert exc.value.code == "claim_mismatch"


def test_verify_noesis_bundle_status_mappings_and_table_claims():
    withdrawn_bundle = _make_bundle(
        "claim/withdrawn",
        docs=[("pub-w", "src/w", "Withdrawn claim text.", 1, "Withdrawn claim text.", "supports", True)],
    )
    assert normalize_noesis_bundle(verify_noesis_bundle(withdrawn_bundle), claim_id="claim/withdrawn")["status"] == "retracted"

    contradicted_bundle = _make_bundle(
        "claim/conflict",
        docs=[("pub-c", "src/c", "Claim is refuted.", 1, "Claim is refuted.", "refutes", False)],
        verdict="ABSTAIN",
        contradictions=["pub-c"],
    )
    assert normalize_noesis_bundle(verify_noesis_bundle(contradicted_bundle), claim_id="claim/conflict")["status"] == "contradicted"

    table_bundle = _make_bundle(
        "claim/table-10",
        docs=[],
        verdict="SUPPORTED",
        table={
            "where": {"port": "rotterdam"},
            "comparison": "equals",
            "value": "42",
            "figure": {"snapshot_id": "snap-2026-01", "value": 42},
            "row": {"port": "rotterdam", "value": 42},
            "citation": {
                "area": "trade",
                "dataset": "tariffs",
                "asset": "tariffs.parquet",
                "snapshot_id": "snap-2026-01",
                "file_sha256": "b" * 64,
                "recorded_at": "2026-12-01T00:00:00.000000Z",
            },
            "statistics": {},
        },
    )
    normalized = normalize_noesis_bundle(verify_noesis_bundle(table_bundle), claim_id="claim/table-10")
    assert normalized["status"] == "supported"
    assert normalized["locator"]["kind"] == "noesis_table"
    assert normalized["source"]["revision_id"] == "snap-2026-01"


def test_verify_citation_span_response_checks():
    quote = "Exact UTF-8 quote — 100%."
    qsha = _noesis_sha(quote)
    good = {"pub_id": "p1", "doc_sha256": "a" * 64, "start_char": 5, "end_char": 5 + len(quote), "quote": quote,
            "quote_sha256": qsha, "verified": True}
    assert verify_citation_span_response(good, pub_id="p1", start_char=5, end_char=5 + len(quote), quote_sha256=qsha) == good
    with pytest.raises(ContractError) as exc:
        verify_citation_span_response({**good, "verified": False}, pub_id="p1", start_char=5, end_char=5 + len(quote),
                                      quote_sha256=qsha)
    assert exc.value.code == "citation_span_mismatch"
    with pytest.raises(ContractError) as exc:
        verify_citation_span_response({**good, "quote": quote + "!"}, pub_id="p1", start_char=5, end_char=5 + len(quote),
                                      quote_sha256=qsha)
    assert exc.value.code == "citation_span_mismatch"


def test_cli_parser_default_token_env_and_mutual_exclusivity():
    parser, _ = build_parser()
    lock_args = parser.parse_args(["compose", "lock", "essay", "--noesis-url", "http://127.0.0.1:8100"])
    assert lock_args.noesis_token_env == DEFAULT_NOESIS_TOKEN_ENV
    audit_args = parser.parse_args(["compose", "audit", "essay", "--noesis-url", "http://127.0.0.1:8100"])
    assert audit_args.noesis_token_env == DEFAULT_NOESIS_TOKEN_ENV
    with pytest.raises(SystemExit):
        parser.parse_args(["compose", "lock", "essay", "--noesis", "dir", "--noesis-url", "http://127.0.0.1:8100"])
    with pytest.raises(SystemExit):
        parser.parse_args(["compose", "audit", "essay"])


# --- Live local HTTP/MCP mock-server tests ---


@pytest.mark.parametrize("force_spill", [False, True])
def test_compose_lock_audit_and_release_over_live_http_mcp(tmp_path, monkeypatch, capsys, force_spill):
    token = "techne-reader-token-0123456789abcdef"
    state = MockNoesisState(required_tokens={token: {"knowledge:read"}})
    state.force_spill = force_spill
    _populate_essay_bundles(state)
    proj = Project(project(tmp_path / "essay"))
    monkeypatch.setenv(DEFAULT_NOESIS_TOKEN_ENV, token)

    with _serve_mock_noesis(state) as base_url:
        # Works with base URL (auto-appends /mcp) AND explicit /mcp path.
        assert main(["compose", "lock", str(proj.root), "--noesis-url", base_url]) == 0
        assert "locked 2 citation(s)" in capsys.readouterr().out
        assert proj.lock_path.is_file()
        entries = proj.lock()["entries"]
        assert set(entries) == {"noesis:claim/pass-through-042", "noesis:claim/perishables"}
        assert entries["noesis:claim/pass-through-042"]["locator"]["kind"] == "noesis_span"

        # Audit passes even though mock server advances created_at / as_of on every call.
        assert main(["compose", "audit", str(proj.root), "--noesis-url", f"{base_url}/mcp"]) == 0
        assert json.loads(capsys.readouterr().out) == []

        # Live get_citation_span cross-verification was invoked for both claims.
        span_calls = [args for name, args in state.calls if name == "get_citation_span"]
        assert {c["pub_id"] for c in span_calls} == {"pub-pass-1", "pub-perish-1"}

        # Gated release build against live Noesis produces a self-verifying offline export.
        out = tmp_path / "build"
        assert main(["compose", "build", str(proj.root), "--release", "--noesis-url", base_url,
                     "--out", str(out), "--targets", "pdf,html"]) == 0
        capsys.readouterr()

        # Silent source edit on Noesis is caught by live audit as stale_source_revision.
        edited_quote = "Across twelve ports, retail prices absorbed 48% of tariff changes — €21/t."
        edited_body = f"Revised study.\n{edited_quote}\n"
        state.register_bundle(
            "claim/pass-through-042",
            _make_bundle(
                "claim/pass-through-042",
                docs=[("pub-pass-1", "ports/pass-through", edited_body, 2, edited_quote, "supports", False)],
            ),
        )
        assert main(["compose", "audit", str(proj.root), "--noesis-url", base_url]) == 1
        findings = json.loads(capsys.readouterr().out)
        assert len(findings) == 1
        assert findings[0]["code"] == "stale_source_revision"
        assert findings[0]["block_id"] == "fact-pass"

    # Release export verifies completely offline with network disabled.
    shutil.copytree(out / "release", tmp_path / "offline-release")

    def no_network(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("offline verify-export must not touch the network")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(socket, "create_connection", no_network)
    assert verify_export(tmp_path / "offline-release", {}) == []
    assert main(["compose", "verify-export", str(tmp_path / "offline-release")]) == 0


@pytest.mark.parametrize("tamper_mode", ["quote", "unverified", "tool_error", "doc_sha"])
def test_tampered_live_span_fails_closed_in_lock_and_audit(tmp_path, monkeypatch, capsys, tamper_mode):
    token = "techne-reader-token-0123456789abcdef"
    state = MockNoesisState(required_tokens={token: {"knowledge:read"}})
    _populate_essay_bundles(state)
    monkeypatch.setenv(DEFAULT_NOESIS_TOKEN_ENV, token)

    # First verify lock fails closed and writes no lock file when live span is tampered.
    proj_lock = Project(project(tmp_path / "essay-lock"))
    state.tamper_span_mode = tamper_mode
    with _serve_mock_noesis(state) as base_url:
        assert main(["compose", "lock", str(proj_lock.root), "--noesis-url", base_url]) == 2
        err = capsys.readouterr().err
        assert "citation_span_mismatch" in err
        assert not proj_lock.lock_path.exists()

        # Now lock cleanly, then enable span tampering before audit: audit MUST fail closed (exit 2).
        state.tamper_span_mode = None
        proj_audit = Project(project(tmp_path / "essay-audit"))
        assert main(["compose", "lock", str(proj_audit.root), "--noesis-url", base_url]) == 0
        capsys.readouterr()

        state.tamper_span_mode = tamper_mode
        assert main(["compose", "audit", str(proj_audit.root), "--noesis-url", base_url]) == 2
        assert "citation_span_mismatch" in capsys.readouterr().err


def test_tampered_spilled_artifact_fails_closed(tmp_path, monkeypatch, capsys):
    token = "techne-reader-token-0123456789abcdef"
    state = MockNoesisState(required_tokens={token: {"knowledge:read"}})
    state.force_spill = True
    state.tamper_artifact_body = True
    _populate_essay_bundles(state)
    proj = Project(project(tmp_path / "essay"))
    monkeypatch.setenv(DEFAULT_NOESIS_TOKEN_ENV, token)

    with _serve_mock_noesis(state) as base_url:
        assert main(["compose", "lock", str(proj.root), "--noesis-url", base_url]) == 2
        assert "artifact_digest_mismatch" in capsys.readouterr().err
        assert not proj.lock_path.exists()


def test_auth_failures_fail_closed_and_custom_token_env_works(tmp_path, monkeypatch, capsys):
    good_token = "valid-noesis-reader-0123456789abcdef"
    wrong_scope_token = "monitor-only-token-0123456789abcdef"
    state = MockNoesisState(
        required_tokens={
            good_token: {"knowledge:read"},
            wrong_scope_token: {"knowledge:subscriptions:write"},
        }
    )
    _populate_essay_bundles(state)
    proj = Project(project(tmp_path / "essay"))

    with _serve_mock_noesis(state) as base_url:
        # 1. Missing default NOESIS_MCP_TOKEN -> HTTP 401 -> noesis_auth_failed
        monkeypatch.delenv(DEFAULT_NOESIS_TOKEN_ENV, raising=False)
        assert main(["compose", "lock", str(proj.root), "--noesis-url", base_url]) == 2
        assert "noesis_auth_failed" in capsys.readouterr().err
        assert not proj.lock_path.exists()

        # 2. Wrong Bearer token -> HTTP 401 -> noesis_auth_failed
        monkeypatch.setenv(DEFAULT_NOESIS_TOKEN_ENV, "wrong-token-0000000000000000")
        assert main(["compose", "lock", str(proj.root), "--noesis-url", base_url]) == 2
        assert "noesis_auth_failed" in capsys.readouterr().err

        # 3. Missing knowledge:read scope -> ToolError missing_scope -> noesis_auth_failed
        monkeypatch.setenv(DEFAULT_NOESIS_TOKEN_ENV, wrong_scope_token)
        assert main(["compose", "lock", str(proj.root), "--noesis-url", base_url]) == 2
        assert "noesis_auth_failed" in capsys.readouterr().err

        # 4. Explicit custom --noesis-token-env unset -> fails closed immediately
        monkeypatch.delenv("CUSTOM_NOESIS_TOKEN", raising=False)
        assert main(["compose", "lock", str(proj.root), "--noesis-url", base_url,
                     "--noesis-token-env", "CUSTOM_NOESIS_TOKEN"]) == 2
        assert "noesis_auth_failed" in capsys.readouterr().err

        # 5. Explicit custom --noesis-token-env set -> lock succeeds, then wrong token fails audit closed
        monkeypatch.setenv("CUSTOM_NOESIS_TOKEN", good_token)
        assert main(["compose", "lock", str(proj.root), "--noesis-url", base_url,
                     "--noesis-token-env", "CUSTOM_NOESIS_TOKEN"]) == 0
        capsys.readouterr()

        monkeypatch.setenv("CUSTOM_NOESIS_TOKEN", "revoked-token-00000000000000")
        assert main(["compose", "audit", str(proj.root), "--noesis-url", base_url,
                     "--noesis-token-env", "CUSTOM_NOESIS_TOKEN"]) == 2
        assert "noesis_auth_failed" in capsys.readouterr().err


def test_mutual_tls_live_lock_and_audit(tmp_path, monkeypatch, capsys):
    pki_dir = tmp_path / "pki"
    pki_dir.mkdir()
    ca_cert, server_cert, server_key, client_cert, client_key = _issue_pki(pki_dir)

    token = "mtls-noesis-reader-0123456789abcdef"
    state = MockNoesisState(required_tokens={token: {"knowledge:read"}})
    _populate_essay_bundles(state)
    proj = Project(project(tmp_path / "essay"))
    monkeypatch.setenv(DEFAULT_NOESIS_TOKEN_ENV, token)

    with _serve_mock_noesis(
        state,
        ssl_certfile=str(server_cert),
        ssl_keyfile=str(server_key),
        ssl_ca_certs=str(ca_cert),
        ssl_cert_reqs=ssl.CERT_REQUIRED,
    ) as base_url:
        # Full mTLS (cert + key + CA) + Bearer token succeeds for lock and audit.
        tls_args = ["--noesis-ca", str(ca_cert), "--noesis-cert", str(client_cert), "--noesis-key", str(client_key)]
        assert main(["compose", "lock", str(proj.root), "--noesis-url", base_url, *tls_args]) == 0
        capsys.readouterr()
        assert main(["compose", "audit", str(proj.root), "--noesis-url", base_url, *tls_args]) == 0
        assert json.loads(capsys.readouterr().out) == []

        # Missing client certificate fails closed against CERT_REQUIRED mTLS listener.
        assert main(["compose", "audit", str(proj.root), "--noesis-url", base_url, "--noesis-ca", str(ca_cert)]) == 2
        missing_cert_err = capsys.readouterr().err
        assert "noesis_tls_error" in missing_cert_err or "noesis_unreachable" in missing_cert_err

        # Untrusted server CA fails closed with explicit TLS error.
        assert main(["compose", "audit", str(proj.root), "--noesis-url", base_url]) == 2
        assert "noesis_tls_error" in capsys.readouterr().err

        # TLS flags combined with --noesis DIR fail closed.
        assert main(["compose", "audit", str(proj.root), "--noesis", str(tmp_path), "--noesis-ca", str(ca_cert)]) == 2
        assert "invalid_tls_config" in capsys.readouterr().err


def test_live_audit_catches_contradicted_retracted_and_missing_claims_and_verify_span(tmp_path, monkeypatch, capsys):
    token = "techne-reader-token-0123456789abcdef"
    state = MockNoesisState(required_tokens={token: {"knowledge:read"}})
    _populate_essay_bundles(state)
    proj = Project(project(tmp_path / "essay"))
    monkeypatch.setenv(DEFAULT_NOESIS_TOKEN_ENV, token)

    with _serve_mock_noesis(state) as base_url:
        assert main(["compose", "lock", str(proj.root), "--noesis-url", base_url]) == 0
        capsys.readouterr()

        # Direct LiveNoesis.verify_span succeeds on valid locked span and fails on tampered digest.
        client = LiveNoesis(base_url, token=token)
        loc = proj.lock()["entries"]["noesis:claim/pass-through-042"]["locator"]
        verified = client.verify_span(loc["pub_id"], loc["start_char"], loc["end_char"], loc["quote_sha256"])
        assert verified["verified"] is True
        with pytest.raises(ContractError) as exc:
            client.verify_span(loc["pub_id"], loc["start_char"], loc["end_char"], "0" * 64)
        assert exc.value.code == "citation_span_mismatch"

        # 1. Contradicted claim on live Noesis -> contradicted_claim_unresolved
        refute_quote = "Perishables did not move first in the revised panel."
        state.register_bundle(
            "claim/perishables",
            _make_bundle(
                "claim/perishables",
                docs=[("pub-perish-2", "ports/perishables", refute_quote, 2, refute_quote, "refutes", False)],
                verdict="REFUTED",
            ),
        )
        assert main(["compose", "audit", str(proj.root), "--noesis-url", base_url]) == 1
        [finding] = json.loads(capsys.readouterr().out)
        assert finding["code"] == "contradicted_claim_unresolved" and finding["block_id"] == "quote-1"

        # 2. Withdrawn source on live Noesis -> retracted_source
        retracted_quote = "Perishables moved first and furthest across the 2014–2024 panel."
        state.register_bundle(
            "claim/perishables",
            _make_bundle(
                "claim/perishables",
                docs=[("pub-perish-1", "ports/perishables", retracted_quote, 1, retracted_quote, "supports", True)],
                verdict="SUPPORTED",
            ),
        )
        assert main(["compose", "audit", str(proj.root), "--noesis-url", base_url]) == 1
        [finding] = json.loads(capsys.readouterr().out)
        assert finding["code"] == "retracted_source" and finding["block_id"] == "quote-1"

        # 3. Deleted/missing claim on live Noesis -> unverifiable_citation
        del state.bundles["claim/perishables"]
        assert main(["compose", "audit", str(proj.root), "--noesis-url", base_url]) == 1
        [finding] = json.loads(capsys.readouterr().out)
        assert finding["code"] == "unverifiable_citation" and finding["block_id"] == "quote-1"


def test_offline_noesis_dir_fallback_remains_100_percent_backward_compatible(tmp_path, monkeypatch, capsys):
    noesis_dir = tmp_path / "noesis"
    write_evidence(noesis_dir, "claim/pass-through-042")
    write_evidence(noesis_dir, "claim/perishables", page=9)
    proj = Project(project(tmp_path / "essay"))

    def no_network(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("offline --noesis DIR must never touch the network")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(socket, "create_connection", no_network)

    assert main(["compose", "lock", str(proj.root), "--noesis", str(noesis_dir)]) == 0
    assert "locked 2 citation(s)" in capsys.readouterr().out
    assert main(["compose", "audit", str(proj.root), "--noesis", str(noesis_dir)]) == 0
    assert json.loads(capsys.readouterr().out) == []

    # Direct Python API unchanged.
    assert audit(proj, FixtureNoesis(noesis_dir)) == []
    assert set(lock(proj, FixtureNoesis(noesis_dir))["entries"]) == {
        "noesis:claim/pass-through-042",
        "noesis:claim/perishables",
    }
