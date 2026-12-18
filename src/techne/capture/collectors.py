"""Resident local collectors behind a fail-closed privacy boundary (CAPTURE-02).

Collectors cover meeting and microphone audio (PCM chunks), browser pages and highlights, watched
PDF and paper directories, clipboard text and screenshots. Every event passes the pre-commit
``PrivacyFilter`` before any byte is staged:

- the explicit pause toggle;
- app, domain and window-title denylists;
- a PII and secret scrubber on text payloads.

A dropped event touches neither the staging ring nor the archive. Only a redacted audit counter
records it, keyed by reason and channel and never by the URL, title or content.

Staged items wait in a ``RingBuffer`` with separate RAM and disk caps, which are never exceeded.
When the commit sink is unavailable the oldest staged item is evicted and counted. Collectors have
no network code, and a policy that asks for egress is refused.

If the policy file is missing or malformed (unknown keys, wrong types, an invalid regex, egress
requested), the collectors refuse to commit anything (``privacy_policy_unavailable``).
"""

import fnmatch
import json
import re
import struct
import tomllib
import wave
from collections import Counter, deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlsplit

from techne.contract import ContractError, atomic_write, canonical, closed, sha256_bytes

UNAVAILABLE = "privacy_policy_unavailable"
CHANNELS = ("audio", "browser", "document", "clipboard", "screenshot")
BUILTIN_SCRUB = {
    "email": r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}",
    "phone": r"(?<!\d)\+?\d{1,3}[ .-]?\(?\d{3}\)?[ .-]?\d{3}[ .-]?\d{4}(?!\d)",
    "credit_card": r"(?<!\d)(?:\d[ -]?){13,16}(?!\d)",
    "us_ssn": r"(?<!\d)\d{3}-\d{2}-\d{4}(?!\d)",
    "aws_access_key": r"AKIA[0-9A-Z]{16}",
    "github_token": r"gh[pousr]_[A-Za-z0-9]{20,}",
    "api_key": r"(?i)(?:api[_-]?key|secret|token)\s*[:=]\s*['\"]?[A-Za-z0-9_\-]{16,}",
}


@dataclass(frozen=True)
class CaptureEvent:
    channel: str
    captured_at_utc: str
    source: str
    mime_type: str
    payload: bytes
    app: str = ""
    window_title: str = ""
    url: str = ""


@dataclass(frozen=True)
class PrivacyPolicy:
    version: str
    paused: bool
    apps: tuple[str, ...]
    domains: tuple[str, ...]
    titles: tuple[re.Pattern[str], ...]
    scrub: tuple[tuple[str, re.Pattern[str]], ...]

    @classmethod
    def load(cls, path: Path) -> "PrivacyPolicy":
        try:
            raw = tomllib.loads(path.read_text())
            closed(raw, UNAVAILABLE, "policy", {"version", "deny"}, {"paused", "egress", "scrub"})
            deny = closed(raw["deny"], UNAVAILABLE, "deny", (), {"apps", "domains", "window_title_patterns"})
            scrub = closed(raw.get("scrub", {}), UNAVAILABLE, "scrub", (), {"builtin", "patterns"})
            if raw.get("egress", False) is not False:
                raise ContractError(UNAVAILABLE, "collectors have zero network egress; egress must be false")
            if not isinstance(raw["version"], str) or not raw["version"] or raw.get("paused", False) not in (True, False):
                raise ContractError(UNAVAILABLE, "version / paused")
            lists = {key: deny.get(key, []) for key in ("apps", "domains", "window_title_patterns")}
            if not all(isinstance(v, list) and all(isinstance(x, str) and x for x in v) for v in lists.values()):
                raise ContractError(UNAVAILABLE, "deny lists must be lists of strings")
            builtin = scrub.get("builtin", sorted(BUILTIN_SCRUB))
            extra = scrub.get("patterns", {})
            if not isinstance(builtin, list) or set(builtin) - set(BUILTIN_SCRUB) or not isinstance(extra, dict):
                raise ContractError(UNAVAILABLE, "scrub")
            patterns = [(name, re.compile(BUILTIN_SCRUB[name])) for name in sorted(builtin)]
            patterns += [(str(name), re.compile(str(rx))) for name, rx in sorted(extra.items())]
            titles = tuple(re.compile(rx) for rx in lists["window_title_patterns"])
        except ContractError:
            raise
        except (OSError, ValueError, TypeError, re.error, tomllib.TOMLDecodeError) as exc:
            raise ContractError(UNAVAILABLE, f"{type(exc).__name__}: {exc}") from None
        return cls(raw["version"], raw.get("paused", False), tuple(a.lower() for a in lists["apps"]),
                   tuple(d.lower() for d in lists["domains"]), titles, tuple(patterns))


class AuditLog:
    """Redacted counters only: ``{"<decision>:<reason>:<channel>": count}``. Never content."""

    def __init__(self, path: Path | None = None):
        self.path = path
        self.counts: Counter[str] = Counter()

    def count(self, key: str, amount: int = 1) -> None:
        self.counts[key] += amount
        if self.path is not None:
            atomic_write(self.path, canonical(dict(sorted(self.counts.items()))))


def _domain_matches(host: str, denied: str) -> bool:
    """``example.com`` and ``*.example.com`` both deny the domain and every subdomain."""
    base = denied[2:] if denied.startswith("*.") else denied
    return host == base or host.endswith("." + base)


class PrivacyFilter:
    def __init__(self, policy: PrivacyPolicy | None, audit: AuditLog):
        self.policy = policy
        self.audit = audit
        self.paused = policy.paused if policy is not None else True

    @classmethod
    def from_file(cls, path: Path, audit: AuditLog) -> "PrivacyFilter":
        try:
            return cls(PrivacyPolicy.load(path), audit)
        except ContractError:
            audit.count(f"refused:{UNAVAILABLE}:all")
            return cls(None, audit)

    def decide(self, event: CaptureEvent) -> str | None:
        """``None`` to keep the event, else the redacted drop reason."""
        if self.policy is None:
            raise ContractError(UNAVAILABLE, "no valid privacy policy is loaded; nothing is committed")
        if self.paused:
            return "paused"
        if event.app and event.app.lower() in self.policy.apps:
            return "denied_app"
        host = (urlsplit(event.url).hostname or "").lower() if event.url else ""
        if host and any(_domain_matches(host, d) for d in self.policy.domains):
            return "denied_domain"
        if event.window_title and any(p.search(event.window_title) for p in self.policy.titles):
            return "denied_window_title"
        return None

    def scrub(self, text: str) -> tuple[str, Counter[str]]:
        assert self.policy is not None
        found: Counter[str] = Counter()
        for name, pattern in self.policy.scrub:
            text, count = pattern.subn(f"[REDACTED:{name}]", text)
            found[name] += count
        return text, found


class Sink(Protocol):
    def commit(self, event: CaptureEvent, redaction_policy_version: str) -> str: ...


class ArchiveSink:
    """Commits to the CAPTURE-01 archive."""

    def __init__(self, archive: Any):
        self.archive = archive

    def commit(self, event: CaptureEvent, redaction_policy_version: str) -> str:
        capture = self.archive.ingest(event.payload, event.mime_type, event.captured_at_utc, event.source,
                                      redaction_policy_version)
        return str(capture.capture_id)


class SinkUnavailable(RuntimeError):
    pass


@dataclass
class RingBuffer:
    """Staging with hard caps. Items live in RAM up to ``max_ram_bytes``; beyond that they spill to
    ``staging`` files up to ``max_disk_bytes``; beyond that the oldest staged item is evicted."""

    staging: Path
    max_ram_bytes: int
    max_disk_bytes: int
    ram: deque[CaptureEvent] = field(default_factory=deque)
    disk: deque[tuple[Path, CaptureEvent]] = field(default_factory=deque)
    ram_bytes: int = 0
    disk_bytes: int = 0
    peak_ram: int = 0
    peak_disk: int = 0
    evicted: int = 0
    reserved: int = 0

    def __post_init__(self) -> None:
        self.staging.mkdir(parents=True, exist_ok=True)

    def reserve(self, size: int) -> None:
        """A producer's fixed working buffer (say, the audio segment being filled) counts against the
        RAM cap too, so reserved + staged RAM never exceeds ``max_ram_bytes``."""
        if self.reserved + size > self.max_ram_bytes:
            raise ContractError("invalid_ring_buffer_caps", "max_ram_bytes is below the producers' working buffers")
        self.reserved += size

    @property
    def ram_in_use(self) -> int:
        return self.reserved + self.ram_bytes

    def push(self, event: CaptureEvent) -> None:
        size = len(event.payload)
        if size > self.max_ram_bytes - self.reserved and size > self.max_disk_bytes:
            self.evicted += 1
            return
        if self.reserved + self.ram_bytes + size <= self.max_ram_bytes:
            self.ram.append(event)
            self.ram_bytes += size
        else:
            while self.disk and self.disk_bytes + size > self.max_disk_bytes:
                path, old = self.disk.popleft()
                path.unlink(missing_ok=True)
                self.disk_bytes -= len(old.payload)
                self.evicted += 1
            if self.disk_bytes + size > self.max_disk_bytes:
                self.evicted += 1
                return
            path = self.staging / f"{sha256_bytes(event.payload)[:16]}-{len(self.disk)}.stage"
            path.write_bytes(event.payload)
            self.disk.append((path, event))
            self.disk_bytes += size
        self.peak_ram = max(self.peak_ram, self.ram_in_use)
        self.peak_disk = max(self.peak_disk, self.disk_bytes)

    def drain(self, commit: Callable[[CaptureEvent], None]) -> int:
        """Commit oldest-first. Stops at the first ``SinkUnavailable`` and keeps what's left staged."""
        committed = 0
        while self.disk or self.ram:
            if self.disk:
                path, event = self.disk[0]
                commit(event)
                self.disk.popleft()
                path.unlink(missing_ok=True)
                self.disk_bytes -= len(event.payload)
            else:
                event = self.ram[0]
                commit(event)
                self.ram.popleft()
                self.ram_bytes -= len(event.payload)
            committed += 1
        return committed


class Collector:
    """One intake channel: filter → scrub → stage → commit."""

    def __init__(self, channel: str, privacy: PrivacyFilter, buffer: RingBuffer, sink: Sink):
        if channel not in CHANNELS:
            raise ValueError(channel)
        self.channel = channel
        self.privacy = privacy
        self.buffer = buffer
        self.sink = sink
        self.committed: list[str] = []

    def submit(self, event: CaptureEvent) -> str | None:
        """Returns the drop reason, or ``None`` when the event was staged (and committed if possible)."""
        reason = self.privacy.decide(event)  # raises privacy_policy_unavailable before anything is staged
        if reason is not None:
            self.privacy.audit.count(f"dropped:{reason}:{self.channel}")
            return reason
        if event.mime_type.startswith("text/"):
            text, found = self.privacy.scrub(event.payload.decode("utf-8", errors="replace"))
            for name, count in found.items():
                if count:
                    self.privacy.audit.count(f"scrubbed:{name}:{self.channel}", count)
            event = CaptureEvent(**{**event.__dict__, "payload": text.encode()})
        self.buffer.push(event)
        self.flush()
        return None

    def flush(self) -> None:
        assert self.privacy.policy is not None
        version = self.privacy.policy.version

        def commit(event: CaptureEvent) -> None:
            self.committed.append(self.sink.commit(event, version))
        try:
            self.buffer.drain(commit)
        except SinkUnavailable:
            pass
        evicted = self.buffer.evicted
        if evicted:
            self.privacy.audit.count(f"evicted:ring_buffer_full:{self.channel}", evicted)
            self.buffer.evicted = 0


def browser_event(url: str, title: str, html: str, at: str, highlight: str | None = None,
                  app: str = "browser") -> CaptureEvent:
    body = html if highlight is None else json.dumps({"highlight": highlight, "page": html}, ensure_ascii=False)
    return CaptureEvent("browser", at, url, "text/html" if highlight is None else "text/x-highlight+json",
                        body.encode(), app=app, window_title=title, url=url)


class AudioSegmenter:
    """Groups PCM chunks into fixed-length WAV segments; only full segments (and the tail) leave RAM."""

    def __init__(self, collector: Collector, rate: int = 16000, segment_seconds: int = 30, device: str = "mic-0"):
        self.collector = collector
        self.rate = rate
        self.segment_frames = rate * segment_seconds
        self.device = device
        collector.buffer.reserve(self.segment_frames * 2 + 44)  # the segment being filled, plus its WAV header
        self.pending = bytearray()
        self.started: str | None = None
        self.peak_pending = 0

    def feed(self, pcm: bytes, at: str) -> None:
        self.started = self.started or at
        self.pending.extend(pcm)
        self.peak_pending = max(self.peak_pending, len(self.pending))
        if len(self.pending) >= self.segment_frames * 2:
            self._emit()

    def close(self) -> None:
        if self.pending:
            self._emit()

    def _emit(self) -> None:
        import io

        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as writer:
            writer.setnchannels(1)
            writer.setsampwidth(2)
            writer.setframerate(self.rate)
            writer.writeframes(bytes(self.pending))
        assert self.started is not None
        self.collector.submit(CaptureEvent("audio", self.started, f"device:{self.device}", "audio/wav",
                                           buffer.getvalue(), app="recorder"))
        self.pending.clear()
        self.started = None


class DirectoryWatcher:
    """Polls a watched directory for new or changed PDF/paper files (no inotify dependency)."""

    def __init__(self, collector: Collector, root: Path, patterns: Iterable[str] = ("*.pdf",)):
        self.collector = collector
        self.root = root
        self.patterns = tuple(patterns)
        self.seen: dict[str, tuple[int, int]] = {}

    def poll(self, at: str) -> list[str]:
        found = []
        for path in sorted(self.root.iterdir()):
            if not path.is_file() or not any(fnmatch.fnmatch(path.name, p) for p in self.patterns):
                continue
            stat = path.stat()
            key = (stat.st_size, stat.st_mtime_ns)
            if self.seen.get(path.name) == key:
                continue
            self.seen[path.name] = key
            mime = "application/pdf" if path.suffix.lower() == ".pdf" else "application/octet-stream"
            if self.collector.submit(CaptureEvent("document", at, path.resolve().as_uri(), mime, path.read_bytes(),
                                                  app="files")) is None:
                found.append(path.name)
        return found


def silence(frames: int) -> bytes:
    return struct.pack(f"<{frames}h", *([0] * frames))
