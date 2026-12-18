"""Child process for the HARNESS-05 restart test: run until paused at a turn boundary, report, then
wait to be SIGKILLed. Usage: pause_worker.py <tmp_path> <provider_url> <pause_after_turns>."""

import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from praxis.executors.protocol import ExecutionRequest  # noqa: E402
from praxis.executors.remote import RemoteExecutor  # noqa: E402
from praxis.kernel.spec import ProcessSpec  # noqa: E402
from praxis.workspaces.local import LocalWorkspaces  # noqa: E402

from praxis_harness.providers.openai_chat import OpenAIChatModel  # noqa: E402
from praxis_harness.worker import HarnessWorker  # noqa: E402

from conftest import ASGITransport  # noqa: E402
from test_checkpoint import registry  # noqa: E402


async def main(tmp: Path, url: str, pause_after: int) -> None:
    _, _, transport = registry(tmp)
    worker = HarnessWorker("harness-1", tmp / "worker", transport, "kernel",
                           lambda request: OpenAIChatModel("local-model", None, base_url=url),
                           heartbeat_seconds=0.05, lease_seconds=1)
    registered = await worker.register()
    controller = LocalWorkspaces(tmp / "controller")
    handle = controller.create("p")
    path = controller.path_for(handle, "p")
    adapter = RemoteExecutor(registered, "harness", controller, ASGITransport(worker.app(), "kernel"),
                             features=frozenset({"cancel"}))
    await adapter.start(ExecutionRequest("p", "a1", ProcessSpec("write the notes", "remote"),
                                         handle.workspace_id, path))
    steer = ASGITransport(worker.app(), "kernel")
    while len(worker.executor.usage.get("a1", [])) < pause_after:
        await asyncio.sleep(0.005)
    await steer.request("POST", "/v1/worker/steer", {"process_id": "p", "generation": registered.generation,
                                                     "action": "pause"})
    outcome = await adapter.collect_result("a1")
    print(json.dumps({"workspace_id": handle.workspace_id, "status": outcome.status.value,
                      "reason": outcome.reason, "stdout": outcome.stdout, "generation": registered.generation}),
          flush=True)
    await asyncio.sleep(3600)  # SIGKILLed here: no shutdown path runs


asyncio.run(main(Path(sys.argv[1]), sys.argv[2], int(sys.argv[3])))
