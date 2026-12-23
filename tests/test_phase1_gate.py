"""Phase 1 exit gate: a wall-limited agent run cancelled mid-stream through the kernel within 250 ms,
with the CanonicalDirectory untouched."""

import asyncio
import time

from praxis.kernel.authority import Authority
from praxis.kernel.capabilities import Resource
from praxis.kernel.lifecycle import State
from praxis.kernel.runtime import Kernel
from praxis.kernel.spec import ProcessSpec
from praxis.remote.asgi import WorkerApplication
from praxis.remote.heartbeat import Heartbeats, RegistryRPC
from praxis.remote.placement import DistributedScheduler, WorkerPlacement, WorkerPlacementPolicy
from praxis.remote.workers import WorkerRegistry
from praxis.storage.sqlite import SQLiteStore
from praxis.workspaces.local import LocalWorkspaces
from praxis.workspaces.transaction import CanonicalDirectory

from praxis_harness.worker import HarnessWorker

from conftest import ASGITransport, requires_bwrap
from test_executor import StreamingModel

pytestmark = requires_bwrap


def test_wall_limited_run_cancels_mid_stream_and_leaves_canonical_untouched(tmp_path):
    async def go():
        closed = asyncio.Event()

        async def handle(reader, writer):
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\ntransfer-encoding: chunked\r\n\r\n")
            try:
                while True:
                    writer.write(b"f\r\ndata: token\r\n\r\n\r\n")
                    await writer.drain()
                    await asyncio.sleep(0.02)
            except (ConnectionError, OSError):
                pass
            finally:
                closed.set()
                writer.close()

        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        model = StreamingModel(f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/stream")
        store = SQLiteStore(tmp_path / "kernel.db")
        registry = WorkerRegistry(store, lambda credential, worker_id: "operator")
        heartbeats = Heartbeats(registry, ttl_seconds=60)
        worker = HarnessWorker("harness-1", tmp_path / "worker",
                               ASGITransport(WorkerApplication(RegistryRPC(heartbeats)), "reg"), "kernel",
                               lambda request: model, heartbeat_seconds=0.05, lease_seconds=5)
        await worker.register()
        await worker.heartbeat()
        kernel = Kernel(store, LocalWorkspaces(tmp_path / "controller"), {},
                        authority=Authority(execution_defaults=frozenset({"harness"})))
        canonical = CanonicalDirectory(tmp_path / "canonical")
        (canonical.pointer.resolve() / "README.md").write_text("canonical v1\n")
        before = {p.name: p.read_bytes() for p in canonical.root.rglob("*") if p.is_file()}
        revision = canonical.pointer.resolve()
        process = kernel.create(ProcessSpec("research and write", "harness", contract={"required_outputs": ["report.md"]},
                                             budget={"wall_milliseconds": 60_000}),
                                canonical=canonical)
        kernel.authority.issue(process.process_id, Resource.FILESYSTEM, frozenset({"read"}), str(canonical.root))
        scheduler = DistributedScheduler(kernel, WorkerPlacement(heartbeats),
                                         lambda w: ASGITransport(worker.app(), "kernel"))
        run = asyncio.create_task(scheduler.run(process.process_id, WorkerPlacementPolicy("harness")))
        await asyncio.wait_for(model.streaming.wait(), 10)
        start = time.monotonic()
        await kernel.cancel(process.process_id)
        await asyncio.wait_for(closed.wait(), 2)
        elapsed = time.monotonic() - start
        outcome = await run
        server.close()
        after = {p.name: p.read_bytes() for p in canonical.root.rglob("*") if p.is_file()}
        return elapsed, outcome, kernel.processes[process.process_id].state, revision, canonical.pointer.resolve(), before, after
    elapsed, outcome, state, revision, revision_after, before, after = asyncio.run(go())
    assert elapsed < 0.25, elapsed
    assert outcome.status.value == "cancelled" and state == State.CANCELLED
    assert before["README.md"] == b"canonical v1\n"
    assert revision_after == revision and after == before
