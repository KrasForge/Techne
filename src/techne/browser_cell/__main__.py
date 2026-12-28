"""For Praxis: ``python -m techne.browser_cell stage|submit|deliver --job DIR``.

``stage`` fills in what is known without a model and writes ``staged_application.json``. Questions that stay open are in
it, and Modulo lets nobody sign it then. ``submit`` reads that file, the bundle and the signature of a person as JSON
``{"bundle", "staged", "signoff"}`` and writes ``submission.json``. ``deliver`` hands the result of either to Modulo.
Exit code 3: a person has to do something; 4: the form is no longer what was signed.
"""

import argparse
import asyncio
import json
import os
import sys
from collections.abc import Awaitable, Callable
from contextlib import suppress
from pathlib import Path
from typing import Any

from techne.browser_cell import modulo
from techne.browser_cell.cell import NEEDS_HUMAN, BrowserCell
from techne.browser_cell.config import load_job, make_cell, store_of
from techne.browser_cell.submit_lock import DRIFT, LOCKED, Approval, CellError, load_signer
from techne.browser_cell.takeover import Takeover


def show_to(link_file: Path) -> Callable[[BrowserCell, Callable[[], bool]], Awaitable[None]]:
    """Ask the owner through Modulo to take the browser over, or without Modulo with a file that has the link."""

    async def person(cell: BrowserCell, settled: Callable[[], bool]) -> None:
        view = Takeover(cell.page)
        about = {"run_id": cell.job.run_id}
        try:
            link = await view.start()
            if modulo.configured():
                await modulo.tell({"event": "takeover", **about, "link": link})
            else:
                link_file.touch(mode=0o600)
                link_file.write_text(json.dumps({"schema": "aristoteles.career.takeover-v1", **about, "link": link}))
            if not await view.wait(settled=settled):
                raise CellError("captcha_detected", "nobody has solved it")
        finally:
            await view.aclose()
            link_file.unlink(missing_ok=True)
            if modulo.configured():
                with suppress(CellError):  # Modulo sees by itself that the link is dead
                    await modulo.tell({"event": "takeover_done", **about}, tries=2)

    return person


async def stage(cell: BrowserCell) -> dict[str, Any]:
    await cell.start()
    await cell.open()
    await cell.autofill()
    return await cell.stage()


async def submit(cell: BrowserCell, staged: dict[str, Any], envelope: Any, signer: str, ledger: Path) -> dict[str, Any]:
    approval = Approval(envelope, load_signer(signer), ledger)
    await cell.restore(staged, approval)
    return await cell.submit(staged, approval)


async def run(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    store = store_of(args.job)
    if args.action == "deliver":
        about = modulo.message(args.job, store)
        await modulo.tell(about)
        said = {"event": about["event"], "run_id": about["run_id"], "delivered": True}
        (args.job / "delivered.json").write_text(json.dumps(said, sort_keys=True))
        return 0, said
    if args.action == "submit":
        try:
            given = json.load(sys.stdin)
            bundle, staged, envelope = given["bundle"], given["staged"], given["signoff"]
            run_id, cv, cover = str(staged["run_id"]), staged["cv_pdf_artifact"], staged["cover_pdf_artifact"]
        except (ValueError, KeyError, TypeError):
            raise CellError(LOCKED, "needs bundle, staged and signoff", 403) from None
        (args.job / "run.json").write_text(json.dumps({"run_id": run_id}))
        (args.job / "career.bundle-v1.json").write_text(json.dumps(bundle))
        (args.job / "cv.pdf").write_bytes(store.get(str(cv)))
        (args.job / "cover_letter.pdf").write_bytes(store.get(str(cover)))
    cell = make_cell(load_job(args.job), store, person=show_to(args.job / "career-takeover.json"))
    try:
        if args.action == "stage":
            staged = await stage(cell)
            (args.job / "staged_application.json").write_text(json.dumps(staged, indent=2, sort_keys=True))
            fields = json.loads(cell.store.get(staged["form_fields_artifact"]))
            open_ones = len(staged["unresolved_human_questions"])
            return 0, cell.telemetry("staged", len(fields), open_ones)
        env = os.environ
        if not env.get("TECHNE_CAREER_SIGNER") or not env.get("TECHNE_CAREER_LEDGER"):
            raise CellError("not_configured", "TECHNE_CAREER_SIGNER and TECHNE_CAREER_LEDGER")
        sent = await submit(cell, staged, envelope, env["TECHNE_CAREER_SIGNER"], Path(env["TECHNE_CAREER_LEDGER"]))
        (args.job / "submission.json").write_text(json.dumps(sent, indent=2, sort_keys=True))
        fields = json.loads(cell.store.get(staged["form_fields_artifact"]))
        return 0 if sent["outcome"] == "submitted" else 3, {**cell.telemetry("submitted", len(fields), 0), "outcome": sent["outcome"]}
    except CellError as error:
        outcome = {DRIFT: "drift_aborted", "captcha_detected": "captcha_hold"}.get(error.code)
        code = 4 if error.code == DRIFT else 3 if error.code in (NEEDS_HUMAN, "captcha_detected") else 2
        return code, {"error": error.code, "detail": error.detail, **(cell.telemetry(outcome, 0, 0) if outcome else {})}
    finally:
        await cell.aclose()


def main() -> None:
    parser = argparse.ArgumentParser(prog="techne-browser-cell")
    parser.add_argument("action", choices=("stage", "submit", "deliver"))
    parser.add_argument("--job", type=Path, required=True)
    try:
        code, said = asyncio.run(run(parser.parse_args()))
    except CellError as error:
        code, said = 2, {"error": error.code, "detail": error.detail}
    print(json.dumps(said, sort_keys=True))
    sys.exit(code)


if __name__ == "__main__":
    main()
