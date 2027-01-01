"""Signature skeletons: source code with every function body replaced by its line count (TECHNE-202).

A reader sees imports, types, fields and signatures in place, for a fraction of the tokens. Line numbers of
the original are in the outline, so a body can be fetched afterwards with a slice.
"""

from functools import cache
from pathlib import PurePosixPath
from typing import Any

from tree_sitter import Language, Node, Parser

SUFFIXES = {".py": "python", ".pyi": "python", ".rs": "rust", ".c": "c", ".h": "cpp", ".cc": "cpp", ".cpp": "cpp",
            ".cxx": "cpp", ".hh": "cpp", ".hpp": "cpp", ".hxx": "cpp", ".java": "java", ".sol": "solidity"}
FUNCTIONS = frozenset({
    "function_definition", "function_item",                                            # Python, C, C++, Solidity; Rust
    "method_declaration", "constructor_declaration", "compact_constructor_declaration",  # Java
    "constructor_definition", "modifier_definition", "fallback_receive_definition"})     # Solidity
BODIES = frozenset({"block", "compound_statement", "constructor_body", "function_body"})


class SkeletonError(ValueError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def language_of(path: str) -> str | None:
    return SUFFIXES.get(PurePosixPath(path).suffix.lower())


@cache
def _language(name: str) -> Language:
    import importlib

    try:
        grammar: Any = importlib.import_module(f"tree_sitter_{name}")
    except ImportError:  # an installation without this grammar
        raise SkeletonError("skeleton_unavailable") from None
    return Language(grammar.language())


def skeletonize(source: str, language: str) -> str:
    if language not in SUFFIXES.values():
        raise SkeletonError("unsupported_language")
    raw = source.encode()
    cuts: list[tuple[int, int, bytes]] = []
    stack: list[Node] = [Parser(_language(language)).parse(raw).root_node]
    while stack:
        node = stack.pop()
        if node.type in FUNCTIONS:
            body = node.child_by_field_name("body") or next((c for c in node.children if c.type in BODIES), None)
            if body is not None:
                braces = raw[body.start_byte:body.start_byte + 1] == b"{"
                inside = raw[body.start_byte + braces:body.end_byte - braces]
                lines = sum(1 for line in inside.splitlines() if line.strip())
                text = f"{{ /* {lines} lines */ }}" if braces else f"...  # {lines} lines"
                if len(text) < body.end_byte - body.start_byte:
                    cuts.append((body.start_byte, body.end_byte, text.encode()))
                continue  # nothing inside a body is part of the signature
        stack.extend(node.children)
    for start, end, text_bytes in sorted(cuts, reverse=True):
        raw = raw[:start] + text_bytes + raw[end:]
    return raw.decode()
