"""Where the cell gets what no model may see. All of it comes from the environment of its own process:

- ``TECHNE_CAREER_PII_FILE``: the contact data, a JSON object with the keys of ``cell.PII``, mode 0600
- ``TECHNE_CAREER_STATE_KEY_FILE``: 32 bytes that encrypt what is kept between staging and sending, mode 0600
- ``TECHNE_CAREER_SIGNER``: Modulo's public key, base64 of its SubjectPublicKeyInfo (for sending only)
- ``TECHNE_CAREER_LEDGER``: the directory that remembers used signatures (for sending only)
- ``TECHNE_CAREER_STORE``: the directory that keeps artifacts between staging and sending (default: in the job directory)
- ``TECHNE_CAREER_MODULO_URL``, ``TECHNE_CAREER_MODULO_TOKEN_FILE``: where results and takeovers are reported (``modulo.py``)
- ``TECHNE_CAREER_AGENT``: a worker.toml with a model provider. Then an agent has the browser, else a script (``agent.py``)
- ``TECHNE_CAREER_OTP_SOCKET``, ``TECHNE_CHROMIUM``: optional
"""

import json
import os
import stat
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from techne.browser_cell.cell import BrowserCell, Job, Store
from techne.browser_cell.submit_lock import LOCKED, Approval, CellError, load_signer


def private(env: Mapping[str, str], name: str) -> bytes:
    if not env.get(name):
        raise CellError("not_configured", name)
    path = Path(env[name])
    try:
        if stat.S_IMODE(path.stat().st_mode) & 0o077:
            raise CellError("not_configured", f"{name}: others can read the file")
        return path.read_bytes()
    except OSError:
        raise CellError("not_configured", f"{name}: cannot be read") from None


def load_job(directory: Path, run_id: str | None = None, env: Mapping[str, str] = os.environ) -> Job:
    """``directory`` has what the career-bundle gate of Praxis has passed: career.bundle-v1.json, cv.pdf and cover_letter.pdf.
    Praxis writes the id of its run next to them, into run.json."""
    try:
        run_id = run_id or str(json.loads((directory / "run.json").read_text())["run_id"])
        bundle = json.loads((directory / "career.bundle-v1.json").read_text())
        cv, cover = (directory / "cv.pdf").read_bytes(), (directory / "cover_letter.pdf").read_bytes()
    except (OSError, ValueError, KeyError, TypeError):
        raise CellError("invalid_job", "needs run.json, career.bundle-v1.json, cv.pdf and cover_letter.pdf") from None
    return Job(run_id, bundle, json.loads(private(env, "TECHNE_CAREER_PII_FILE")), cv, cover)


def unpack_signed(given: Any, directory: Path, store: Store) -> tuple[dict[str, Any], Any]:
    """Put the job of a signed application into ``directory``, and return what was staged and the signature."""
    try:
        bundle, staged, envelope = given["bundle"], given["staged"], given["signoff"]
        run_id, cv, cover = str(staged["run_id"]), staged["cv_pdf_artifact"], staged["cover_pdf_artifact"]
    except (KeyError, TypeError):
        raise CellError(LOCKED, "needs bundle, staged and signoff", 403) from None
    (directory / "run.json").write_text(json.dumps({"run_id": run_id}))
    (directory / "career.bundle-v1.json").write_text(json.dumps(bundle))
    (directory / "cv.pdf").write_bytes(store.get(str(cv)))
    (directory / "cover_letter.pdf").write_bytes(store.get(str(cover)))
    return staged, envelope


def approval_of(envelope: Any, env: Mapping[str, str] = os.environ) -> Approval:
    if not env.get("TECHNE_CAREER_SIGNER") or not env.get("TECHNE_CAREER_LEDGER"):
        raise CellError("not_configured", "TECHNE_CAREER_SIGNER and TECHNE_CAREER_LEDGER")
    return Approval(envelope, load_signer(env["TECHNE_CAREER_SIGNER"]), Path(env["TECHNE_CAREER_LEDGER"]))


def store_of(directory: Path, env: Mapping[str, str] = os.environ) -> Store:
    return Store(Path(env["TECHNE_CAREER_STORE"]) if env.get("TECHNE_CAREER_STORE") else directory / ".praxis" / "artifacts")


def make_cell(job: Job, store: Store, env: Mapping[str, str] = os.environ, person: Any = None) -> BrowserCell:
    key = private(env, "TECHNE_CAREER_STATE_KEY_FILE")
    if len(key) != 32:
        raise CellError("not_configured", "TECHNE_CAREER_STATE_KEY_FILE needs 32 bytes")
    chromium = Path(env["TECHNE_CHROMIUM"]) if env.get("TECHNE_CHROMIUM") else None
    return BrowserCell(job, store=store, state_key=key, chromium=chromium, person=person)
