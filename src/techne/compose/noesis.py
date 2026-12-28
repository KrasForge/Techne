"""Live Noesis v2.1 HTTP/MCP client and fail-closed evidence verification (TECHNE-101).

Connects ``techne compose lock``, ``techne compose audit``, and ``techne compose build --release``
to a live Noesis v2.1 Streamable HTTP MCP server (``export_evidence_bundle`` + ``get_citation_span``
+ ``artifact://<sha256>`` spill resources) over Bearer auth and optional mutual TLS.

Every live response is verified fail-closed before normalization into ``noesis-evidence.v1``:

- Spilled ``noesis.artifact-v1`` resources must match their declared SHA-256 over UTF-8 bytes.
- ``noesis.evidence-bundle-v1`` bundles must pass ``bundle_sha256``, ``answer_id``, document
  UTF-8 SHA-256, publication metadata, and exact Unicode character span grounding
  (``body[start_char:end_char] == quote`` and ``sha256(quote.encode("utf-8")) == quote_sha256``).
- Cited document spans are cross-verified live via ``get_citation_span`` with ``quote_sha256``,
  requiring ``verified is True`` and exact quote/offset/digest parity.
- Authentication failures (HTTP 401/403, missing scopes, unset explicit token env) and TLS errors
  fail closed with ``ContractError``.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import ssl
from collections.abc import Coroutine
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, TypeVar
from urllib.parse import urlsplit, urlunsplit

import httpx
from mcp import ClientSession, McpError
from mcp.client.streamable_http import streamable_http_client
from pydantic import AnyUrl

from techne.compose.citations import BUNDLE, parse_bundle
from techne.contract import ContractError, canonical, closed, is_sha256, pretty, sha256_bytes

DEFAULT_NOESIS_TOKEN_ENV = "NOESIS_MCP_TOKEN"
NOESIS_BUNDLE_SCHEMA = "noesis.evidence-bundle-v1"
NOESIS_ANSWER_SCHEMA = "noesis.answer-v1"
NOESIS_ARTIFACT_SCHEMA = "noesis.artifact-v1"

_T = TypeVar("_T")

_BUNDLE_KEYS = {"schema", "created_at", "answer", "publications", "lineage", "documents", "bundle_sha256"}
_ANSWER_KEYS = {
    "schema",
    "answer_id",
    "claim",
    "verdict",
    "reason",
    "as_of",
    "area",
    "min_independent_origins",
    "effective_origins",
    "citations",
    "table",
    "origins",
    "ledger",
}
_PUB_REQUIRED = {"pub_id", "source_key", "revision", "doc_sha256", "valid_at", "recorded_at", "withdrawn"}
_PUB_OPTIONAL = {"area", "title", "url", "canonical_url", "publisher", "upstream"}
_CITATION_REQUIRED = {
    "pub_id",
    "doc_sha256",
    "start_char",
    "end_char",
    "quote",
    "quote_sha256",
    "stance",
    "judged_by",
    "source_key",
    "revision",
    "valid_at",
    "recorded_at",
}
_CITATION_OPTIONAL = {"title", "url", "publisher"}


class _ClaimNotFound(Exception):
    """Raised internally when Noesis explicitly reports a claim does not exist."""


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _parse_iso(value: Any, where: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ContractError("invalid_evidence_bundle", f"{where}: ISO-8601 timestamp required")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ContractError("invalid_evidence_bundle", f"{where}: invalid timestamp ({exc})") from None
    if parsed.tzinfo is None:
        raise ContractError("invalid_evidence_bundle", f"{where}: timezone-aware UTC timestamp required")
    return parsed


def _run_async(coro: Coroutine[Any, Any, _T]) -> _T:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


def normalize_noesis_url(url: str) -> str:
    """Validate and normalize a Noesis v2.1 HTTP/MCP endpoint URL (appending ``/mcp`` if path is empty)."""
    cleaned = url.strip()
    parts = urlsplit(cleaned)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ContractError("invalid_noesis_url", f"expected http(s):// URL, got {url!r}")
    path = "/mcp" if parts.path in ("", "/") else parts.path
    return urlunsplit((parts.scheme, parts.netloc, path, parts.query, ""))


@dataclass(frozen=True)
class NoesisTLSConfig:
    """Optional mutual TLS / custom CA settings for ``--noesis-url``."""

    cert: Path | None = None
    key: Path | None = None
    ca: Path | None = None

    def __post_init__(self) -> None:
        if (self.cert is None) != (self.key is None):
            raise ContractError("invalid_tls_config", "--noesis-cert and --noesis-key must be provided together")
        for label, path in (("cert", self.cert), ("key", self.key), ("ca", self.ca)):
            if path is not None and not path.is_file():
                raise ContractError("invalid_tls_config", f"TLS {label} file not found: {path}")

    @property
    def configured(self) -> bool:
        return any((self.cert is not None, self.key is not None, self.ca is not None))

    def ssl_context(self) -> ssl.SSLContext:
        try:
            ctx = ssl.create_default_context(cafile=str(self.ca) if self.ca is not None else None)
            ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            if self.cert is not None and self.key is not None:
                ctx.load_cert_chain(str(self.cert), str(self.key))
        except OSError as exc:
            raise ContractError("invalid_tls_config", f"failed to initialize TLS context: {exc}") from None
        return ctx


def _verify_table(table: Any) -> None:
    closed(
        table,
        "invalid_evidence_bundle",
        "bundle.answer.table",
        {"where", "comparison", "value", "figure", "row", "citation", "statistics"},
    )
    citation = table["citation"]
    if not isinstance(citation, dict):
        raise ContractError("invalid_evidence_bundle", "bundle.answer.table.citation: object required")
    for field in ("area", "dataset", "asset", "snapshot_id", "file_sha256", "recorded_at"):
        if not isinstance(citation.get(field), str) or not citation[field]:
            raise ContractError("invalid_evidence_bundle", f"bundle.answer.table.citation.{field}: string required")
    if not is_sha256(citation["file_sha256"]):
        raise ContractError("invalid_evidence_bundle", "bundle.answer.table.citation.file_sha256: sha256 required")
    figure, row, where = table["figure"], table["row"], table["where"]
    if not isinstance(figure, dict) or not isinstance(row, dict) or not isinstance(where, dict):
        raise ContractError("invalid_evidence_bundle", "bundle.answer.table: figure/row/where objects required")
    if figure.get("snapshot_id") != citation["snapshot_id"]:
        raise ContractError("invalid_evidence_bundle", "bundle.answer.table: figure snapshot_id mismatch")
    for col, expected in where.items():
        if str(row.get(col)) != str(expected):
            raise ContractError("invalid_evidence_bundle", f"bundle.answer.table: row mismatch for {col}")


def verify_noesis_bundle(bundle: Any, *, expected_claim: str | None = None) -> dict[str, Any]:
    """Fail-closed SHA-256 and UTF-8 span grounding check for ``noesis.evidence-bundle-v1``."""
    closed(bundle, "invalid_evidence_bundle", "bundle", _BUNDLE_KEYS)
    if bundle["schema"] != NOESIS_BUNDLE_SCHEMA:
        raise ContractError("invalid_evidence_bundle", f"expected schema {NOESIS_BUNDLE_SCHEMA}")
    if not isinstance(bundle["created_at"], str) or not bundle["created_at"]:
        raise ContractError("invalid_evidence_bundle", "bundle.created_at: non-empty string required")
    if not is_sha256(bundle["bundle_sha256"]):
        raise ContractError("invalid_evidence_bundle", "bundle.bundle_sha256: sha256 required")
    unsigned = {k: v for k, v in bundle.items() if k != "bundle_sha256"}
    if not hmac.compare_digest(sha256_bytes(canonical(unsigned)), bundle["bundle_sha256"]):
        raise ContractError("bundle_digest_mismatch", "Noesis evidence bundle SHA-256 mismatch")

    answer = closed(bundle["answer"], "invalid_evidence_bundle", "bundle.answer", _ANSWER_KEYS)
    if answer["schema"] != NOESIS_ANSWER_SCHEMA:
        raise ContractError("invalid_evidence_bundle", f"bundle.answer.schema must be {NOESIS_ANSWER_SCHEMA}")
    if answer["verdict"] not in ("SUPPORTED", "REFUTED", "ABSTAIN"):
        raise ContractError("invalid_evidence_bundle", f"invalid verdict {answer['verdict']!r}")
    if not is_sha256(answer["answer_id"]):
        raise ContractError("invalid_evidence_bundle", "bundle.answer.answer_id: sha256 required")
    answer_unsigned = {k: v for k, v in answer.items() if k != "answer_id"}
    if not hmac.compare_digest(sha256_bytes(canonical(answer_unsigned)), answer["answer_id"]):
        raise ContractError("answer_digest_mismatch", "Noesis answer_id SHA-256 mismatch")
    if not isinstance(answer["claim"], str) or not answer["claim"].strip():
        raise ContractError("invalid_evidence_bundle", "bundle.answer.claim: non-empty string required")
    if expected_claim is not None and " ".join(answer["claim"].split()) != " ".join(expected_claim.split()):
        raise ContractError(
            "claim_mismatch",
            f"Noesis returned bundle for {answer['claim']!r}, expected {expected_claim!r}",
        )
    if not _is_int(answer["min_independent_origins"]) or answer["min_independent_origins"] < 1:
        raise ContractError("invalid_evidence_bundle", "bundle.answer.min_independent_origins: positive int required")
    if not _is_int(answer["effective_origins"]) or answer["effective_origins"] < 0:
        raise ContractError("invalid_evidence_bundle", "bundle.answer.effective_origins: non-negative int required")

    as_of = closed(answer["as_of"], "invalid_evidence_bundle", "bundle.answer.as_of", {"valid_at", "recorded_at"})
    as_of_valid = _parse_iso(as_of["valid_at"], "bundle.answer.as_of.valid_at")
    as_of_recorded = _parse_iso(as_of["recorded_at"], "bundle.answer.as_of.recorded_at")

    ledger = closed(
        answer["ledger"],
        "invalid_evidence_bundle",
        "bundle.answer.ledger",
        {"contradictions", "missing", "undecided"},
    )
    if not all(isinstance(ledger[k], list) for k in ("contradictions", "missing", "undecided")):
        raise ContractError("invalid_evidence_bundle", "bundle.answer.ledger: lists required")
    if not isinstance(answer["citations"], list):
        raise ContractError("invalid_evidence_bundle", "bundle.answer.citations: list required")

    if not isinstance(bundle["documents"], list):
        raise ContractError("invalid_evidence_bundle", "bundle.documents: list required")
    bodies: dict[str, str] = {}
    for idx, doc_entry in enumerate(bundle["documents"]):
        closed(doc_entry, "invalid_evidence_bundle", f"bundle.documents[{idx}]", {"doc_sha256", "text"})
        doc_sha = doc_entry["doc_sha256"]
        text = doc_entry["text"]
        if not is_sha256(doc_sha) or not isinstance(text, str):
            raise ContractError("invalid_evidence_bundle", f"bundle.documents[{idx}]: sha256 and text required")
        if not hmac.compare_digest(sha256_bytes(text.encode("utf-8")), doc_sha):
            raise ContractError("document_digest_mismatch", f"document {doc_sha} UTF-8 SHA-256 mismatch")
        bodies[doc_sha] = text

    pubs: dict[str, dict[str, Any]] = {}
    for group in ("publications", "lineage"):
        if not isinstance(bundle[group], list):
            raise ContractError("invalid_evidence_bundle", f"bundle.{group}: list required")
        for idx, pub in enumerate(bundle[group]):
            closed(pub, "invalid_evidence_bundle", f"bundle.{group}[{idx}]", _PUB_REQUIRED, _PUB_OPTIONAL)
            if not is_sha256(pub["doc_sha256"]) or not _is_int(pub["revision"]) or pub["revision"] < 1:
                raise ContractError("invalid_evidence_bundle", f"bundle.{group}[{idx}]: invalid digest/revision")
            if not isinstance(pub["withdrawn"], bool):
                raise ContractError("invalid_evidence_bundle", f"bundle.{group}[{idx}].withdrawn: boolean required")
            _parse_iso(pub["valid_at"], f"bundle.{group}[{idx}].valid_at")
            _parse_iso(pub["recorded_at"], f"bundle.{group}[{idx}].recorded_at")
            if group == "publications":
                pubs[str(pub["pub_id"])] = pub

    all_citations = [*answer["citations"], *ledger["undecided"]]
    for idx, cit in enumerate(all_citations):
        where = f"bundle.answer.citations[{idx}]"
        closed(cit, "invalid_evidence_bundle", where, _CITATION_REQUIRED, _CITATION_OPTIONAL)
        if not is_sha256(cit["doc_sha256"]) or not is_sha256(cit["quote_sha256"]):
            raise ContractError("invalid_evidence_bundle", f"{where}: valid doc_sha256 and quote_sha256 required")
        if cit["stance"] not in ("supports", "refutes", None):
            raise ContractError("invalid_evidence_bundle", f"{where}: invalid stance {cit['stance']!r}")
        pub = pubs.get(str(cit["pub_id"]))
        if pub is None:
            raise ContractError("citation_span_mismatch", f"{where}: unknown publication {cit['pub_id']!r}")
        if (
            pub["doc_sha256"] != cit["doc_sha256"]
            or pub["source_key"] != cit["source_key"]
            or pub["revision"] != cit["revision"]
            or pub["valid_at"] != cit["valid_at"]
            or pub["recorded_at"] != cit["recorded_at"]
        ):
            raise ContractError("citation_span_mismatch", f"{where}: citation metadata disagrees with publication")
        cit_valid = _parse_iso(cit["valid_at"], f"{where}.valid_at")
        cit_recorded = _parse_iso(cit["recorded_at"], f"{where}.recorded_at")
        if cit_valid > as_of_valid or cit_recorded > as_of_recorded:
            raise ContractError("citation_span_mismatch", f"{where}: citation postdates answer as_of")
        body = bodies.get(cit["doc_sha256"])
        if body is None:
            raise ContractError("citation_span_mismatch", f"{where}: document {cit['doc_sha256']} missing from bundle")
        start, end = cit["start_char"], cit["end_char"]
        if not _is_int(start) or not _is_int(end) or not (0 <= start < end <= len(body)):
            raise ContractError(
                "span_out_of_range",
                f"{where}: [{start}, {end}) out of range for document of {len(body)} characters",
            )
        actual = body[start:end]
        if actual != cit["quote"]:
            raise ContractError("citation_span_mismatch", f"{where}: quote does not match document span [{start}, {end})")
        if not hmac.compare_digest(sha256_bytes(actual.encode("utf-8")), cit["quote_sha256"]):
            raise ContractError("quote_digest_mismatch", f"{where}: UTF-8 SHA-256 of span does not match quote_sha256")

    table = answer["table"]
    if table is not None:
        _verify_table(table)
    elif answer["verdict"] == "SUPPORTED":
        if (
            answer["effective_origins"] < answer["min_independent_origins"]
            or not any(c["stance"] == "supports" for c in answer["citations"])
            or bool(ledger["contradictions"])
        ):
            raise ContractError("invalid_evidence_bundle", "SUPPORTED verdict lacks grounded supporting citations")
    elif answer["verdict"] == "REFUTED":
        if answer["effective_origins"] < answer["min_independent_origins"] or not any(
            c["stance"] == "refutes" for c in answer["citations"]
        ):
            raise ContractError("invalid_evidence_bundle", "REFUTED verdict lacks grounded refuting citations")

    return dict(bundle)


def verify_citation_span_response(
    response: Any,
    *,
    pub_id: str,
    start_char: int,
    end_char: int,
    quote_sha256: str,
    expected_doc_sha256: str | None = None,
    expected_quote: str | None = None,
) -> dict[str, Any]:
    """Fail-closed verification of a live Noesis ``get_citation_span`` response."""
    if not isinstance(response, dict):
        raise ContractError("citation_span_mismatch", "get_citation_span response must be a JSON object")
    if response.get("verified") is not True:
        raise ContractError("citation_span_mismatch", f"Noesis did not confirm span verification for {pub_id}")
    if (
        response.get("pub_id") != pub_id
        or response.get("start_char") != start_char
        or response.get("end_char") != end_char
        or response.get("quote_sha256") != quote_sha256
    ):
        raise ContractError("citation_span_mismatch", f"span coordinates or digest mismatch for {pub_id}")
    quote = response.get("quote")
    if not isinstance(quote, str) or not quote:
        raise ContractError("citation_span_mismatch", f"span response for {pub_id} missing quote text")
    if not hmac.compare_digest(sha256_bytes(quote.encode("utf-8")), quote_sha256):
        raise ContractError("citation_span_mismatch", f"live span UTF-8 SHA-256 mismatch for {pub_id}")
    if expected_doc_sha256 is not None and response.get("doc_sha256") != expected_doc_sha256:
        raise ContractError("citation_span_mismatch", f"live span doc_sha256 mismatch for {pub_id}")
    if expected_quote is not None and quote != expected_quote:
        raise ContractError("citation_span_mismatch", f"live span quote text mismatch for {pub_id}")
    return dict(response)


def normalize_noesis_bundle(bundle: dict[str, Any], *, claim_id: str) -> dict[str, Any]:
    """Convert a verified ``noesis.evidence-bundle-v1`` into deterministic ``noesis-evidence.v1``."""
    answer = bundle["answer"]
    ledger = answer["ledger"]
    withdrawn = any(bool(p.get("withdrawn")) for p in (*bundle["publications"], *bundle["lineage"]))
    verdict = answer["verdict"]
    if withdrawn:
        status = "retracted"
    elif verdict == "SUPPORTED":
        status = "supported"
    elif verdict == "REFUTED" or (verdict == "ABSTAIN" and ledger["contradictions"]):
        status = "contradicted"
    else:
        status = "unverifiable"

    citations = sorted(
        answer["citations"],
        key=lambda c: (str(c["pub_id"]), int(c["start_char"]), int(c["end_char"]), str(c["quote_sha256"])),
    )
    table = answer["table"]
    if citations:
        primary = next((c for c in citations if c["stance"] == "supports"), citations[0])
        unique_pubs = sorted({(str(c["pub_id"]), int(c["revision"]), str(c["doc_sha256"])) for c in citations})
        if len(unique_pubs) == 1:
            revision_id = f"{unique_pubs[0][0]}@r{unique_pubs[0][1]}"
        else:
            rev_digest = sha256_bytes(canonical(unique_pubs))[:12]
            revision_id = f"{primary['pub_id']}@r{primary['revision']}+{len(unique_pubs) - 1}#{rev_digest}"
        uri = str(primary.get("url") or f"noesis://{primary['source_key']}")
        as_of = max(str(c["recorded_at"]) for c in citations)
        locator: dict[str, Any] = {
            "v": 1,
            "kind": "noesis_span",
            "pub_id": primary["pub_id"],
            "source_key": primary["source_key"],
            "revision": int(primary["revision"]),
            "doc_sha256": primary["doc_sha256"],
            "start_char": int(primary["start_char"]),
            "end_char": int(primary["end_char"]),
            "quote_sha256": primary["quote_sha256"],
            "spans": [
                {
                    "pub_id": c["pub_id"],
                    "source_key": c["source_key"],
                    "revision": int(c["revision"]),
                    "doc_sha256": c["doc_sha256"],
                    "start_char": int(c["start_char"]),
                    "end_char": int(c["end_char"]),
                    "quote_sha256": c["quote_sha256"],
                    "stance": c["stance"],
                }
                for c in citations
            ],
        }
        excerpt = str(primary["quote"])
        watermark: Any = max(int(c["revision"]) for c in citations)
    elif table is not None:
        tcit = table["citation"]
        uri = f"noesis://{tcit['area']}/{tcit['dataset']}"
        revision_id = str(tcit["snapshot_id"])
        as_of = str(tcit["recorded_at"])
        locator = {
            "v": 1,
            "kind": "noesis_table",
            "area": tcit["area"],
            "dataset": tcit["dataset"],
            "asset": tcit["asset"],
            "snapshot_id": tcit["snapshot_id"],
            "file_sha256": tcit["file_sha256"],
            "where": table["where"],
        }
        excerpt = str(answer["reason"])
        watermark = str(tcit["snapshot_id"])
    else:
        uri = f"noesis://{answer.get('area') or 'warehouse'}/{claim_id}"
        revision_id = "none"
        as_of = str(answer["as_of"]["recorded_at"])
        locator = {"v": 1, "kind": "noesis_none", "area": answer.get("area")}
        excerpt = str(answer["reason"])
        watermark = 0

    return {
        "schema": BUNDLE,
        "claim_id": claim_id,
        "status": status,
        "source": {"uri": uri, "revision_id": revision_id, "as_of": as_of},
        "locator": locator,
        "excerpt": excerpt,
        "watermark": watermark,
    }


def _iter_exceptions(exc: BaseException) -> list[BaseException]:
    if isinstance(exc, BaseExceptionGroup):
        found: list[BaseException] = []
        for sub in exc.exceptions:
            found.extend(_iter_exceptions(sub))
        return found
    return [exc]


def _has_ssl_cause(exc: BaseException) -> bool:
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, ssl.SSLError):
            return True
        text = str(cur).lower()
        if any(marker in text for marker in ("ssl", "tls", "certificate", "handshake")):
            return True
        cur = cur.__cause__ or cur.__context__
    return False


def _translate_exception(exc: BaseException, url: str) -> ContractError:
    leaves = _iter_exceptions(exc)
    for leaf in leaves:
        if isinstance(leaf, ContractError):
            return leaf
    for leaf in leaves:
        if isinstance(leaf, httpx.HTTPStatusError):
            status = leaf.response.status_code
            if status in (401, 403):
                return ContractError("noesis_auth_failed", f"HTTP {status} from {url}")
            return ContractError("noesis_request_failed", f"HTTP {status} from {url}")
    for leaf in leaves:
        if _has_ssl_cause(leaf):
            detail = str(leaf) or type(leaf).__name__
            return ContractError("noesis_tls_error", f"TLS error connecting to {url}: {detail}")
    for leaf in leaves:
        if isinstance(leaf, McpError):
            msg = str(leaf)
            low = msg.lower()
            if any(k in low for k in ("missing_scope", "unauthorized", "forbidden", "401", "403")):
                return ContractError("noesis_auth_failed", msg)
            return ContractError("noesis_request_failed", msg)
    for leaf in leaves:
        if isinstance(leaf, (httpx.HTTPError, OSError, TimeoutError)):
            detail = str(leaf) or type(leaf).__name__
            return ContractError("noesis_unreachable", f"cannot reach {url}: {detail}")
    detail = str(leaves[0]) or type(leaves[0]).__name__
    return ContractError("noesis_request_failed", f"{url}: {detail}")


def _tool_error(name: str, message: str) -> Exception:
    low = message.lower()
    if any(k in low for k in ("missing_scope", "unauthorized", "forbidden", "invalid_token", "auth")):
        return ContractError("noesis_auth_failed", f"{name}: {message}")
    if any(k in low for k in ("claim_not_found", "unknown_claim")):
        return _ClaimNotFound(message)
    if any(
        k in low
        for k in (
            "quote_digest_mismatch",
            "document_digest_mismatch",
            "span_out_of_range",
            "citation_mismatch",
            "unknown_publication",
        )
    ):
        return ContractError("citation_span_mismatch", f"{name}: {message}")
    if any(k in low for k in ("bundle_digest_mismatch", "answer_mismatch", "artifact_damaged", "invalid_bundle")):
        return ContractError("invalid_evidence_bundle", f"{name}: {message}")
    return ContractError("noesis_tool_error", f"{name}: {message}")


def _decode_tool_payload(result: Any) -> Any:
    if result.structuredContent is not None:
        payload: Any = result.structuredContent
        if (
            isinstance(payload, dict)
            and set(payload) == {"result"}
            and isinstance(payload["result"], dict)
            and ("schema" in payload["result"] or "pub_id" in payload["result"])
        ):
            return payload["result"]
        return payload
    text = "".join(getattr(part, "text", "") for part in result.content)
    try:
        return json.loads(text)
    except ValueError:
        return text


class LiveNoesis:
    """Live Noesis v2.1 HTTP/MCP ``NoesisSource`` with Bearer auth, optional mTLS, and fail-closed verification."""

    def __init__(
        self,
        url: str,
        *,
        token: str | None = None,
        tls: NoesisTLSConfig | None = None,
        timeout: float = 30.0,
        verify_spans: bool = True,
    ) -> None:
        self.url = normalize_noesis_url(url)
        self.token = token
        self.tls = tls
        self.timeout = timeout
        self.verify_spans = verify_spans
        if self.tls is not None and self.tls.configured and not self.url.startswith("https://"):
            raise ContractError("invalid_tls_config", "TLS options require an https:// --noesis-url")

    def _http_client(self) -> httpx.AsyncClient:
        headers: dict[str, str] = {}
        if self.token is not None:
            headers["Authorization"] = f"Bearer {self.token}"
        verify: ssl.SSLContext | bool = self.tls.ssl_context() if (self.tls and self.tls.configured) else True
        return httpx.AsyncClient(
            headers=headers,
            verify=verify,
            timeout=httpx.Timeout(self.timeout, read=max(self.timeout, 60.0)),
        )

    async def _call_tool(self, session: ClientSession, name: str, arguments: dict[str, Any]) -> Any:
        result = await session.call_tool(name, arguments)
        payload = _decode_tool_payload(result)
        if result.isError:
            msg = payload if isinstance(payload, str) else json.dumps(payload, sort_keys=True)
            raise _tool_error(name, msg)
        if isinstance(payload, dict) and payload.get("schema") == NOESIS_ARTIFACT_SCHEMA:
            return await self._unspill_artifact(session, payload)
        return payload

    async def _unspill_artifact(self, session: ClientSession, handle: dict[str, Any]) -> Any:
        uri = handle.get("uri")
        digest = handle.get("sha256")
        if not isinstance(uri, str) or not isinstance(digest, str) or not is_sha256(digest) or uri != f"artifact://{digest}":
            raise ContractError("invalid_evidence_bundle", f"invalid Noesis artifact handle: {uri!r}")
        read = await session.read_resource(AnyUrl(uri))
        parts: list[str] = []
        for item in read.contents:
            text = getattr(item, "text", None)
            if not isinstance(text, str):
                raise ContractError("invalid_evidence_bundle", f"artifact {uri} returned non-text content")
            parts.append(text)
        raw_text = "".join(parts)
        if not hmac.compare_digest(sha256_bytes(raw_text.encode("utf-8")), digest):
            raise ContractError("artifact_digest_mismatch", f"spilled artifact {uri} SHA-256 mismatch")
        try:
            return json.loads(raw_text)
        except ValueError as exc:
            raise ContractError("invalid_evidence_bundle", f"spilled artifact {uri} is not valid JSON: {exc}") from None

    async def call(self, name: str, arguments: dict[str, Any]) -> Any:
        """One tool, once. A large answer comes back whole and checked against its digest."""
        try:
            async with self._http_client() as http_client:
                async with streamable_http_client(self.url, http_client=http_client) as (read, write, _):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        return await self._call_tool(session, name, arguments)
        except Exception as exc:
            raise _translate_exception(exc, self.url) from None

    async def _resolve_async(self, claim_id: str) -> bytes | None:
        async with self._http_client() as http_client:
            async with streamable_http_client(self.url, http_client=http_client) as (read, write, _):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    try:
                        payload = await self._call_tool(session, "export_evidence_bundle", {"claim": claim_id})
                    except _ClaimNotFound:
                        return None
                    if not isinstance(payload, dict):
                        raise ContractError("invalid_evidence_bundle", "Noesis response must be a JSON object")
                    schema = payload.get("schema")
                    if schema == NOESIS_BUNDLE_SCHEMA:
                        verified = verify_noesis_bundle(payload, expected_claim=claim_id)
                        if self.verify_spans:
                            for cit in verified["answer"]["citations"]:
                                span = await self._call_tool(
                                    session,
                                    "get_citation_span",
                                    {
                                        "pub_id": cit["pub_id"],
                                        "start_char": cit["start_char"],
                                        "end_char": cit["end_char"],
                                        "quote_sha256": cit["quote_sha256"],
                                        "context": 0,
                                    },
                                )
                                verify_citation_span_response(
                                    span,
                                    pub_id=cit["pub_id"],
                                    start_char=cit["start_char"],
                                    end_char=cit["end_char"],
                                    quote_sha256=cit["quote_sha256"],
                                    expected_doc_sha256=cit["doc_sha256"],
                                    expected_quote=cit["quote"],
                                )
                        return pretty(normalize_noesis_bundle(verified, claim_id=claim_id))
                    if schema == BUNDLE:
                        raw = pretty(payload)
                        parsed = parse_bundle(raw)
                        if parsed["claim_id"] != claim_id:
                            raise ContractError(
                                "claim_mismatch",
                                f"Noesis returned bundle for {parsed['claim_id']!r}, expected {claim_id!r}",
                            )
                        if self.verify_spans and parsed["locator"].get("kind") == "noesis_span":
                            spans = parsed["locator"].get("spans") or [parsed["locator"]]
                            for sp in spans:
                                span = await self._call_tool(
                                    session,
                                    "get_citation_span",
                                    {
                                        "pub_id": sp["pub_id"],
                                        "start_char": sp["start_char"],
                                        "end_char": sp["end_char"],
                                        "quote_sha256": sp["quote_sha256"],
                                        "context": 0,
                                    },
                                )
                                verify_citation_span_response(
                                    span,
                                    pub_id=sp["pub_id"],
                                    start_char=sp["start_char"],
                                    end_char=sp["end_char"],
                                    quote_sha256=sp["quote_sha256"],
                                    expected_doc_sha256=sp.get("doc_sha256"),
                                )
                        return raw
                    raise ContractError("invalid_evidence_bundle", f"unsupported Noesis bundle schema: {schema!r}")

    async def _verify_span_async(
        self,
        pub_id: str,
        start_char: int,
        end_char: int,
        quote_sha256: str,
        *,
        expected_doc_sha256: str | None = None,
        expected_quote: str | None = None,
    ) -> dict[str, Any]:
        async with self._http_client() as http_client:
            async with streamable_http_client(self.url, http_client=http_client) as (read, write, _):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    span = await self._call_tool(
                        session,
                        "get_citation_span",
                        {
                            "pub_id": pub_id,
                            "start_char": start_char,
                            "end_char": end_char,
                            "quote_sha256": quote_sha256,
                            "context": 0,
                        },
                    )
                    return verify_citation_span_response(
                        span,
                        pub_id=pub_id,
                        start_char=start_char,
                        end_char=end_char,
                        quote_sha256=quote_sha256,
                        expected_doc_sha256=expected_doc_sha256,
                        expected_quote=expected_quote,
                    )

    def resolve(self, claim_id: str) -> bytes | None:
        try:
            return _run_async(self._resolve_async(claim_id))
        except BaseException as exc:
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            raise _translate_exception(exc, self.url) from None

    def verify_span(
        self,
        pub_id: str,
        start_char: int,
        end_char: int,
        quote_sha256: str,
        *,
        expected_doc_sha256: str | None = None,
        expected_quote: str | None = None,
    ) -> dict[str, Any]:
        try:
            return _run_async(
                self._verify_span_async(
                    pub_id,
                    start_char,
                    end_char,
                    quote_sha256,
                    expected_doc_sha256=expected_doc_sha256,
                    expected_quote=expected_quote,
                )
            )
        except BaseException as exc:
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            raise _translate_exception(exc, self.url) from None
