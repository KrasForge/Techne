"""Watermarked handoff to Noesis and Modulo (CAPTURE-04).

``capture_poll(cursor)`` pages through the capture journal in commit order. The cursor is opaque
(a sequence watermark MACed with the feed secret), so a forged or edited cursor is refused with
``invalid_cursor``. Each item carries its route and raw-snapshot lineage:

- external documents, papers and web captures go to Noesis ingest;
- personal voice notes, meetings, highlights, clipboard text and screenshots go to Modulo's inbox
  and graph.

Delivery is at least once. A consumer upserts each item by ``capture_id`` (idempotent) and persists
the next cursor only after the whole batch is durable. A consumer killed at any point and restarted
from its last persisted cursor gets no gap and no duplicate.

``FeedApplication`` serves ``GET /v1/captures/poll?cursor=&limit=`` and refuses to run without a
bearer token. An unauthenticated request gets 401, matching Noesis's fail-closed rule.
"""

import base64
import hashlib
import hmac
import json
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import parse_qs

from techne.capture.archive import Archive, Capture
from techne.contract import ContractError, atomic_write, canonical

MAX_LIMIT = 500
NOESIS_MIME = ("application/pdf", "text/html", "application/epub+zip", "text/plain")
MODULO_MIME_PREFIX = ("audio/", "image/", "video/")


def route(capture: Capture) -> str:
    """``noesis`` for external documents, papers and web captures; ``modulo`` for personal media."""
    if capture.mime_type.startswith(MODULO_MIME_PREFIX) or capture.mime_type == "text/x-highlight+json" \
            or capture.source_uri_or_device in ("clipboard",) or capture.source_uri_or_device.startswith("device:"):
        return "modulo"
    return "noesis" if capture.mime_type in NOESIS_MIME else "modulo"


class Feed:
    def __init__(self, archive: Archive, secret: bytes):
        if not secret:
            raise ContractError("feed_secret_required")
        self.archive = archive
        self.secret = secret

    def cursor(self, seq: int) -> str:
        body = base64.urlsafe_b64encode(canonical({"v": 1, "seq": seq})).decode().rstrip("=")
        tag = hmac.new(self.secret, body.encode(), hashlib.sha256).hexdigest()[:32]
        return f"{body}.{tag}"

    def position(self, cursor: str | None) -> int:
        if not cursor:
            return 0
        body, _, tag = cursor.partition(".")
        expected = hmac.new(self.secret, body.encode(), hashlib.sha256).hexdigest()[:32]
        if not hmac.compare_digest(expected, tag):
            raise ContractError("invalid_cursor")
        try:
            data = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        except ValueError:
            raise ContractError("invalid_cursor") from None
        if data.get("v") != 1 or type(data.get("seq")) is not int or data["seq"] < 0:
            raise ContractError("invalid_cursor")
        return int(data["seq"])

    def capture_poll(self, cursor: str | None = None, limit: int = 100) -> dict[str, Any]:
        if type(limit) is not int or not 0 < limit <= MAX_LIMIT:
            raise ContractError("invalid_limit", f"1..{MAX_LIMIT}")
        after = self.position(cursor)
        captures = self.archive.captures(after, limit + 1)
        page, more = captures[:limit], len(captures) > limit
        items = []
        for capture in page:
            derived = [{"derived_id": d["derived_id"], "kind": d["kind"], "locator": d["locator"],
                        "extractor_version": d["extractor_version"], "payload": d["payload"]}
                       for d in self.archive.derived(capture.capture_id)]
            items.append({"capture_id": capture.capture_id, "route": route(capture), "capture": capture.to_dict(),
                          "lineage": {"raw_snapshot": {"capture_id": capture.capture_id, "sha256": capture.sha256}},
                          "derived": derived})
        last = page[-1].seq if page else after
        return {"items": items, "next_cursor": self.cursor(last), "has_more": more}


class Sink(Protocol):
    def upsert(self, item: dict[str, Any]) -> bool: ...


class SQLiteSink:
    """Reference idempotent store keyed by ``capture_id``: the Noesis ingest queue or Modulo inbox."""

    def __init__(self, path: Path, table: str):
        if table not in ("noesis_ingest", "modulo_inbox"):
            raise ValueError(table)
        self.table = table
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute(f"CREATE TABLE IF NOT EXISTS {table} (capture_id TEXT PRIMARY KEY, sha256 TEXT, body TEXT)")

    def upsert(self, item: dict[str, Any]) -> bool:
        cursor = self.db.execute(f"INSERT OR IGNORE INTO {self.table} VALUES(?,?,?)",
                                 (item["capture_id"], item["lineage"]["raw_snapshot"]["sha256"],
                                  json.dumps(item, sort_keys=True)))
        return cursor.rowcount == 1

    def ids(self) -> list[str]:
        return [row[0] for row in self.db.execute(f"SELECT capture_id FROM {self.table} ORDER BY capture_id")]


class FeedConsumer:
    """Polls, routes each item to its sink, then persists the cursor (only after the batch landed)."""

    def __init__(self, poll: Callable[[str | None, int], dict[str, Any]], sinks: dict[str, Sink], cursor_file: Path):
        self.poll = poll
        self.sinks = sinks
        self.cursor_file = cursor_file

    def load_cursor(self) -> str | None:
        return self.cursor_file.read_text().strip() or None if self.cursor_file.exists() else None

    def step(self, limit: int = 50, on_item: Callable[[dict[str, Any]], None] | None = None) -> bool:
        page = self.poll(self.load_cursor(), limit)
        for item in page["items"]:
            sink = self.sinks.get(item["route"])
            if sink is None:
                raise ContractError("no_sink_for_route", item["route"])
            sink.upsert(item)
            if on_item is not None:
                on_item(item)
        atomic_write(self.cursor_file, page["next_cursor"].encode())
        return bool(page["has_more"])

    def drain(self, limit: int = 50) -> None:
        while self.step(limit):
            pass


class FeedApplication:
    """``GET /v1/captures/poll`` behind a required bearer token."""

    def __init__(self, feed: Feed, bearer: str):
        if not bearer:
            raise ContractError("unauthenticated_listener", "the capture feed requires a bearer token")
        self.feed = feed
        self.bearer = bearer

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            return
        headers = {k.lower(): v for k, v in scope.get("headers", [])}
        if not hmac.compare_digest(headers.get(b"authorization", b""), f"Bearer {self.bearer}".encode()):
            status, payload = 401, {"error": {"code": "unauthorized"}}
        elif scope["method"] != "GET" or scope["path"] != "/v1/captures/poll":
            status, payload = 404, {"error": {"code": "not_found"}}
        else:
            query = parse_qs(scope.get("query_string", b"").decode())
            try:
                limit = int(query.get("limit", ["100"])[0])
                status, payload = 200, self.feed.capture_poll(query.get("cursor", [None])[0], limit)
            except ValueError as exc:
                status, payload = 422, {"error": {"code": exc.code if isinstance(exc, ContractError) else "invalid_limit"}}
        await send({"type": "http.response.start", "status": status, "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": json.dumps(payload).encode()})
