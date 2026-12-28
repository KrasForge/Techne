"""For Praxis: ``python -m techne.browser_cell tailor|stage|submit|deliver --job DIR``.

``tailor`` reads ``{"run_id", "vacancy"}``; an agent chooses what goes into the CV and the letter, and writes them (``tailor.py``).
``stage`` fills in what is known without a model and writes ``staged_application.json``. Questions that stay open are in
it, and Modulo lets nobody sign it then. ``submit`` reads that file, the bundle and the signature of a person as JSON
``{"bundle", "staged", "signoff"}`` and writes ``submission.json``. ``deliver`` hands the result of either to Modulo.
With ``TECHNE_CAREER_AGENT`` an agent does the first two in the same browser, behind the same lock.
Exit code 3: a person has to do something; 4: the form is no longer what was signed.
"""

import argparse
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

from techne.browser_cell import agent, modulo, tailor
from techne.browser_cell.cell import NEEDS_HUMAN, BrowserCell, Job, Store
from techne.browser_cell.config import approval_of, load_job, make_cell, store_of, unpack_signed
from techne.browser_cell.submit_lock import DRIFT, Approval, CellError
from techne.browser_cell.takeover import show_to


async def stage(cell: BrowserCell) -> dict[str, Any]:
    await cell.start()
    await cell.open()
    await cell.fill_known_steps()
    return await cell.stage()


async def submit(cell: BrowserCell, staged: dict[str, Any], approval: Approval) -> dict[str, Any]:
    await cell.restore(staged, approval)
    return await cell.submit(staged, approval)


async def read_posting(url: str) -> str:
    """The text of a posting that the owner has saved as an address only, read in the same fenced browser."""
    blank = {"schema": "aristoteles.career.bundle-v1", "vacancy": {"apply_url": url}, "screening_answers": []}
    with tempfile.TemporaryDirectory(prefix="posting-") as name:
        cell = make_cell(Job("posting", blank, {}, b"%PDF-", b"%PDF-"), Store(Path(name)))
        try:
            await cell.start()
            return await cell.read_page()
        finally:
            await cell.aclose()


async def run(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    store = store_of(args.job)
    if args.action == "deliver":
        about = modulo.message(args.job, store)
        await modulo.tell(about)
        said = {"event": about["event"], "run_id": about["run_id"], "delivered": True}
        (args.job / "delivered.json").write_text(json.dumps(said, sort_keys=True))
        return 0, said
    if args.action == "tailor":
        job = args.job.resolve()

        async def choose(vacancy_id: str) -> None:
            await agent.drive_agent("tailor", job, store, {"vacancy_id": vacancy_id}, os.environ)

        try:
            wanted = json.load(sys.stdin)
        except ValueError:
            wanted = None
        return await tailor.run(job, wanted, choose, read=read_posting)
    staged: dict[str, Any] = {}
    envelope: Any = None
    if args.action == "submit":
        try:
            given = json.load(sys.stdin)
        except ValueError:
            given = None
        staged, envelope = unpack_signed(given, args.job, store)
    if os.environ.get("TECHNE_CAREER_AGENT"):
        return await agent.run(args.action, args.job, store, given if args.action == "submit" else None)
    cell = make_cell(load_job(args.job), store, person=show_to(args.job / "career-takeover.json"))
    try:
        if args.action == "stage":
            staged = await stage(cell)
            (args.job / "staged_application.json").write_text(json.dumps(staged, indent=2, sort_keys=True))
            fields = json.loads(cell.store.get(staged["form_fields_artifact"]))
            open_ones = len(staged["unresolved_human_questions"])
            return 0, cell.telemetry("staged", len(fields), open_ones)
        sent = await submit(cell, staged, approval_of(envelope))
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
    parser.add_argument("action", choices=("tailor", "stage", "submit", "deliver"))
    parser.add_argument("--job", type=Path, required=True)
    try:
        code, said = asyncio.run(run(parser.parse_args()))
    except CellError as error:
        code, said = 2, {"error": error.code, "detail": error.detail}
    print(json.dumps(said, sort_keys=True))
    sys.exit(code)


if __name__ == "__main__":
    main()
