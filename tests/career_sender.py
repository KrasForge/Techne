"""The server ``techne.browser_cell.mcp --send`` with forms on loopback, as a program: STORE_AND_LEDGER WORKSPACE."""

import asyncio
import json
import sys
from pathlib import Path

from mock_ats import Ats
from techne.browser_cell.mcp import Sending, build_sender
from test_adr0023_browser_cell import KEY, OWN, cell

from techne.browser_cell.submit_lock import Approval


async def main(shared: Path, workspace: Path) -> None:
    given = json.loads((workspace / "signed_application.json").read_text())
    async with Ats() as ats:
        session = Sending(lambda: cell(ats, shared, OWN + "/two"), workspace, given["staged"],
                          Approval(given["signoff"], KEY.public_key(), shared / "ledger"))
        try:
            await build_sender(session).run_stdio_async()
        finally:
            (workspace / "writes.json").write_text(json.dumps(ats.writes))


asyncio.run(main(Path(sys.argv[1]), Path(sys.argv[2])))
