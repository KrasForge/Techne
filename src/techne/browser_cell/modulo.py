"""What the worker tells Modulo: an application is staged, one was sent, or a person has to look at the browser.

``TECHNE_CAREER_MODULO_URL`` is the address of Modulo and ``TECHNE_CAREER_MODULO_TOKEN_FILE`` has the token of this worker
(mode 0600). The message names a run and never an owner: Modulo knows who has started the run.
"""

import asyncio
import base64
import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from techne.browser_cell.cell import Store
from techne.browser_cell.config import private
from techne.browser_cell.submit_lock import STAGED_SCHEMA, CellError, canonical

TRIES = 6
FILES = {"cv": "cv_pdf_artifact", "cover-letter": "cover_pdf_artifact", "screenshot": "presubmit_screenshot_artifact",
         "form-fields": "form_fields_artifact"}


def configured(env: Mapping[str, str] = os.environ) -> bool:
    return bool(env.get("TECHNE_CAREER_MODULO_URL"))


async def tell(event: Mapping[str, Any], env: Mapping[str, str] = os.environ, *, tries: int = TRIES, pause: float = 1.0) -> None:
    base = env.get("TECHNE_CAREER_MODULO_URL", "").rstrip("/")
    parts = urlsplit(base)
    if parts.scheme != "https" and not (parts.scheme == "http" and parts.hostname in ("127.0.0.1", "localhost", "::1")):
        raise CellError("not_configured", "TECHNE_CAREER_MODULO_URL needs https, or http on this machine")
    token = private(env, "TECHNE_CAREER_MODULO_TOKEN_FILE").decode().strip()
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    said = ""
    # Modulo takes the same message twice without harm, so a lost answer is a reason to ask again.
    async with httpx.AsyncClient(timeout=60, trust_env=False) as client:
        for attempt in range(tries):
            if attempt:
                await asyncio.sleep(pause * 2 ** (attempt - 1))
            try:
                answer = await client.post(f"{base}/api/public/career/events", content=canonical(event), headers=headers)
            except httpx.TransportError as error:
                said = type(error).__name__
                continue
            if answer.is_success:
                return
            said = f"HTTP {answer.status_code}"
            if answer.status_code < 500 and answer.status_code not in (408, 425, 429):
                break
    raise CellError("modulo_unreachable" if said[:4] != "HTTP" else "modulo_refused", said)


def message(directory: Path, store: Store) -> dict[str, Any]:
    """The staged application with its files, or the receipt of a sent one, whichever the step before has made."""
    for name in ("staged_application.json", "submission_receipt.json"):
        try:
            about = json.loads((directory / name).read_text())
        except FileNotFoundError:
            continue
        except ValueError:
            raise CellError("invalid_job", name) from None
        if about.get("schema") == STAGED_SCHEMA:
            files = {key: base64.b64encode(store.get(str(about[field]))).decode() for key, field in FILES.items()}
            said = {"event": "staged", "run_id": about["run_id"], "staged": about, "files": files}
            # An agent has made it on this side, so Modulo does not know it yet.
            made = directory / "career.bundle-v1.json"
            return {**said, "bundle": json.loads(made.read_text())} if made.is_file() else said
        return {"event": "submitted", "run_id": about["run_id"], "receipt": about}
    raise CellError("invalid_job", "nothing to deliver")
