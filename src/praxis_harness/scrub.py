"""Deterministic secret redaction for everything that reaches the model or a disk log (TECHNE-206).

Known values (every credential this worker resolved) go first, then patterns, then high-entropy values
that a name such as ``api_key`` announces, then BIP-39 mnemonics with a valid checksum. A finding becomes
``[REDACTED:<kind>:<sha8>]``: the same secret always gets the same marker, so the model can still tell two
apart. Bare hashes and hex digests are left alone.
"""

import hashlib
import math
import re
from collections import Counter
from collections.abc import Iterable
from functools import cache
from importlib.resources import files
from typing import Any

MIN_KNOWN = 6  # shorter "secrets" would redact ordinary words
NAMES = r"(?:api[_-]?key|access[_-]?key|secret|token|passwd|password|credentials?|auth[_-]?key)"

CHUNK = 256 * 1024

BREAK = re.compile(r"[{\[]")

# (kind, pattern, group that is the secret). Only the first may span lines: the others run on chunks, so that a
# large text scrubbed in a thread never holds the interpreter for long. A chunk ends with a line, or in one
# endless line of JSON before an object or a list.
PATTERNS: tuple[tuple[str, re.Pattern[str], int], ...] = (
    ("private_key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)"), 0),
    ("api_key", re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"), 0),
    ("github_token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})"), 0),
    ("aws_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), 0),
    ("google_key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}"), 0),
    ("slack_token", re.compile(r"\bxox[abeprs]-[A-Za-z0-9-]{10,}"), 0),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"), 0),
    ("bearer", re.compile(r"\b[Bb]earer[ \t]+([A-Za-z0-9._~+/-]{16,}=*)"), 1),
    ("basic_auth", re.compile(r"\b[Bb]asic[ \t]+([A-Za-z0-9+/]{16,}=*)"), 1),
    ("url_password", re.compile(r"://[^\s/:@\"']{1,128}:([^\s/@\"']{3,256})@"), 1),
    ("rpc_url", re.compile(r"\b(?:https?|wss?)://[^\s\"'<>/]{1,200}(?:infura\.io/(?:ws/)?v3|alchemy\.com/v2|"
                           r"alchemyapi\.io/v2|quiknode\.pro|ankr\.com/[a-z0-9_]{1,40}|chainstack\.com|blastapi\.io)"
                           r"/[A-Za-z0-9_-]{16,}/?"), 0),
    ("private_key", re.compile(r"(?i:private[ _-]?key)[\"' \t:=]{1,8}((?:0x)?[0-9a-fA-F]{64})\b"), 1),
)
ASSIGNED = re.compile(rf"(?i:{NAMES})[\"']?[ \t]{{0,3}}[:=][ \t]{{0,3}}[\"']?([A-Za-z0-9+/_=-]{{20,512}})")
NAMED = re.compile(rf"(?i){NAMES}$")
WORDS = re.compile(r"[A-Za-z]+")
GAP = re.compile(r"[\s,\"']{1,8}(?:\d{1,2}[.)]\s{0,3})?")  # words may be a JSON list or numbered lines
SIZES = (24, 21, 18, 15, 12)


def marker(kind: str, secret: str) -> str:
    return f"[REDACTED:{kind}:{hashlib.sha256(secret.encode()).hexdigest()[:8]}]"


def entropy(text: str) -> float:
    """Shannon entropy in bits per character."""
    return -sum(n / len(text) * math.log2(n / len(text)) for n in Counter(text).values())


def looks_random(text: str) -> bool:
    return (len(text) >= 20 and entropy(text) >= 3.5 and any(c.isdigit() for c in text)
            and any(c.isalpha() for c in text) and not text.startswith("phantom_"))


@cache
def wordlist() -> dict[str, int]:
    words = files("praxis_harness").joinpath("data/bip39-english.txt").read_text().split()
    return {word: index for index, word in enumerate(words)}


def is_mnemonic(words: list[str]) -> bool:
    """Whether the words carry a valid BIP-39 checksum. Prose almost never does."""
    bits = "".join(f"{wordlist()[w]:011b}" for w in words)
    check = len(bits) // 33
    entropy_bytes = int(bits[:-check], 2).to_bytes((len(bits) - check) // 8, "big")
    return f"{hashlib.sha256(entropy_bytes).digest()[0]:08b}"[:check] == bits[-check:]


def _chunks(text: str) -> Iterable[str]:
    at = 0
    while at < len(text):
        end = len(text)
        if end - at > CHUNK:
            line = text.find("\n", at + CHUNK, at + 2 * CHUNK)
            brace = BREAK.search(text, at + CHUNK) if line < 0 else None
            end = line + 1 if line >= 0 else brace.start() if brace else end
        yield text[at:end]
        at = end


class SecretScrubber:
    def __init__(self, secrets: Iterable[str] = ()):
        self._known: tuple[str, ...] = ()
        for secret in secrets:
            self.register(secret)

    def register(self, secret: str | None) -> None:
        if secret and len(secret) >= MIN_KNOWN and secret not in self._known:
            self._known = tuple(sorted((*self._known, secret), key=len, reverse=True))

    @property
    def known(self) -> tuple[str, ...]:
        return self._known

    def text(self, text: str) -> str:
        for secret in self._known:
            if secret in text:
                text = text.replace(secret, marker("secret", secret))
        text = self._apply(PATTERNS[:1], text)
        return self._mnemonics("".join(self._lines(part) for part in _chunks(text)))

    def _lines(self, text: str) -> str:
        text = self._apply(PATTERNS[1:], text)
        return ASSIGNED.sub(lambda m: self._replace(m, "entropy", 1) if looks_random(m[1]) else m[0], text)

    def _apply(self, patterns: tuple[tuple[str, re.Pattern[str], int], ...], text: str) -> str:
        for kind, pattern, group in patterns:
            text = pattern.sub(lambda m, k=kind, g=group: self._replace(m, k, g), text)  # type: ignore[misc]
        return text

    @staticmethod
    def _replace(match: re.Match[str], kind: str, group: int) -> str:
        start, end = match.start(group) - match.start(), match.end(group) - match.start()
        return match[0][:start] + marker(kind, match[group]) + match[0][end:]

    @staticmethod
    def _mnemonics(text: str) -> str:
        if text.count(" ") + text.count("\n") + text.count(",") < 11:
            return text
        index = wordlist()
        found: list[tuple[int, int]] = []
        run: list[re.Match[str]] = []

        def close() -> None:
            at = 0
            while at + SIZES[-1] <= len(run):
                for size in SIZES:
                    window = run[at:at + size]
                    if len(window) == size and is_mnemonic([m[0].lower() for m in window]):
                        found.append((window[0].start(), window[-1].end()))
                        at += size
                        break
                else:
                    at += 1

        for match in WORDS.finditer(text):
            if match[0].lower() not in index:
                if len(run) >= SIZES[-1]:
                    close()
                run = []
                continue
            if run and not GAP.fullmatch(text, run[-1].end(), match.start()):
                if len(run) >= SIZES[-1]:
                    close()
                run = []
            run.append(match)
        if len(run) >= SIZES[-1]:
            close()
        for start, end in reversed(found):
            text = text[:start] + marker("mnemonic", " ".join(WORDS.findall(text[start:end])).lower()) + text[end:]
        return text

    def scrub(self, value: Any, _name: str = "") -> Any:
        """Scrub every string of a JSON-like value; a random value under a telling key counts as assigned."""
        if isinstance(value, str):
            if NAMED.search(_name) and looks_random(value) and re.fullmatch(r"[A-Za-z0-9+/_=-]+", value):
                return marker("entropy", value) if value not in self._known else marker("secret", value)
            return self.text(value)
        if isinstance(value, dict):
            return {self.text(k) if isinstance(k, str) else k: self.scrub(v, str(k)) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            if len(value) >= SIZES[-1] and all(isinstance(v, str) for v in value):  # a mnemonic as a list of words
                joined = "\n".join(value)
                if self._mnemonics(joined) != joined:
                    return self._mnemonics(joined).split("\n")
            return [self.scrub(v) for v in value]
        return value


class StreamScrubber:
    """Replaces known values in a byte stream, also where one is split across two chunks."""

    def __init__(self, secrets: Iterable[str]):
        self.pairs = [(s.encode(), marker("secret", s).encode()) for s in sorted(secrets, key=len, reverse=True) if s]
        self.hold = max((len(s) for s, _ in self.pairs), default=1) - 1
        self.buffer = b""

    def feed(self, chunk: bytes) -> bytes:
        self.buffer += chunk
        for secret, replacement in self.pairs:
            self.buffer = self.buffer.replace(secret, replacement)
        cut = max(len(self.buffer) - self.hold, 0)
        out, self.buffer = self.buffer[:cut], self.buffer[cut:]
        return out

    def end(self) -> bytes:
        out, self.buffer = self.buffer, b""
        return out
