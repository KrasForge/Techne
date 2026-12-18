"""Child for the CAPTURE-04 resume test: consume the feed slowly until SIGKILLed (or drained)."""

import json
import sys
import time
from pathlib import Path

from techne.capture.archive import Archive
from techne.capture.feed import Feed, FeedConsumer, SQLiteSink

root = Path(sys.argv[1])
feed = Feed(Archive(root / "archive"), b"feed-secret")
consumer = FeedConsumer(feed.capture_poll, {"noesis": SQLiteSink(root / "noesis.db", "noesis_ingest"),
                                            "modulo": SQLiteSink(root / "modulo.db", "modulo_inbox")},
                        root / "cursor")


def delivered(item):
    with (root / "deliveries.log").open("a") as log:
        log.write(json.dumps(item["capture_id"]) + "\n")
    time.sleep(0.004)


print("ready", flush=True)
while consumer.step(limit=7, on_item=delivered):
    pass
print("drained", flush=True)
