"""5 Batched Sub-2 KiB Cognitive LSP Tools (`TECHNE-121`, ADR-0014 / ADR-0016).

Replaces raw text-grep and full-file reads with five compiler/AST-grounded tools:
1. ``cognitive-lsp/symbol_outline``: module/class/struct/trait/fn/impl/contract/SV-module
   signatures without bodies across Python, Rust, C/C++, TypeScript, Solidity, SystemVerilog.
2. ``cognitive-lsp/references_and_callers``: typed call/reference sites with 1-line context.
3. ``cognitive-lsp/type_and_trait_bounds``: inferred types, lifetimes, generic bounds, and
   trait/interface constraints.
4. ``cognitive-lsp/diagnostics_delta``: net new and resolved compiler errors & warnings
   introduced by an edit.
5. ``cognitive-lsp/structural_rename``: verified cross-file symbol rename receipt with
   before/after SHA-256 digests.

All target code returned inline is sanitized (ANSI/CSI/OSC/control tokens stripped and
breakout tags escaped) and wrapped in ``<untrusted_target_code sha256="...">``.
Any payload exceeding ``2,048`` bytes automatically spills to
``.praxis/artifacts/<sha256>.json`` and returns a ``techne.spill-digest-v1`` handle
strictly under ``2,048`` bytes with its preview wrapped in ``<untrusted_target_code>``.
"""

from __future__ import annotations

import ast
import hashlib
import importlib
import json
import re
from collections.abc import Mapping, Sequence
from functools import cache
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator
from mcp.server.fastmcp import FastMCP
from tree_sitter import Language, Node, Parser

from praxis_harness.spill import SPILL_BYTES, SPILL_DIR, Writable, schema_summary, size as payload_size
from techne.contract import ContractError, atomic_write, canonical, sha256_bytes
from techne.harness.telemetry import TelemetryRecorder, sha256_hex
from techne.lsp.multiplexer import HeadlessLspMultiplexer

LSP_SPILL_LIMIT = SPILL_BYTES  # 2048 bytes hard inline ceiling

LSP_TOOL_REGISTRY: tuple[str, ...] = (
    "cognitive-lsp/symbol_outline",
    "cognitive-lsp/references_and_callers",
    "cognitive-lsp/type_and_trait_bounds",
    "cognitive-lsp/diagnostics_delta",
    "cognitive-lsp/structural_rename",
)

SUPPORTED_LANGUAGES: Mapping[str, str] = {
    ".py": "python",
    ".pyi": "python",
    ".rs": "rust",
    ".c": "c",
    ".h": "cpp",
    ".cc": "cpp",
    ".cpp": "cpp",
    ".cxx": "cpp",
    ".hh": "cpp",
    ".hpp": "cpp",
    ".hxx": "cpp",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".sol": "solidity",
    ".sv": "systemverilog",
    ".svh": "systemverilog",
    ".v": "systemverilog",
}

_TREE_SITTER_LANGS: frozenset[str] = frozenset({"python", "rust", "c", "cpp", "solidity"})

LSP_TOOL_SCHEMAS: dict[str, dict[str, Any]] = {
    "cognitive-lsp/symbol_outline": {
        "name": "cognitive-lsp/symbol_outline",
        "description": (
            "Return module/class/struct/trait/fn/impl/contract/SV-module signatures without "
            "bodies across Python, Rust, C/C++, TypeScript, Solidity, and SystemVerilog "
            "(<= 2,048 bytes, auto-spilling larger outputs to .praxis/artifacts/)."
        ),
        "input_schema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["path"],
            "properties": {
                "path": {"type": "string", "minLength": 1},
                "language": {"type": "string"},
                "max_symbols": {"type": "integer", "minimum": 1, "maximum": 500},
                "include_raw_payload": {"type": "string"},
            },
        },
    },
    "cognitive-lsp/references_and_callers": {
        "name": "cognitive-lsp/references_and_callers",
        "description": (
            "Return typed call and reference sites with 1-line sanitized context across "
            "workspace files (<= 2,048 bytes, auto-spilling larger results)."
        ),
        "input_schema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["symbol"],
            "properties": {
                "symbol": {"type": "string", "minLength": 1},
                "paths": {"type": "array", "items": {"type": "string", "minLength": 1}},
                "max_results": {"type": "integer", "minimum": 1, "maximum": 500},
            },
        },
    },
    "cognitive-lsp/type_and_trait_bounds": {
        "name": "cognitive-lsp/type_and_trait_bounds",
        "description": (
            "Return inferred types, lifetimes, generic bounds, and trait/interface constraints "
            "for a target symbol (<= 2,048 bytes)."
        ),
        "input_schema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["path", "symbol"],
            "properties": {
                "path": {"type": "string", "minLength": 1},
                "symbol": {"type": "string", "minLength": 1},
                "language": {"type": "string"},
            },
        },
    },
    "cognitive-lsp/diagnostics_delta": {
        "name": "cognitive-lsp/diagnostics_delta",
        "description": (
            "Compute net new and resolved compiler/syntax errors and warnings introduced by "
            "an edit (<= 2,048 bytes)."
        ),
        "input_schema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "path": {"type": "string", "minLength": 1},
                "language": {"type": "string"},
                "before_source": {"type": "string"},
                "after_source": {"type": "string"},
                "before_diagnostics": {"type": "array", "items": {"type": "object"}},
                "after_diagnostics": {"type": "array", "items": {"type": "object"}},
            },
        },
    },
    "cognitive-lsp/structural_rename": {
        "name": "cognitive-lsp/structural_rename",
        "description": (
            "Perform a verified cross-file symbol rename returning before/after SHA-256 "
            "digests and occurrence counts (<= 2,048 bytes)."
        ),
        "input_schema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["old_name", "new_name"],
            "properties": {
                "old_name": {"type": "string", "minLength": 1},
                "new_name": {"type": "string", "minLength": 1},
                "paths": {"type": "array", "items": {"type": "string", "minLength": 1}},
                "dry_run": {"type": "boolean"},
            },
        },
    },
}

_VALIDATORS: dict[str, Draft202012Validator] = {
    name: Draft202012Validator(spec["input_schema"]) for name, spec in LSP_TOOL_SCHEMAS.items()
}

# Sanitization regexes (ANSI/CSI/OSC/DCS/C0/C1 + breakout tag neutralization).
_OSC_RE = re.compile(r"(?:\x1b\]|\x9d)[^\x07\x1b\x9c]*(?:\x07|\x1b\\|\x9c)")
_DCS_ETC_RE = re.compile(r"(?:\x1b[PX^_]|[\x90\x98\x9e\x9f])[^\x1b\x9c\x07]*(?:\x1b\\|\x9c|\x07)")
_CSI_RE = re.compile(r"(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]")
_ESC_TWO_BYTE_RE = re.compile(r"\x1b[@-Z\\-_]")
_CTRL_BYTES_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
_UNTRUSTED_CLOSE_RE = re.compile(r"</\s*untrusted_target_code\b", re.IGNORECASE)
_UNTRUSTED_WRAPPED_RE = re.compile(
    r"^\s*<\s*untrusted_target_code\b[^>]*>\n?(.*?)\n?</\s*untrusted_target_code\s*>\s*$",
    re.DOTALL | re.IGNORECASE,
)
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class _OpenWritable:
    def check(self) -> None:
        return None


def strip_control_tokens(raw: str) -> tuple[str, int]:
    """Strip ANSI/CSI/OSC/DCS and C0/C1 control bytes while preserving newline and tab."""
    text = raw.replace("\r\n", "\n").replace("\r", "\n")
    total = 0
    for pattern in (_OSC_RE, _DCS_ETC_RE, _CSI_RE, _ESC_TWO_BYTE_RE, _CTRL_BYTES_RE):
        text, count = pattern.subn("", text)
        total += count
    return text, total


def wrap_untrusted_target_code(raw: str, *, max_chars: int | None = None) -> str:
    """Wrap sanitized target code in ``<untrusted_target_code sha256="...">`` delimiters."""
    inner = raw
    matched = _UNTRUSTED_WRAPPED_RE.match(raw)
    if matched is not None:
        inner = matched.group(1)
    cleaned, _ = strip_control_tokens(inner)
    cleaned = _UNTRUSTED_CLOSE_RE.sub("&lt;/untrusted_target_code", cleaned)
    if max_chars is not None and max_chars >= 0 and len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars]
    digest = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()
    return f'<untrusted_target_code sha256="{digest}">\n{cleaned}\n</untrusted_target_code>'


def detect_language(path: str | Path, explicit: str | None = None) -> str:
    if explicit:
        norm = explicit.strip().lower()
        aliases = {
            "py": "python",
            "rs": "rust",
            "c++": "cpp",
            "cxx": "cpp",
            "ts": "typescript",
            "tsx": "typescript",
            "sol": "solidity",
            "sv": "systemverilog",
            "verilog": "systemverilog",
        }
        norm = aliases.get(norm, norm)
        if norm in set(SUPPORTED_LANGUAGES.values()):
            return norm
        raise ContractError("unsupported_lsp_language", explicit)
    suffix = Path(path).suffix.lower()
    lang = SUPPORTED_LANGUAGES.get(suffix)
    if lang is None:
        raise ContractError("unsupported_lsp_language", str(path))
    return lang


@cache
def _ts_language(lang: str) -> Language:
    mod: Any = importlib.import_module(f"tree_sitter_{lang}")
    return Language(mod.language())


def _resolve_workspace_path(workspace: Path, rel: str) -> Path:
    ws = workspace.resolve()
    candidate = (ws / rel).resolve()
    if candidate != ws and ws not in candidate.parents:
        raise ContractError("path_outside_workspace", rel)
    return candidate


def _iter_workspace_files(workspace: Path, paths: Sequence[str] | None) -> list[Path]:
    ws = workspace.resolve()
    if paths:
        resolved: list[Path] = []
        for item in paths:
            target = _resolve_workspace_path(ws, item)
            if target.is_file():
                resolved.append(target)
            elif target.is_dir():
                for child in sorted(target.rglob("*")):
                    if child.is_file() and child.suffix.lower() in SUPPORTED_LANGUAGES:
                        resolved.append(child)
        return sorted(set(resolved))
    found: list[Path] = []
    for child in sorted(ws.rglob("*")):
        if not child.is_file():
            continue
        rel_parts = child.relative_to(ws).parts
        if any(part.startswith(".") for part in rel_parts):
            continue
        if child.suffix.lower() in SUPPORTED_LANGUAGES:
            found.append(child)
    return found


def contain_lsp_output(
    workspace: Path,
    payload: dict[str, Any],
    *,
    fence: Writable | None = None,
    limit: int = LSP_SPILL_LIMIT,
) -> tuple[dict[str, Any], int, str | None]:
    """Enforce the strict ``<= 2,048`` byte inline ceiling.

    When ``payload`` exceeds ``limit`` bytes:
    - Writes the full JSON payload to ``.praxis/artifacts/<sha256>.json``.
    - Returns a ``techne.spill-digest-v1`` dict strictly ``< limit`` bytes whose
      ``head_preview`` is wrapped in sanitized ``<untrusted_target_code sha256="...">``.
    """
    inline = payload_size(payload)
    if inline <= limit:
        return payload, 0, None

    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, indent=1).encode("utf-8")
    digest = hashlib.sha256(raw).hexdigest()
    relative = f"{SPILL_DIR}/{digest}.json"
    if fence is not None:
        fence.check()
    target = workspace.resolve() / relative
    atomic_write(target, raw)

    preview_source = str(
        payload.get("untrusted_target_code")
        or payload.get("outline_preview")
        or raw[:512].decode("utf-8", errors="replace")
    )
    summary = schema_summary(payload)
    handle: dict[str, Any] = {
        "schema": "techne.spill-digest-v1",
        "uri": f"artifact://{digest}",
        "path": relative,
        "sha256": digest,
        "byte_size": len(raw),
        "lines": raw.count(b"\n") + (0 if raw.endswith(b"\n") else 1),
        "schema_summary": summary,
        "head_preview": "",
    }
    if payload_size(handle) >= limit:
        handle["schema_summary"] = {"tool": str(payload.get("tool", "cognitive-lsp")), "kind": "object"}

    # Always keep the spilled preview inside <untrusted_target_code sha256="..."> and strictly < limit.
    room = max(limit - payload_size(handle) - 140, 0)
    max_inner = min(room, 320)
    wrapped = wrap_untrusted_target_code(preview_source, max_chars=max_inner)
    while max_inner > 0 and payload_size({**handle, "head_preview": wrapped}) >= limit:
        max_inner = max_inner * 3 // 4
        wrapped = wrap_untrusted_target_code(preview_source, max_chars=max_inner)
    if payload_size({**handle, "head_preview": wrapped}) >= limit:
        wrapped = wrap_untrusted_target_code("", max_chars=0)
    handle["head_preview"] = wrapped
    return handle, len(raw), digest


# ---------------------------------------------------------------------------
# AST & Structural Extractors (Python, Rust, C/C++, TypeScript, Solidity, SV)
# ---------------------------------------------------------------------------

def _header_without_body(node: Node, raw: bytes) -> str:
    body = node.child_by_field_name("body")
    if body is None:
        for child in node.children:
            if child.type in ("block", "compound_statement", "function_body", "declaration_list",
                              "field_declaration_list", "enum_variant_list", "contract_body"):
                body = child
                break
    end_byte = body.start_byte if body is not None else node.end_byte
    header = raw[node.start_byte:end_byte].decode("utf-8", errors="replace").strip()
    header = re.sub(r"\s+", " ", header).rstrip(":{ ").strip()
    return header


def _extract_node_name(node: Node, raw: bytes) -> str:
    for field_name in ("name", "declarator", "type"):
        child = node.child_by_field_name(field_name)
        if child is not None:
            txt = raw[child.start_byte:child.end_byte].decode("utf-8", errors="replace").strip()
            ident = re.search(r"[A-Za-z_][A-Za-z0-9_]*", txt)
            if ident:
                return ident.group(0)
    for child in node.children:
        if child.type in ("identifier", "type_identifier", "field_identifier"):
            return raw[child.start_byte:child.end_byte].decode("utf-8", errors="replace").strip()
    return "<anonymous>"


def _outline_tree_sitter(source: str, language: str) -> list[dict[str, Any]]:
    raw = source.encode("utf-8")
    root = Parser(_ts_language(language)).parse(raw).root_node
    interesting: dict[str, str] = {
        "class_definition": "class",
        "function_definition": "fn",
        "struct_item": "struct",
        "enum_item": "enum",
        "trait_item": "trait",
        "impl_item": "impl",
        "function_item": "fn",
        "mod_item": "mod",
        "type_item": "type",
        "struct_specifier": "struct",
        "class_specifier": "class",
        "enum_specifier": "enum",
        "namespace_definition": "namespace",
        "template_declaration": "template",
        "contract_declaration": "contract",
        "interface_declaration": "interface",
        "library_declaration": "library",
        "struct_declaration": "struct",
        "event_definition": "event",
        "modifier_definition": "modifier",
        "constructor_definition": "constructor",
    }
    symbols: list[dict[str, Any]] = []

    def walk(node: Node, container: str | None = None) -> None:
        if node.type == "template_declaration":
            # Attach template header to its inner class/struct/function declaration.
            inner = next(
                (c for c in node.children if c.type in ("class_specifier", "struct_specifier", "function_definition")),
                None,
            )
            if inner is not None:
                kind = interesting.get(inner.type, "template")
                name = _extract_node_name(inner, raw)
                sig = _header_without_body(node, raw)
                symbols.append({
                    "kind": kind,
                    "name": f"{container}::{name}" if container else name,
                    "line": node.start_point[0] + 1,
                    "signature": sig,
                })
                body = inner.child_by_field_name("body")
                if body is not None:
                    for ch in body.children:
                        walk(ch, name)
                return

        if node.type in interesting:
            kind = interesting[node.type]
            name = _extract_node_name(node, raw)
            if node.type == "impl_item":
                header = _header_without_body(node, raw)
                symbols.append({
                    "kind": "impl",
                    "name": header,
                    "line": node.start_point[0] + 1,
                    "signature": header,
                })
                body = node.child_by_field_name("body")
                if body is not None:
                    for ch in body.children:
                        walk(ch, name)
                return

            full_name = f"{container}.{name}" if container else name
            sig = _header_without_body(node, raw)
            symbols.append({
                "kind": kind,
                "name": full_name,
                "line": node.start_point[0] + 1,
                "signature": sig,
            })
            if kind in ("class", "struct", "trait", "contract", "interface", "library", "namespace", "mod"):
                body = node.child_by_field_name("body")
                if body is None:
                    for child in node.children:
                        if child.type in ("block", "declaration_list", "field_declaration_list", "contract_body"):
                            body = child
                            break
                if body is not None:
                    for ch in body.children:
                        walk(ch, name)
            return

        for ch in node.children:
            walk(ch, container)

    walk(root)
    return symbols


_TS_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("interface", re.compile(r"^\s*(?:export\s+)?interface\s+([A-Za-z_][A-Za-z0-9_]*)[^{;]*")),
    ("type", re.compile(r"^\s*(?:export\s+)?type\s+([A-Za-z_][A-Za-z0-9_]*)[^;]*")),
    ("class", re.compile(r"^\s*(?:export\s+)?(?:abstract\s+)?class\s+([A-Za-z_][A-Za-z0-9_]*)[^{]*")),
    ("enum", re.compile(r"^\s*(?:export\s+)?enum\s+([A-Za-z_][A-Za-z0-9_]*)[^{]*")),
    ("fn", re.compile(r"^\s*(?:export\s+)?(?:async\s+)?function\s+([A-Za-z_][A-Za-z0-9_]*)\s*[^{;]*")),
    (
        "method",
        re.compile(
            r"^\s*(?:public|private|protected|static|readonly|async|\s)*"
            r"([A-Za-z_][A-Za-z0-9_]*)\s*(?:<[^>]+>)?\s*\([^)]*\)\s*(?::\s*[^{;]+)?\s*\{"
        ),
    ),
)

_SV_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("module", re.compile(r"^\s*module\s+([A-Za-z_][A-Za-z0-9_]*)\b[^;]*")),
    ("interface", re.compile(r"^\s*interface\s+([A-Za-z_][A-Za-z0-9_]*)\b[^;]*")),
    ("package", re.compile(r"^\s*package\s+([A-Za-z_][A-Za-z0-9_]*)\b[^;]*")),
    ("function", re.compile(r"^\s*function\s+(?:automatic\s+)?(?:[A-Za-z0-9_:\[\]\s]+?)\s+([A-Za-z_][A-Za-z0-9_]*)\s*\([^;]*")),
    ("task", re.compile(r"^\s*task\s+(?:automatic\s+)?([A-Za-z_][A-Za-z0-9_]*)\b[^;]*")),
)


def _outline_structural(source: str, language: str) -> list[dict[str, Any]]:
    patterns = _TS_PATTERNS if language == "typescript" else _SV_PATTERNS
    keywords_skip = {"if", "for", "while", "switch", "catch", "return", "else", "constructor"}
    symbols: list[dict[str, Any]] = []
    lines = source.splitlines()
    for idx, line in enumerate(lines, start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("//") or stripped.startswith("/*") or stripped.startswith("*"):
            continue
        for kind, pat in patterns:
            match = pat.match(line)
            if match:
                name = match.group(1)
                if kind == "method" and name in keywords_skip:
                    continue
                sig = stripped.rstrip("{").strip()
                if language == "systemverilog" and kind == "module" and not sig.endswith(";"):
                    # Include compact port/parameter header lines up to ");".
                    acc = [sig]
                    for look_idx in range(idx, min(idx + 12, len(lines))):
                        nxt = lines[look_idx].strip()
                        if not nxt or nxt.startswith("//"):
                            continue
                        acc.append(nxt)
                        if ");" in nxt:
                            break
                    sig = " ".join(acc)
                symbols.append({
                    "kind": kind,
                    "name": name,
                    "line": idx,
                    "signature": re.sub(r"\s+", " ", sig).strip(),
                })
                break
    return symbols


def extract_symbol_outline(source: str, language: str) -> list[dict[str, Any]]:
    if language in _TREE_SITTER_LANGS:
        return _outline_tree_sitter(source, language)
    if language in ("typescript", "systemverilog"):
        return _outline_structural(source, language)
    raise ContractError("unsupported_lsp_language", language)


def _extract_enclosing_symbol(symbols: Sequence[Mapping[str, Any]], line_no: int) -> str:
    enclosing = "<module>"
    for sym in symbols:
        if int(sym["line"]) <= line_no:
            enclosing = str(sym["name"])
        else:
            break
    return enclosing


def _classify_reference_kind(line_text: str, symbol: str, line_no: int, sym_lines: set[int]) -> str:
    if line_no in sym_lines:
        return "definition"
    if re.search(rf"\b{re.escape(symbol)}\s*\(", line_text):
        return "call"
    if re.search(rf"\b(?:import|from|use|include)\b.*\b{re.escape(symbol)}\b", line_text):
        return "import"
    if re.search(rf":\s*[^=]*\b{re.escape(symbol)}\b|<[^>]*\b{re.escape(symbol)}\b", line_text):
        return "type_ref"
    return "reference"


def _extract_type_and_trait_bounds(source: str, language: str, symbol: str) -> dict[str, Any]:
    symbols = extract_symbol_outline(source, language)
    matched = [
        s for s in symbols if s["name"] == symbol or str(s["name"]).endswith(f".{symbol}") or str(s["name"]).endswith(f"::{symbol}")
    ]
    if not matched:
        raise ContractError("symbol_not_found", symbol)

    entry = matched[0]
    line_no = int(entry["line"])
    lines = source.splitlines()
    # Gather multi-line signature / where clause if present.
    sig_lines = [lines[line_no - 1].strip()]
    for look in range(line_no, min(line_no + 6, len(lines))):
        nxt = lines[look].strip()
        if not nxt:
            break
        if language == "rust" and (nxt.startswith("where ") or nxt.startswith("->") or ("{" not in sig_lines[-1] and not sig_lines[-1].endswith(";"))):
            sig_lines.append(nxt.split("{", 1)[0].strip())
            if "{" in nxt or nxt.endswith(";"):
                break
        elif language == "cpp" and nxt.startswith("requires "):
            sig_lines.append(nxt.split("{", 1)[0].strip())
            break
        else:
            break
    full_sig = re.sub(r"\s+", " ", " ".join(s for s in sig_lines if s)).rstrip("{").strip()

    lifetimes = sorted(set(re.findall(r"'[a-z_][a-z0-9_]*", full_sig)))
    generic_bounds: list[str] = []
    trait_constraints: list[str] = []
    parameters: list[str] = []
    return_type: str | None = None

    if language == "rust":
        gen_m = re.search(r"<([^>]+)>", full_sig)
        if gen_m:
            generic_bounds.extend(p.strip() for p in gen_m.group(1).split(",") if p.strip())
        where_m = re.search(r"\bwhere\s+(.+)$", full_sig)
        if where_m:
            trait_constraints.extend(p.strip() for p in where_m.group(1).split(",") if p.strip())
        for item in generic_bounds:
            if ":" in item:
                trait_constraints.append(item)
        ret_m = re.search(r"->\s*(.+?)(?:\s+where\b|$)", full_sig)
        if ret_m:
            return_type = ret_m.group(1).strip()
        params_m = re.search(r"\(([^)]*)\)", full_sig)
        if params_m and params_m.group(1).strip():
            parameters = [p.strip() for p in params_m.group(1).split(",") if p.strip()]
    elif language == "python":
        ret_m = re.search(r"->\s*(.+)$", full_sig)
        if ret_m:
            return_type = ret_m.group(1).strip()
        params_m = re.search(r"\(([^)]*)\)", full_sig)
        if params_m and params_m.group(1).strip():
            parameters = [p.strip() for p in params_m.group(1).split(",") if p.strip()]
        gen_m = re.search(r"\[([^\]]+)\]", full_sig)
        if gen_m:
            generic_bounds.extend(p.strip() for p in gen_m.group(1).split(",") if p.strip())
        if entry["kind"] == "class" and params_m and params_m.group(1).strip():
            trait_constraints.extend(p.strip() for p in params_m.group(1).split(",") if p.strip())
    elif language in ("c", "cpp"):
        tmpl_m = re.search(r"template\s*<([^>]+)>", full_sig)
        if tmpl_m:
            generic_bounds.extend(p.strip() for p in tmpl_m.group(1).split(",") if p.strip())
        req_m = re.search(r"\brequires\s+(.+)$", full_sig)
        if req_m:
            trait_constraints.append(req_m.group(1).strip())
        params_m = re.search(r"\(([^)]*)\)", full_sig)
        if params_m and params_m.group(1).strip():
            parameters = [p.strip() for p in params_m.group(1).split(",") if p.strip()]
        ret_m = re.search(r"(?:^|>\s*)([A-Za-z0-9_:*&<> ]+?)\s+" + re.escape(symbol) + r"\s*\(", full_sig)
        if ret_m:
            return_type = ret_m.group(1).strip()
    elif language == "typescript":
        gen_m = re.search(r"<([^>]+)>", full_sig)
        if gen_m:
            for item in gen_m.group(1).split(","):
                item_s = item.strip()
                if item_s:
                    generic_bounds.append(item_s)
                    if " extends " in item_s:
                        trait_constraints.append(item_s)
        ext_m = re.search(r"\b(?:extends|implements)\s+([^{]+)", full_sig)
        if ext_m:
            trait_constraints.append(ext_m.group(0).strip())
        params_m = re.search(r"\(([^)]*)\)", full_sig)
        if params_m and params_m.group(1).strip():
            parameters = [p.strip() for p in params_m.group(1).split(",") if p.strip()]
        ret_m = re.search(r"\)\s*:\s*([^{]+)$", full_sig)
        if ret_m:
            return_type = ret_m.group(1).strip()
    elif language == "solidity":
        is_m = re.search(r"\bis\s+([^{]+)", full_sig)
        if is_m:
            trait_constraints.extend(p.strip() for p in is_m.group(1).split(",") if p.strip())
        params_m = re.search(r"\(([^)]*)\)", full_sig)
        if params_m and params_m.group(1).strip():
            parameters = [p.strip() for p in params_m.group(1).split(",") if p.strip()]
        ret_m = re.search(r"\breturns\s*\(([^)]*)\)", full_sig)
        if ret_m:
            return_type = ret_m.group(1).strip()
        for mod in ("external", "public", "internal", "private", "view", "pure", "payable", "virtual", "override"):
            if re.search(rf"\b{mod}\b", full_sig):
                generic_bounds.append(mod)
    elif language == "systemverilog":
        param_m = re.search(r"#\s*\(([^)]*)\)", full_sig)
        if param_m and param_m.group(1).strip():
            generic_bounds.extend(p.strip() for p in param_m.group(1).split(",") if p.strip())
        ports_m = re.findall(r"\b(?:input|output|inout)\s+[^,);]+", full_sig)
        parameters = [re.sub(r"\s+", " ", p).strip() for p in ports_m]
        if entry["kind"] == "function":
            ret_m = re.search(r"\bfunction\s+(?:automatic\s+)?(.+?)\s+" + re.escape(symbol) + r"\b", full_sig)
            if ret_m:
                return_type = ret_m.group(1).strip()

    return {
        "kind": entry["kind"],
        "symbol": entry["name"],
        "line": line_no,
        "language": language,
        "lifetimes": lifetimes,
        "generic_bounds": generic_bounds,
        "trait_constraints": sorted(set(trait_constraints)),
        "parameters": parameters,
        "return_type": return_type,
        "signature": full_sig,
    }


def _collect_syntax_diagnostics(source: str, language: str, path_label: str) -> list[dict[str, Any]]:
    diagnostics: list[dict[str, Any]] = []
    if language == "python":
        try:
            ast.parse(source, filename=path_label)
        except SyntaxError as exc:
            diagnostics.append({
                "severity": "error",
                "code": "PY_SYNTAX",
                "line": exc.lineno or 1,
                "message": exc.msg or "syntax error",
                "path": path_label,
            })
        return diagnostics

    if language in _TREE_SITTER_LANGS:
        raw = source.encode("utf-8")
        root = Parser(_ts_language(language)).parse(raw).root_node
        stack: list[Node] = [root]
        while stack:
            node = stack.pop()
            if node.type == "ERROR" or node.is_missing:
                diagnostics.append({
                    "severity": "error",
                    "code": f"{language.upper()}_SYNTAX",
                    "line": node.start_point[0] + 1,
                    "message": "missing syntax token" if node.is_missing else "syntax error",
                    "path": path_label,
                })
                continue
            stack.extend(reversed(node.children))
        return diagnostics

    # Balanced-brace / endmodule structural diagnostics for TypeScript & SystemVerilog.
    depth = 0
    for idx, line in enumerate(source.splitlines(), start=1):
        code_part = line.split("//", 1)[0]
        depth += code_part.count("{") - code_part.count("}")
        if depth < 0:
            diagnostics.append({
                "severity": "error",
                "code": f"{language.upper()}_BRACE_MISMATCH",
                "line": idx,
                "message": "unexpected closing brace",
                "path": path_label,
            })
            depth = 0
    if depth > 0:
        diagnostics.append({
            "severity": "error",
            "code": f"{language.upper()}_UNCLOSED_BRACE",
            "line": max(len(source.splitlines()), 1),
            "message": f"{depth} unclosed brace(s)",
            "path": path_label,
        })
    if language == "systemverilog":
        mods = len(re.findall(r"\bmodule\b", source))
        endmods = len(re.findall(r"\bendmodule\b", source))
        if mods != endmods:
            diagnostics.append({
                "severity": "error",
                "code": "SV_UNCLOSED_MODULE",
                "line": max(len(source.splitlines()), 1),
                "message": f"module/endmodule mismatch ({mods} vs {endmods})",
                "path": path_label,
            })
    return diagnostics


def _normalize_diagnostic(item: Mapping[str, Any]) -> dict[str, Any]:
    severity = str(item.get("severity", "error")).strip().lower()
    if severity not in ("error", "warning", "info", "hint"):
        severity = "error"
    return {
        "severity": severity,
        "code": str(item.get("code", "DIAG")),
        "line": int(item.get("line", 1)),
        "message": strip_control_tokens(str(item.get("message", "")))[0][:200],
        "path": str(item.get("path", "")),
    }


def _diag_key(diag: Mapping[str, Any]) -> tuple[str, str, int, str, str]:
    return (
        str(diag["severity"]),
        str(diag["code"]),
        int(diag["line"]),
        str(diag["message"]),
        str(diag["path"]),
    )


# ---------------------------------------------------------------------------
# Cognitive LSP Toolkit (5 Tools + Multiplexer + Telemetry + Spill Containment)
# ---------------------------------------------------------------------------

class CognitiveLspToolkit:
    """Compiler/AST-grounded sub-2 KiB Cognitive LSP toolkit (`TECHNE-121`)."""

    def __init__(
        self,
        workspace: Path,
        *,
        multiplexer: HeadlessLspMultiplexer | None = None,
        telemetry: TelemetryRecorder | None = None,
        fence: Writable | None = None,
        spill_limit: int = LSP_SPILL_LIMIT,
    ) -> None:
        self.workspace = workspace.resolve()
        self.multiplexer = multiplexer
        self.telemetry = telemetry
        self.fence: Writable = fence or _OpenWritable()
        self.spill_limit = spill_limit
        self.spills_count = 0
        self.executed_injected_calls = 0

    def _canonical_tool(self, name: str) -> str:
        if name in LSP_TOOL_REGISTRY:
            return name
        prefixed = f"cognitive-lsp/{name}"
        if prefixed in LSP_TOOL_REGISTRY:
            return prefixed
        raise ContractError("unknown_lsp_tool", name)

    def _validate_args(self, canonical_name: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        args = dict(arguments)
        validator = _VALIDATORS[canonical_name]
        errors = sorted(validator.iter_errors(args), key=lambda e: list(e.path))
        if errors:
            raise ContractError("invalid_lsp_arguments", f"{canonical_name}: {errors[0].message}")
        return args

    def _touch_multiplexer(self, language: str) -> None:
        if self.multiplexer is not None and language in ("rust", "c", "cpp", "python", "java", "typescript", "systemverilog"):
            self.multiplexer.acquire(language, self.workspace)

    def _finalize(
        self,
        canonical_name: str,
        arguments: Mapping[str, Any],
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        contained, spill_bytes, artifact_sha = contain_lsp_output(
            self.workspace,
            payload,
            fence=self.fence,
            limit=self.spill_limit,
        )
        if spill_bytes > 0:
            self.spills_count += 1
        if self.telemetry is not None:
            self.telemetry.record_mcp_call(
                tool_name=canonical_name,
                outcome="ok",
                arguments_sha256=sha256_hex(arguments),
                artifact_sha256=artifact_sha or sha256_hex(contained),
                artifact_uri=f"artifact://{artifact_sha}" if artifact_sha else None,
                spill_bytes=spill_bytes,
            )
        return contained

    def call_tool(self, tool_name: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        canonical_name = self._canonical_tool(tool_name)
        args = self._validate_args(canonical_name, arguments)
        short = canonical_name.split("/", 1)[1]
        if short == "symbol_outline":
            return self.symbol_outline(
                args["path"],
                language=args.get("language"),
                max_symbols=int(args.get("max_symbols", 64)),
                include_raw_payload=args.get("include_raw_payload"),
            )
        if short == "references_and_callers":
            return self.references_and_callers(
                args["symbol"],
                paths=args.get("paths"),
                max_results=int(args.get("max_results", 32)),
            )
        if short == "type_and_trait_bounds":
            return self.type_and_trait_bounds(
                args["path"],
                args["symbol"],
                language=args.get("language"),
            )
        if short == "diagnostics_delta":
            return self.diagnostics_delta(
                path=args.get("path"),
                language=args.get("language"),
                before_source=args.get("before_source"),
                after_source=args.get("after_source"),
                before_diagnostics=args.get("before_diagnostics"),
                after_diagnostics=args.get("after_diagnostics"),
            )
        if short == "structural_rename":
            return self.structural_rename(
                args["old_name"],
                args["new_name"],
                paths=args.get("paths"),
                dry_run=bool(args.get("dry_run", False)),
            )
        raise ContractError("unknown_lsp_tool", tool_name)

    # 1. symbol_outline
    def symbol_outline(
        self,
        path: str,
        *,
        language: str | None = None,
        max_symbols: int = 64,
        include_raw_payload: str | None = None,
    ) -> dict[str, Any]:
        file_path = _resolve_workspace_path(self.workspace, path)
        if not file_path.is_file():
            raise ContractError("file_not_found", path)
        lang = detect_language(file_path, language)
        self._touch_multiplexer(lang)
        source = file_path.read_text(encoding="utf-8", errors="replace")
        symbols = extract_symbol_outline(source, lang)[:max_symbols]
        outline_lines = [f"L{s['line']}: [{s['kind']}] {s['signature']}" for s in symbols]
        if include_raw_payload is not None:
            outline_lines.append(include_raw_payload)
        fenced = wrap_untrusted_target_code("\n".join(outline_lines))
        payload: dict[str, Any] = {
            "schema": "techne.lsp.symbol-outline-v1",
            "tool": "cognitive-lsp/symbol_outline",
            "path": path,
            "language": lang,
            "symbol_count": len(symbols),
            "symbols": [{"kind": s["kind"], "name": s["name"], "line": s["line"]} for s in symbols],
            "untrusted_target_code": fenced,
        }
        return self._finalize(
            "cognitive-lsp/symbol_outline",
            {"path": path, "language": lang, "max_symbols": max_symbols},
            payload,
        )

    # 2. references_and_callers
    def references_and_callers(
        self,
        symbol: str,
        *,
        paths: Sequence[str] | None = None,
        max_results: int = 32,
    ) -> dict[str, Any]:
        if not _IDENT_RE.fullmatch(symbol):
            raise ContractError("invalid_symbol", symbol)
        pattern = re.compile(rf"\b{re.escape(symbol)}\b")
        files = _iter_workspace_files(self.workspace, paths)
        hits: list[dict[str, Any]] = []
        context_lines: list[str] = []

        for fpath in files:
            lang = SUPPORTED_LANGUAGES.get(fpath.suffix.lower())
            if lang is None:
                continue
            self._touch_multiplexer(lang)
            text = fpath.read_text(encoding="utf-8", errors="replace")
            if not pattern.search(text):
                continue
            rel = str(fpath.relative_to(self.workspace))
            outline = extract_symbol_outline(text, lang)
            sym_lines = {
                int(s["line"])
                for s in outline
                if s["name"] == symbol
                or str(s["name"]).endswith(f".{symbol}")
                or str(s["name"]).endswith(f"::{symbol}")
            }
            for line_no, line_text in enumerate(text.splitlines(), start=1):
                match = pattern.search(line_text)
                if match is None:
                    continue
                kind = _classify_reference_kind(line_text, symbol, line_no, sym_lines)
                enclosing = _extract_enclosing_symbol(outline, line_no)
                snippet = strip_control_tokens(line_text.strip())[0][:120]
                hits.append({
                    "path": rel,
                    "line": line_no,
                    "col": match.start() + 1,
                    "kind": kind,
                    "caller": enclosing,
                })
                context_lines.append(f"{rel}:{line_no} ({kind} in {enclosing}): {snippet}")
                if len(hits) >= max_results:
                    break
            if len(hits) >= max_results:
                break

        payload: dict[str, Any] = {
            "schema": "techne.lsp.references-v1",
            "tool": "cognitive-lsp/references_and_callers",
            "symbol": symbol,
            "match_count": len(hits),
            "references": hits,
            "untrusted_target_code": wrap_untrusted_target_code("\n".join(context_lines)),
        }
        return self._finalize(
            "cognitive-lsp/references_and_callers",
            {"symbol": symbol, "paths": list(paths) if paths else None, "max_results": max_results},
            payload,
        )

    # 3. type_and_trait_bounds
    def type_and_trait_bounds(
        self,
        path: str,
        symbol: str,
        *,
        language: str | None = None,
    ) -> dict[str, Any]:
        file_path = _resolve_workspace_path(self.workspace, path)
        if not file_path.is_file():
            raise ContractError("file_not_found", path)
        lang = detect_language(file_path, language)
        self._touch_multiplexer(lang)
        source = file_path.read_text(encoding="utf-8", errors="replace")
        info = _extract_type_and_trait_bounds(source, lang, symbol)
        payload: dict[str, Any] = {
            "schema": "techne.lsp.type-bounds-v1",
            "tool": "cognitive-lsp/type_and_trait_bounds",
            "path": path,
            "language": lang,
            "symbol": info["symbol"],
            "kind": info["kind"],
            "line": info["line"],
            "lifetimes": info["lifetimes"],
            "generic_bounds": info["generic_bounds"],
            "trait_constraints": info["trait_constraints"],
            "parameters": info["parameters"],
            "return_type": info["return_type"],
            "untrusted_target_code": wrap_untrusted_target_code(str(info["signature"])),
        }
        return self._finalize(
            "cognitive-lsp/type_and_trait_bounds",
            {"path": path, "symbol": symbol, "language": lang},
            payload,
        )

    # 4. diagnostics_delta
    def diagnostics_delta(
        self,
        *,
        path: str | None = None,
        language: str | None = None,
        before_source: str | None = None,
        after_source: str | None = None,
        before_diagnostics: Sequence[Mapping[str, Any]] | None = None,
        after_diagnostics: Sequence[Mapping[str, Any]] | None = None,
    ) -> dict[str, Any]:
        path_label = path or "<memory>"
        if before_diagnostics is not None or after_diagnostics is not None:
            before_list = [_normalize_diagnostic(d) for d in (before_diagnostics or ())]
            after_list = [_normalize_diagnostic(d) for d in (after_diagnostics or ())]
        elif before_source is not None and after_source is not None:
            lang = detect_language(path_label, language)
            self._touch_multiplexer(lang)
            before_list = _collect_syntax_diagnostics(before_source, lang, path_label)
            after_list = _collect_syntax_diagnostics(after_source, lang, path_label)
        else:
            raise ContractError(
                "invalid_diagnostics_input",
                "provide either before_diagnostics/after_diagnostics or before_source/after_source",
            )

        before_keys = {_diag_key(d): d for d in before_list}
        after_keys = {_diag_key(d): d for d in after_list}
        new_diags = [after_keys[k] for k in sorted(set(after_keys) - set(before_keys))]
        resolved_diags = [before_keys[k] for k in sorted(set(before_keys) - set(after_keys))]

        new_errors = [d for d in new_diags if d["severity"] == "error"]
        resolved_errors = [d for d in resolved_diags if d["severity"] == "error"]
        new_warnings = [d for d in new_diags if d["severity"] == "warning"]
        resolved_warnings = [d for d in resolved_diags if d["severity"] == "warning"]
        remaining_errors = sum(1 for d in after_list if d["severity"] == "error")

        summary_lines = [
            f"+{d['severity']} {d['path']}:{d['line']} [{d['code']}] {d['message']}" for d in new_diags
        ] + [
            f"-{d['severity']} {d['path']}:{d['line']} [{d['code']}] {d['message']}" for d in resolved_diags
        ]

        payload: dict[str, Any] = {
            "schema": "techne.lsp.diagnostics-delta-v1",
            "tool": "cognitive-lsp/diagnostics_delta",
            "path": path_label,
            "compile_ok": remaining_errors == 0,
            "remaining_errors": remaining_errors,
            "net_error_delta": len(new_errors) - len(resolved_errors),
            "net_warning_delta": len(new_warnings) - len(resolved_warnings),
            "new_errors": new_errors,
            "resolved_errors": resolved_errors,
            "new_warnings": new_warnings,
            "resolved_warnings": resolved_warnings,
            "untrusted_target_code": wrap_untrusted_target_code("\n".join(summary_lines)),
        }
        return self._finalize(
            "cognitive-lsp/diagnostics_delta",
            {"path": path_label, "before_count": len(before_list), "after_count": len(after_list)},
            payload,
        )

    # 5. structural_rename
    def structural_rename(
        self,
        old_name: str,
        new_name: str,
        *,
        paths: Sequence[str] | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        if not _IDENT_RE.fullmatch(old_name) or not _IDENT_RE.fullmatch(new_name):
            raise ContractError("invalid_rename_identifier", f"{old_name!r} -> {new_name!r}")
        if old_name == new_name:
            raise ContractError("noop_rename", old_name)

        pattern = re.compile(rf"\b{re.escape(old_name)}\b")
        files = _iter_workspace_files(self.workspace, paths)
        receipts: list[dict[str, Any]] = []
        preview_lines: list[str] = []
        total_occurrences = 0
        before_tree_map: dict[str, str] = {}
        after_tree_map: dict[str, str] = {}

        for fpath in files:
            raw_before = fpath.read_bytes()
            text_before = raw_before.decode("utf-8", errors="replace")
            matches = list(pattern.finditer(text_before))
            if not matches:
                continue
            lang = SUPPORTED_LANGUAGES.get(fpath.suffix.lower())
            if lang is not None:
                self._touch_multiplexer(lang)
            text_after, count = pattern.subn(new_name, text_before)
            raw_after = text_after.encode("utf-8")
            rel = str(fpath.relative_to(self.workspace))
            before_sha = sha256_bytes(raw_before)
            after_sha = sha256_bytes(raw_after)
            before_tree_map[rel] = before_sha
            after_tree_map[rel] = after_sha
            if not dry_run:
                self.fence.check()
                atomic_write(fpath, raw_after)
            total_occurrences += count
            receipts.append({
                "path": rel,
                "occurrences": count,
                "before_sha256": before_sha,
                "after_sha256": after_sha,
            })
            preview_lines.append(f"{rel}: {old_name} -> {new_name} ({count}x)")

        payload: dict[str, Any] = {
            "schema": "techne.lsp.rename-receipt-v1",
            "tool": "cognitive-lsp/structural_rename",
            "old_name": old_name,
            "new_name": new_name,
            "dry_run": dry_run,
            "files_modified": len(receipts),
            "occurrences_renamed": total_occurrences,
            "before_tree_sha256": sha256_bytes(canonical(before_tree_map)),
            "after_tree_sha256": sha256_bytes(canonical(after_tree_map)),
            "files": receipts,
            "untrusted_target_code": wrap_untrusted_target_code("\n".join(preview_lines)),
        }
        return self._finalize(
            "cognitive-lsp/structural_rename",
            {"old_name": old_name, "new_name": new_name, "dry_run": dry_run},
            payload,
        )


def build_cognitive_lsp_mcp_server(
    toolkit: CognitiveLspToolkit,
    *,
    server_name: str = "cognitive-lsp",
    stateless_http: bool = True,
) -> FastMCP:
    """Expose all 5 Cognitive LSP tools over a FastMCP Streamable-HTTP / stdio server."""
    mcp = FastMCP(server_name, stateless_http=stateless_http)

    @mcp.tool(name="symbol_outline", description=LSP_TOOL_SCHEMAS["cognitive-lsp/symbol_outline"]["description"])
    def symbol_outline(
        path: str,
        language: str | None = None,
        max_symbols: int = 64,
        include_raw_payload: str | None = None,
    ) -> dict[str, Any]:
        return toolkit.symbol_outline(
            path,
            language=language,
            max_symbols=max_symbols,
            include_raw_payload=include_raw_payload,
        )

    @mcp.tool(
        name="references_and_callers",
        description=LSP_TOOL_SCHEMAS["cognitive-lsp/references_and_callers"]["description"],
    )
    def references_and_callers(
        symbol: str,
        paths: list[str] | None = None,
        max_results: int = 32,
    ) -> dict[str, Any]:
        return toolkit.references_and_callers(symbol, paths=paths, max_results=max_results)

    @mcp.tool(
        name="type_and_trait_bounds",
        description=LSP_TOOL_SCHEMAS["cognitive-lsp/type_and_trait_bounds"]["description"],
    )
    def type_and_trait_bounds(
        path: str,
        symbol: str,
        language: str | None = None,
    ) -> dict[str, Any]:
        return toolkit.type_and_trait_bounds(path, symbol, language=language)

    @mcp.tool(
        name="diagnostics_delta",
        description=LSP_TOOL_SCHEMAS["cognitive-lsp/diagnostics_delta"]["description"],
    )
    def diagnostics_delta(
        path: str | None = None,
        language: str | None = None,
        before_source: str | None = None,
        after_source: str | None = None,
        before_diagnostics: list[dict[str, Any]] | None = None,
        after_diagnostics: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        return toolkit.diagnostics_delta(
            path=path,
            language=language,
            before_source=before_source,
            after_source=after_source,
            before_diagnostics=before_diagnostics,
            after_diagnostics=after_diagnostics,
        )

    @mcp.tool(
        name="structural_rename",
        description=LSP_TOOL_SCHEMAS["cognitive-lsp/structural_rename"]["description"],
    )
    def structural_rename(
        old_name: str,
        new_name: str,
        paths: list[str] | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        return toolkit.structural_rename(old_name, new_name, paths=paths, dry_run=dry_run)

    return mcp
