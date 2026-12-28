"""ADR-0023 across repositories: gate of Noesis, PDFs of Praxis, browser, signature, one submission, receipt.

Needs a checkout of Praxis: ``CAREER_PRAXIS=<directory>`` and ``CAREER_PRAXIS_PYTHON``. All of it runs offline.
"""

import asyncio
import base64
import hashlib
import json
import os
import re
import subprocess
from pathlib import Path

import pytest
from conftest import requires_bwrap
from cryptography.hazmat.primitives import serialization
from mock_ats import ASHBY, Ats
from techne.browser_cell import __main__ as commands
from techne.browser_cell.cell import BrowserCell, Store
from techne.browser_cell.config import load_job
from techne.browser_cell.submit_lock import Approval
from test_adr0023_browser_cell import CHROMIUM, KEY, PII, needs_browser, sign

PRAXIS = os.environ.get("CAREER_PRAXIS")
SPKI = base64.b64encode(KEY.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)).decode()


def praxis(name, given, directory):
    identity = {"name": "Alex Example", "contact": ["jobs+ab12@example.org"], "links": []}
    env = {**os.environ, "PYTHONPATH": f"{PRAXIS}/src", "PRAXIS_CAREER_IDENTITY": json.dumps(identity), "PRAXIS_CAREER_SIGNER": SPKI}
    done = subprocess.run([os.environ["CAREER_PRAXIS_PYTHON"], "-m", "praxis.career", name], input=json.dumps(given), env=env,
                          cwd=directory, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr


@requires_bwrap
@needs_browser
@pytest.mark.skipif(not PRAXIS, reason="needs CAREER_PRAXIS")
def test_from_the_gate_to_the_receipt(tmp_path):
    fixtures = Path(PRAXIS) / "tests" / "fixtures" / "career"
    bundle, receipt = (json.loads((fixtures / f"grounded.{n}.json").read_text()) for n in ("bundle", "receipt"))
    url = bundle["vacancy"]["apply_url"]
    host, path = url.removeprefix("https://").split("/", 1)

    async def run():
        async with Ats() as ats:
            form = re.sub("<fieldset>.*</fieldset>", "<label for=k8s>Years of Kubernetes? *</label><input id=k8s name=k8s required>", ASHBY, flags=re.S)
            ats.serve(host, "/" + path, form.replace("eu:document.querySelector('[name=eu]:checked').value", "k8s:k8s.value"))
            sent_ones = lambda: [json.loads(b) for _, m, p, b in ats.received if m == "POST" and "Submit" in p]  # noqa: E731
            first, second = tmp_path / "stage", tmp_path / "submit"
            first.mkdir()
            second.mkdir()
            praxis("prepare", {"run_id": "run-1", "bundle": bundle, "receipt": receipt}, first)

            def cell():
                (tmp_path / "pii").write_text(json.dumps(PII))
                (tmp_path / "pii").chmod(0o600)
                job = load_job(first, env={"TECHNE_CAREER_PII_FILE": str(tmp_path / "pii")})
                return BrowserCell(job, store=Store(tmp_path / "store"), state_key=b"k" * 32, connect=ats.connect,
                                   chromium=Path(CHROMIUM), trust=(ats.trust,))

            one = cell()
            try:
                staged = await commands.stage(one)
            finally:
                await one.aclose()
            assert staged["unresolved_human_questions"] == [], staged["unresolved_human_questions"]
            assert sent_ones() == []
            given = {"staged": staged, "signoff": sign(staged)}
            praxis("authorize", given, second)
            two = cell()
            try:
                sent = await commands.submit(two, staged, Approval(given["signoff"], KEY.public_key(), tmp_path / "ledger"))
            finally:
                await two.aclose()
            (second / "submission.json").write_text(json.dumps(sent))
            praxis("receipt", given, second)
            assert sent_ones() == [{"name": "Alex Example", "email": "jobs+ab12@example.org", "k8s": "2 years"}]
            proof = json.loads((second / "submission_receipt.json").read_text())
            assert proof["staged_sha256"] and len(proof["follow_ups"]) == 2
            assert staged["cv_pdf_artifact"].endswith(hashlib.sha256((first / "cv.pdf").read_bytes()).hexdigest())

    asyncio.run(run())
