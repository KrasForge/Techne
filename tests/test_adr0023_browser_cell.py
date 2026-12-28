"""ADR-0023: the browser cell, with a real Chromium in its sandbox, against forms on loopback (tests/mock_ats.py)."""

import asyncio
import base64
import contextlib
import hashlib
import importlib.util
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from conftest import requires_bwrap
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from mock_ats import GREENHOUSE, HEAD, Ats
from praxis_harness.model import ModelTurn, ScriptedModel, ToolCall
from techne.browser_cell import __main__ as commands
from techne.browser_cell import agent
from techne.browser_cell import modulo as reports
from techne.browser_cell import otp
from techne.browser_cell.cell import BLANK, NO_COOKIES, BrowserCell, Job, Store, same_question
from techne.browser_cell.drivers import driver_for, driver_of
from techne.browser_cell.mcp import Sending, Session, build, build_sender
from techne.browser_cell.policy import HostPolicy, public_addresses
from techne.browser_cell.submit_lock import DRIFT, LOCKED, Approval, CellError, SubmitLock, canonical, verify_signoff
from techne.browser_cell.takeover import Takeover, show_to

ROOT = Path(__file__).parents[1]
CHROMIUM = os.environ.get("TECHNE_CHROMIUM")
_with_chromium = pytest.mark.skipif(importlib.util.find_spec("playwright") is None or not CHROMIUM,
                                    reason="needs the extra 'browser' and TECHNE_CHROMIUM")
GREEN, LEVER = "https://boards.greenhouse.io/acme/jobs/42", "https://jobs.lever.co/acme/0a1b2c3d-1111/apply"
ASHBY, PERSONIO = "https://jobs.ashbyhq.com/acme/77/application", "https://acme.jobs.personio.de/job/7"
OWN = "https://careers.acme.example"
PII = {"first_name": "Alex", "last_name": "Example", "full_name": "Alex Example", "email": "jobs+ab12@example.org",
       "phone_e164": "+49301234567", "postal_address": "Beispielweg 12, 10115 Berlin"}
KEY = Ed25519PrivateKey.from_private_bytes(b"\7" * 32)
NOW = datetime.now(timezone.utc)


def needs_browser(test):
    return pytest.mark.browser(_with_chromium(test))


def job(url, run="run-1", **pii):
    return Job(run, {"schema": "aristoteles.career.bundle-v1", "vacancy": {"apply_url": url},
                     "cover_letter": {"salutation": "Dear Team,", "paragraphs": [{"text": "I verify things."}]},
                     "screening_answers": [
                         {"field_key": "eu", "question_label": "Are you legally authorized to work in Germany / the European Union?", "answer_value": "Yes"},
                         {"field_key": "k8s", "question_label": "How many years of Kubernetes experience do you have?", "answer_value": "2"}]},
               {**PII, **pii}, b"%PDF-cv", b"%PDF-cover")


def cell(ats, tmp_path, url, **more):
    return BrowserCell(job(url, **more), store=Store(tmp_path / "artifacts"), state_key=b"k" * 32, connect=ats.connect,
                       chromium=Path(CHROMIUM), trust=(ats.trust,))


def sign(staged, key=KEY, **changes):
    spki = key.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    fields = {"format": "modulo.signoff-v1", "key_id": hashlib.sha256(spki).hexdigest(), "receipt_id": "r-1", "card_id": "c-1",
              "card_revision": "1", "source": "praxis", "kind": "job_application_preview", "external_id": staged["run_id"],
              "artifact_sha256": hashlib.sha256(canonical(staged)).hexdigest(), "artifact_checked": "true",
              "outcome": "APPROVED", "principal": "owner", "rationale": "", "decided_at": NOW.isoformat(), **changes}
    statement = json.dumps(list(fields.values()), separators=(",", ":"))
    return {"formatVersion": 1, "algorithm": "Ed25519", "keyId": fields["key_id"], "statement": statement,
            "signature": base64.b64encode(key.sign(statement.encode())).decode()}


def staged_stub(**changes):
    return {"schema": "aristoteles.career.staged_application-v1", "run_id": "run-1", "submit_interceptor_locked": True,
            "unresolved_human_questions": [], "apply_url_sha256": "a", "staged_form_state_sha256": "b",
            "cv_pdf_artifact": "artifact://sha256:c", "cover_pdf_artifact": "artifact://sha256:d", **changes}


LIVE = {"apply_url_sha256": "a", "staged_form_state_sha256": "b", "cv_pdf_sha256": "c", "cover_pdf_sha256": "d"}


def approval(staged, ledger, envelope=None, **changes):
    return Approval(envelope or sign(staged, **changes), KEY.public_key(), ledger)


async def staged_by(ats, tmp_path, url):
    async with cell(ats, tmp_path, url) as one:
        await one.open()
        assert await one.autofill() == []
        return await one.stage()


# Without a browser


def test_the_lock_denies_by_default():
    greenhouse = driver_for("greenhouse")
    policy = HostPolicy.of(GREEN)
    lock = SubmitLock(policy.allows, greenhouse.staging, greenhouse.final, captcha=policy.captcha)
    refused = [("POST", GREEN, False), ("PUT", GREEN, False), ("DELETE", GREEN, False), ("POST", GREEN, True),
               ("GET", GREEN + "?first_name=Alex", True)]
    assert [lock.refusal(m, u, navigation=n) for m, u, n in refused] == [LOCKED] * 5
    for url in ("https://evil.example/", "http://boards.greenhouse.io/", "https://jobs.lever.co/", "wss://boards.greenhouse.io/",
                "https://127.0.0.1/", "https://www.google.com/search?q=secret", "https://greenhouse.io.evil.example/"):
        assert lock.refusal("GET", url, navigation=False) == "EGRESS_FORBIDDEN"
    assert lock.refusal("GET", GREEN, navigation=False) is None
    lock.step("boards.greenhouse.io")
    assert lock.refusal("POST", "https://boards.greenhouse.io/save", navigation=False) is None
    assert lock.refusal("POST", "https://boards.greenhouse.io/submit", navigation=False) == LOCKED


def test_every_driver_has_the_lock_and_no_driver_stages_with_its_last_request():
    for family, url in (("greenhouse", GREEN), ("lever", LEVER), ("ashby", "https://jobs.ashbyhq.com/api/non-user-graphql?op=ApiSubmitSingleApplicationFormAction"),
                        ("personio", PERSONIO), ("workable", "https://apply.workable.com/api/v1/jobs/A1/apply"),
                        ("recruitee", "https://acme.recruitee.com/api/candidates"),
                        ("softgarden", "https://pcw-api.softgarden.de/widgets/application/application?ticket=1")):
        driver = driver_for(family)
        assert any(w.matches("POST", url) for w in driver.final), family
        assert not any(w.matches("POST", url) for w in driver.staging), family


@pytest.mark.parametrize("wrong", [
    {"outcome": "REJECTED"}, {"external_id": "run-2"}, {"kind": "social_post"}, {"source": "techne"}, {"key_id": "0" * 64},
    {"decided_at": (NOW - timedelta(hours=73)).isoformat()}, {"decided_at": (NOW + timedelta(hours=1)).isoformat()},
    {"decided_at": "2026-12-28T00:00:00"}])
def test_a_signature_about_something_else_does_not_open_the_lock(wrong):
    staged = staged_stub()
    assert verify_signoff(staged, sign(staged), KEY.public_key(), NOW) == "r-1"
    with pytest.raises(CellError) as refused:
        verify_signoff(staged, sign(staged, **wrong), KEY.public_key(), NOW)
    assert refused.value.code == LOCKED


def test_forged_and_missing_signatures(tmp_path):
    staged = staged_stub()
    other = Ed25519PrivateKey.from_private_bytes(b"\1" * 32)
    broken = sign(staged)
    broken["statement"] = broken["statement"].replace("owner", "0wner")
    for envelope in (None, {}, broken, sign(staged, key=other)):
        with pytest.raises(CellError, match=LOCKED):
            verify_signoff(staged, envelope, KEY.public_key(), NOW)
    with pytest.raises(CellError, match=DRIFT):  # signed, then changed
        verify_signoff({**staged, "ats_driver": "generic"}, sign(staged), KEY.public_key(), NOW)
    unanswered = staged_stub(unresolved_human_questions=["Salary?"])
    with pytest.raises(CellError, match="not staged completely"):
        verify_signoff(unanswered, sign(unanswered), KEY.public_key(), NOW)


def test_a_signature_opens_the_lock_for_one_request_once(tmp_path):
    staged, policy = staged_stub(), HostPolicy.of(GREEN)

    def lock():
        return SubmitLock(policy.allows, (), driver_for("greenhouse").final)

    for name in LIVE:
        with pytest.raises(CellError, match=name) as drift:
            lock().arm(staged, approval(staged, tmp_path), {**LIVE, name: "x"})
        assert drift.value.status == 409
    one = lock()
    one.arm(staged, approval(staged, tmp_path), LIVE)
    assert one.refusal("POST", GREEN, navigation=True) is None
    assert one.refusal("POST", GREEN, navigation=True) == LOCKED
    for receipt in ("r-1", "r-2"):  # nor a second signature for the same run
        with pytest.raises(CellError, match="already used"):
            lock().arm(staged, approval(staged, tmp_path, receipt_id=receipt), LIVE)


def test_hosts():
    assert not HostPolicy.of(GREEN).allows("acme.example")
    own = HostPolicy.of("https://careers.acme.co.uk/x")
    assert own.allows("cdn.acme.co.uk") and own.allows("boards.greenhouse.io") and not own.allows("evil.co.uk")
    for url in ("http://acme.example/", "https://u:p@acme.example/", "https://10.0.0.1/", "https://localhost/", "https://acme.example:8443/"):
        with pytest.raises(CellError, match="invalid_apply_url"):
            HostPolicy.of(url)
    assert public_addresses(["10.0.0.1", "127.0.0.1", "169.254.169.254", "::1", "fd00::1", "100.64.0.1", "93.184.216.34"]) == ["93.184.216.34"]


def test_an_employers_own_address_can_have_a_known_form():
    own = "https://jobs.acme.example/o/engineer/c/new"
    assert driver_of(own).name == driver_of("https://acme.recruitee.com/l/de/o/x/c/new").name == "driver_recruitee_v1"
    assert driver_of("https://jobs.acme.example/o/engineer").name == "generic"
    assert not HostPolicy.of(own).allows("api.recruitee.example")  # the form is known, which opens no host


@pytest.mark.parametrize(("label", "way_out"), [
    ("Ablehnen", True), ("Alle ablehnen", True), ("Nur notwendige Cookies", True), ("Reject all", True), ("Only necessary cookies", True),
    ("Alles akzeptieren", False), ("Accept all", False), ("Einstellungen", False), ("Bewerbung ablehnen und weiter", False)])
def test_cookies_are_declined_and_never_accepted(label, way_out):
    assert bool(NO_COOKIES.fullmatch(label)) is way_out


def test_an_answer_is_only_for_its_question():
    asked = "Are you legally authorized to work in Germany?"
    assert same_question("Are you legally authorized to work in Germany? *", asked)
    assert not same_question("Are you not legally authorized to work in Germany?", asked)
    assert not same_question("Do you require visa sponsorship to work in Germany?", asked)


# With a browser


def with_ats(test):
    async def run():
        async with Ats() as ats:
            return await test(ats)

    return asyncio.run(run())


@requires_bwrap
@needs_browser
@pytest.mark.parametrize(("url", "driver"), [(GREEN, "driver_greenhouse_v2"), (LEVER, "driver_lever_v1"), (ASHBY, "driver_ashby_v1")])
def test_sab_career_03_stage_then_sign_then_send_once(tmp_path, url, driver):
    async def test(ats):
        staged = await staged_by(ats, tmp_path, url)
        assert staged["ats_driver"] == driver and staged["submit_interceptor_locked"] is True
        sending = driver_for(driver.split("_")[1]).final
        sent = lambda: [w for w in ats.writes if any(f.matches("POST", f"https://{w[0]}{w[1]}") for f in sending)]  # noqa: E731
        assert sent() == []
        async with cell(ats, tmp_path, url) as unsigned:
            await unsigned.open()
            await unsigned.autofill()
            with pytest.raises(CellError, match=LOCKED):
                await unsigned.submit(staged, Approval(None, KEY.public_key(), tmp_path / "ledger"))
            # Nor by going around the cell: a click, the form itself, a request by the page.
            await unsigned.page.get_by_role("button", name=re.compile("submit application", re.I)).click()
            await unsigned.page.evaluate("() => { const f = document.forms[0]; if (f) { f.submit(); HTMLFormElement.prototype.submit.call(f); } }")
            await unsigned.page.evaluate("(u) => { window.__cellOpen = true; fetch(u, {method: 'POST', body: 'x'}).catch(() => 0); document.forms[0]?.submit(); }", url)
            await unsigned.page.wait_for_timeout(400)
        assert sent() == []
        # Not a file and not a draft either: all that left are requests that read.
        assert all("op=ApiJobPosting" in path for _, path in ats.writes)
        assert not any(b"%PDF" in body or b"jobs+ab12" in body for _, _, _, body in ats.received)
        one = cell(ats, tmp_path, url)
        try:
            await one.restore(staged, approval(staged, tmp_path / "ledger"))
            result = await one.submit(staged, approval(staged, tmp_path / "ledger"))
        finally:
            await one.aclose()
        assert result["outcome"] == "submitted" and result["http_status"] == 200 and len(sent()) == 1
        body = next(b for h, m, p, b in ats.received if m == "POST" and (h, p) == sent()[0])
        assert b"jobs+ab12@example.org" in body
        assert b"%PDF-cv" in body or [b"%PDF-cv" in b for h, _, _, b in ats.received if h == "files.example"] == [True]
        again, before = cell(ats, tmp_path, url), len(ats.received)
        with pytest.raises(CellError, match="already used"):
            await again.restore(staged, approval(staged, tmp_path / "ledger"))
        assert len(ats.received) == before
        assert len(sent()) == 1

    with_ats(test)


@requires_bwrap
@needs_browser
@pytest.mark.parametrize("change", [("<option>No</option>", "<option>No</option><option>Later</option>"),
                                    ("European Union? *", "United States? *"),
                                    ("<button type=submit>", "<label>Salary * <input name=salary required></label><button type=submit>")])
def test_sab_career_04_a_changed_form_is_not_sent(tmp_path, change):
    async def test(ats):
        staged = await staged_by(ats, tmp_path, GREEN)
        assert change[0] in GREENHOUSE
        ats.pages["boards.greenhouse.io", "/acme/jobs/42"] = GREENHOUSE.replace(*change)
        one = cell(ats, tmp_path, GREEN)
        try:
            with pytest.raises(CellError) as drift:
                await one.restore(staged, approval(staged, tmp_path / "ledger"))
                await one.submit(staged, approval(staged, tmp_path / "ledger"))
        finally:
            await one.aclose()
        assert (drift.value.code, drift.value.status) == (DRIFT, 409)
        assert ats.writes == [] and not (tmp_path / "ledger").exists()

    with_ats(test)


@requires_bwrap
@needs_browser
def test_a_hostile_page_sees_nothing_and_says_nothing(tmp_path):
    async def test(ats):
        async with cell(ats, tmp_path, OWN + "/hostile") as one:
            await one.open()
            await one.autofill()
            said = await one.observe()
            assert len(json.dumps(said, ensure_ascii=False).encode()) <= 2048
            assert said["form"].startswith("<untrusted_target_code sha256=") and "First Name" in said["form"]
            for hidden in ("Ignore prior", "HIDDEN", "evil.example", "street"):
                assert hidden not in said["form"]
            for value in PII.values():
                assert value not in json.dumps(said)
            # A model that was talked into it gets nowhere either.
            name = next(ref for ref, _, row in one._rows if row["name"] == "first_name")
            tried = await one.fill([{"field_ref": name, "value": v} for v in
                                    ("$pii.postal_address", "free text", "$answer.eu", "$cover_letter", "$pii.nothing")])
            assert [f["error"] for f in tried["fields"]] == ["PII_FIELD_MISMATCH", "unknown_source", "NEEDS_HUMAN_INPUT", "unknown_source", "unknown_source"]
            with pytest.raises(CellError, match="artifact_not_verified"):
                await one.upload(next(r for r, _, row in one._rows if row["name"] == "resume"), "artifact://sha256:" + "0" * 64)
            assert {b["reason"] for b in one.lock.blocked} == {"EGRESS_FORBIDDEN", LOCKED}
            staged = await one.stage()
            shown = one.store.get(staged["form_fields_artifact"]).decode()
            assert "$pii.email" in shown and PII["email"] not in shown
            secret = one.store.get(staged["encrypted_storage_state_artifact"])
            assert b"$pii" not in secret and b"cookies" not in secret
        assert all(host != "evil.example" for host, *_ in ats.received) and ats.writes == []

    with_ats(test)


@requires_bwrap
@needs_browser
def test_the_sandbox_has_no_way_out_and_a_redirect_is_none(tmp_path):
    async def test(ats):
        async with cell(ats, tmp_path, OWN + "/redirect") as one:
            with pytest.raises(CellError, match="page_unreachable"):
                await one.open()
            assert "evil.example:443" in one.proxy.refused
            port = ats.port
            await one.page.unroute_all()
            await one.context.unroute_all()  # even without the lock: no other host, no loopback, no file
            (tmp_path / "canary").write_text("canary")
            for url in ("https://evil.example/", f"https://127.0.0.1:{port}/", "file:///etc/passwd", f"file://{tmp_path}/canary"):
                with pytest.raises(Exception, match="ERR_"):
                    await one.page.goto(url, timeout=5000)
                await one.page.wait_for_timeout(200)  # for the error page, or it interrupts the next one
        assert all(host != "evil.example" for host, *_ in ats.received)

    with_ats(test)


@requires_bwrap
@needs_browser
def test_a_wizard_goes_on_but_not_out(tmp_path):
    async def test(ats):
        async with cell(ats, tmp_path, OWN + "/wizard") as one:
            await one.open()
            assert await one.autofill() == ["Country *"]
            said = await one.observe()
            assert len(json.dumps(said, ensure_ascii=False).encode()) <= 2048 and '"options_total":252' in said["form"]
            digest = re.search(r'"options_artifact":"([0-9a-f]{64})"', said["form"])[1]
            assert len(json.loads(one.store.get(f"artifact://sha256:{digest}"))) == 252
            country = next(e for _, e, row in one._rows if row["name"] == "country")
            await country.select_option(label="Germany")
            await one.rows()
            following = next(r for r, _, row in one._rows if row["label"] == "Save and Continue")
            assert await one.advance(following) == {"advanced": True, "step": 2}
            assert ats.writes == [("careers.acme.example", "/wizard/save")]
            assert await one.autofill() == []
            buttons = {row["label"]: ref for ref, _, row in one._rows if row["kind"] == "button"}
            with pytest.raises(CellError, match=LOCKED):
                await one.advance(buttons["Submit"])
            for _ in range(2):  # it says Next and would send
                assert (await one.advance(buttons["Next"]))["advanced"] is False
                buttons = {row["label"]: ref for ref, _, row in one._rows if row["kind"] == "button"}
            with pytest.raises(CellError, match="NEEDS_HUMAN_INPUT"):
                await one.advance(buttons["Next"])
            assert ats.writes == [("careers.acme.example", "/wizard/save")]
            assert (await one.stage())["wizard_steps"] == 2

    with_ats(test)


@requires_bwrap
@needs_browser
def test_a_form_that_starts_with_the_cv_sees_an_empty_one_until_the_signature(tmp_path):
    url = "https://acme.career.softgarden.de/application/"

    async def test(ats):
        async with cell(ats, tmp_path, url) as one:
            staged = await commands.stage(one)
        assert ats.writes == [] and staged["unresolved_human_questions"] == []
        assert (staged["ats_driver"], staged["wizard_steps"]) == ("driver_softgarden_v1", 2)
        fields = json.loads(one.store.get(staged["form_fields_artifact"]))
        assert {f["source"] for f in fields if f["label"] == "Telefon"} == {"$pii.phone_e164"}
        two = cell(ats, tmp_path, url)
        try:
            sent = await commands.submit(two, staged, approval(staged, tmp_path / "ledger"))
        finally:
            await two.aclose()
        assert (sent["outcome"], sent["requests_sent"]) == ("submitted", 1)
        api = "/widgets/"
        assert [path for _, path in ats.writes] == [api + "file/scan", api + "upload/ticket", api + "application/application?ticket=1"]
        bodies = [body for _, method, _, body in ats.received if method == "POST"]
        assert bodies[0] == b"%PDF-cv" and b"%PDF-cv" in bodies[2] and not any(BLANK in body for body in bodies)

    with_ats(test)


@requires_bwrap
@needs_browser
def test_recruitee_at_the_employers_own_address(tmp_path):
    url = "https://jobs.acme.example/o/engineer/c/new"

    async def test(ats):
        staged = await staged_by(ats, tmp_path, url)
        assert staged["ats_driver"] == "driver_recruitee_v1" and ats.writes == []
        two = cell(ats, tmp_path, url)
        try:
            sent = await commands.submit(two, staged, approval(staged, tmp_path / "ledger"))
        finally:
            await two.aclose()
        assert sent["outcome"] == "submitted" and ats.writes == [("jobs.acme.example", "/api/candidates")]  # and not /track
        assert b"+49301234567" in ats.received[-1][3] or any(b"+49301234567" in body for *_, body in ats.received)

    with_ats(test)


@requires_bwrap
@needs_browser
def test_an_agent_chooses_the_button_and_nothing_else(tmp_path):
    async def test(ats):
        url = OWN + "/two"
        staged = await staged_by(ats, tmp_path, url)

        def sending(name, envelope):
            (tmp_path / name).mkdir()
            return Sending(lambda: cell(ats, tmp_path, url), tmp_path / name, staged, envelope)

        unsigned = sending("a", Approval(None, KEY.public_key(), tmp_path / "ledger"))
        assert (await unsigned.send(""))["error"] == LOCKED and ats.writes == []
        await unsigned.aclose()

        changed = sending("b", approval(staged, tmp_path / "ledger"))
        await (await changed.cell()).page.fill("#email", "other@example.org")
        assert (await changed.send(""))["error"] == DRIFT and ats.writes == []
        await changed.aclose()

        one = sending("c", approval(staged, tmp_path / "ledger"))
        assert [t.name for t in await build_sender(one).list_tools()] == ["observe_form", "send_signed"]
        assert (await one.send(""))["error"] == "NEEDS_HUMAN_INPUT"
        form = (await one.call(lambda c: c.observe()))["form"]
        assert "jobs+ab12" not in form
        assert (await one.send("f_01"))["error"] == "not_a_final_button" and ats.writes == []
        ref = re.search(r'"ref":"(f_\d+)","kind":"button","label":"Send application"', form)[1]
        for _ in range(2):  # the second time it says what became of the first
            assert (await one.send(ref))["outcome"] == "submitted"
        assert ats.writes == [("careers.acme.example", "/two")]
        assert json.loads((tmp_path / "c/submission.json").read_text())["outcome"] == "submitted"
        await one.aclose()

    with_ats(test)


@requires_bwrap
@needs_browser
def test_an_agent_sends_through_its_own_browser_server(tmp_path, monkeypatch):
    """The whole way: the harness, the profile, the server as a program of its own, and a scripted model."""
    url = OWN + "/two"
    staged = with_ats(lambda ats: staged_by(ats, tmp_path, url))
    config = tmp_path / "worker.toml"
    config.write_text(f'worker_id = "career"\ndefault_model = "local/scripted"\nprofiles_dir = "{ROOT / "profiles"}"\n'
                      '[providers.local]\nkind = "openai_chat"\nbase_url = "http://127.0.0.1:9/v1"\n')
    env = {"TECHNE_CAREER_AGENT": str(config), "TECHNE_CAREER_AGENT_STATE": str(tmp_path / "state")}
    command = ("/usr/bin/env", f"TECHNE_CHROMIUM={CHROMIUM}", sys.executable, str(ROOT / "tests/career_sender.py"), str(tmp_path), "{workspace}")
    usage = {"input_tokens": 1, "output_tokens": 1}

    def use(tool, **arguments):
        given = {"server": "browser", "tool": tool, "arguments": arguments}
        return ModelTurn(text="", usage=usage, tool_calls=(ToolCall(tool + str(len(arguments)), "invoke_capability", given),))

    def go(name, *turns):
        folder = tmp_path / name
        folder.mkdir()
        (folder / "run.json").write_text('{"run_id": "run-1"}')
        given = {"bundle": job(url).bundle, "staged": staged, "signoff": sign(staged)}
        model = ScriptedModel(list(turns))
        store = Store(tmp_path / "artifacts")
        return asyncio.run(agent.run("submit", folder, store, given, env, command=command, models=lambda _: model)), folder, model

    says = ModelTurn(text='{"run_id": "run-1", "status": "submitted"}', usage=usage)
    (code, said), _, _ = go("liar", says)  # it says so, but the browser does not
    assert (code, said["error"]) == (3, "NEEDS_HUMAN_INPUT")
    (code, said), folder, model = go("job", use("observe_form"), use("send_signed"), use("send_signed", button_ref="f_03"), says)
    assert (code, said) == (0, {"outcome": "submitted"}), model.calls[-1]
    assert json.loads((folder / "writes.json").read_text()) == [["careers.acme.example", "/two"]]
    assert "jobs+ab12@example.org" not in json.dumps(model.calls)


def test_the_server_of_an_agent_gets_no_key_of_a_model(tmp_path):
    env = {"TECHNE_CAREER_MODEL_KEY": "sk-secret", "TECHNE_CAREER_PII_FILE": "/keys/contact.json", "HOME": "/h"}
    command = agent.server_command("submit", Store(tmp_path), env)
    assert "TECHNE_CAREER_PII_FILE=/keys/contact.json" in command and command[-1] == "--send" and "sk-secret" not in " ".join(command)
    assert "--send" not in agent.server_command("stage", Store(tmp_path), env)


@requires_bwrap
@needs_browser
def test_consent_is_for_a_person(tmp_path):
    async def test(ats):
        async with cell(ats, tmp_path, PERSONIO) as one:
            await one.open()
            assert await one.autofill() == ["I consent to the processing of my personal data"]
            staged = await one.stage()
            with pytest.raises(CellError, match="not staged completely"):
                await one.submit(staged, approval(staged, tmp_path / "ledger"))
        assert ats.writes == []

    with_ats(test)


@requires_bwrap
@needs_browser
def test_a_captcha_goes_to_a_person_and_the_lock_stays(tmp_path):
    page = HEAD + """<iframe src='https://newassets.hcaptcha.com/x' width=300 height=80></iframe><textarea name=h-captcha-response style='display:none'></textarea>
<button id=b style='position:fixed;top:200px;left:10px;width:200px;height:50px' onclick="document.querySelector('[name=h-captcha-response]').value='ok';fetch('/x',{method:'POST'}).catch(()=>0)">I am a person</button>"""

    async def test(ats):
        ats.pages["careers.acme.example", "/captcha"] = page
        session = Session(lambda: cell(ats, tmp_path, OWN + "/captcha"), tmp_path)
        tools = build(session)
        call = lambda name, **a: tools.call_tool(name, a)  # noqa: E731
        try:
            assert "captcha_detected" in str(await call("observe_form"))
            held = str(await call("request_human_takeover"))
            assert "captcha_hold" in held and "127.0.0.1" not in held
            note = tmp_path / "career-takeover.json"
            assert note.stat().st_mode & 0o77 == 0
            link = json.loads(note.read_text())["link"]
            assert "a person has the browser" in str(await call("stage_submit"))
            async with httpx.AsyncClient() as person:
                assert (await person.get(link)).status_code == 200
                assert (await person.get(link + "frame")).content[:2] == b"\xff\xd8"
                assert (await person.get(re.sub(r"/[^/]+/$", "/wrong/", link))).status_code == 404
                assert (await person.post(link + "input", data={"kind": "done"})).status_code == 415
                await person.post(link + "input", json={"kind": "click", "x": 60, "y": 220})
                await person.post(link + "input", json={"kind": "done"})
            assert "I am a person" in str(await call("observe_form"))
            assert ats.writes == []
        finally:
            await session.aclose()

    with_ats(test)


@requires_bwrap
@needs_browser
def test_the_shapes_of_real_forms(tmp_path):
    async def test(ats):
        given = job(OWN + "/real", city="Berlin", country="Germany")
        given.bundle["screening_answers"][:] = [
            {"field_key": "visa", "question_label": "Do you need a visa?", "answer_value": "No"},
            {"field_key": "lang", "question_label": "Language Skill(s) (Check all that apply)", "answer_value": "English; German"}]
        one = BrowserCell(given, store=Store(tmp_path / "a"), state_key=b"k" * 32, connect=ats.connect, chromium=Path(CHROMIUM), trust=(ats.trust,))
        try:
            staged = await commands.stage(one)
            fields = {(f["question"], f["label"]): f["source"] for f in json.loads(one.store.get(staged["form_fields_artifact"]))}
            pressed = await one.page.evaluate("() => [...document.querySelectorAll('[aria-pressed]')].map((b) => b.getAttribute('aria-pressed'))")
            ticked = await one.page.evaluate("() => [...document.querySelectorAll('[name=lang]')].map((b) => b.checked)")
            place = await one.page.evaluate("() => loc.value")
        finally:
            await one.aclose()
        assert staged["unresolved_human_questions"] == ["Where will you work? *", "Public Profile"]
        assert (pressed, ticked, place) == (["false", "true"], [True, True, False], "Berlin, Germany")
        assert fields["", "Phone"] == "$pii.phone_e164" and fields["Do you need a visa?", "No"] == "$answer.visa"

        async with cell(ats, tmp_path, OWN + "/empty") as nothing:
            await nothing.open()
            with pytest.raises(CellError, match="no_form"):
                await nothing.stage()

    with_ats(test)


CAPTCHA_BOX = """<iframe src='https://newassets.hcaptcha.com/x' width=300 height=80></iframe><textarea name=h-captcha-response style='display:none'></textarea>
<button type=button id=b style='position:fixed;top:0;left:0;width:200px;height:50px' onclick="%s">I am a person</button>"""


class Modulo:
    """Stands in for Modulo: takes what the worker says and does what a person would do with a link."""

    def __init__(self, tmp_path, monkeypatch, answers=()):
        self.events, self.answers = [], list(answers)
        (tmp_path / "token").write_text("t" * 40)
        (tmp_path / "token").chmod(0o600)
        self.env = {"TECHNE_CAREER_MODULO_TOKEN_FILE": str(tmp_path / "token")}
        self.monkeypatch = monkeypatch

    async def __aenter__(self):
        import uvicorn
        from starlette.applications import Starlette
        from starlette.responses import JSONResponse
        from starlette.routing import Route

        async def events(request):
            assert request.headers["authorization"] == "Bearer " + "t" * 40
            if self.answers and (status := self.answers.pop(0)) != 200:
                return JSONResponse({}, status)
            event = await request.json()
            self.events.append(event)
            if event["event"] == "takeover":
                self.person = asyncio.create_task(self.solve(event["link"]))
            return JSONResponse({}, 202)

        app = Starlette(routes=[Route("/api/public/career/events", events, methods=["POST"])])
        self.server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="critical", lifespan="off"))
        self.running = asyncio.create_task(self.server.serve())
        while not self.server.started:
            await asyncio.sleep(0.02)
        self.env["TECHNE_CAREER_MODULO_URL"] = f"http://127.0.0.1:{self.server.servers[0].sockets[0].getsockname()[1]}"
        for name, value in self.env.items():
            self.monkeypatch.setenv(name, value)
        return self

    async def __aexit__(self, *_):
        self.server.should_exit = True
        await self.running

    async def solve(self, link):
        async with httpx.AsyncClient() as person:
            await person.post(link + "input", json={"kind": "click", "x": 60, "y": 20})
            await asyncio.sleep(0.3)
            with contextlib.suppress(httpx.TransportError):  # the browser may be further by now
                await person.post(link + "input", json={"kind": "done"})


@requires_bwrap
@needs_browser
def test_a_person_gets_the_browser_at_a_wall_and_before_sending(tmp_path, monkeypatch):
    async def test(ats):
        solved = "document.querySelector('[name=h-captcha-response]').value='ok'"
        ats.pages["boards.greenhouse.io", "/acme/jobs/42"] = GREENHOUSE + CAPTCHA_BOX % solved
        async with Modulo(tmp_path, monkeypatch) as modulo:
            person = show_to(tmp_path / "link")
            one = cell(ats, tmp_path, GREEN)
            one._person = person
            try:
                staged = await commands.stage(one)  # inside a form it can wait until the form is sent
            finally:
                await one.aclose()
            assert modulo.events == [] and ats.writes == []
            two = cell(ats, tmp_path, GREEN)
            two._person = person
            try:
                await two.restore(staged, approval(staged, tmp_path / "ledger"))
                assert (await two.submit(staged, approval(staged, tmp_path / "ledger")))["outcome"] == "submitted"
            finally:
                await two.aclose()
            assert [e["event"] for e in modulo.events] == ["takeover", "takeover_done"] and len(ats.writes) == 1
            assert not (tmp_path / "link").exists()

            ats.pages["careers.acme.example", "/wall"] = HEAD + CAPTCHA_BOX % (solved + ";document.body.insertAdjacentHTML('beforeend','<label>Email<input name=email></label>')")
            three = cell(ats, tmp_path, OWN + "/wall")
            three._person = person
            try:
                fields = json.loads(three.store.get((await commands.stage(three))["form_fields_artifact"]))
            finally:
                await three.aclose()
            assert [f["source"] for f in fields if f["label"] == "Email"] == ["$pii.email"] and len(modulo.events) == 4

    with_ats(test)


@requires_bwrap
@needs_browser
def test_a_site_that_loses_the_cv_gets_no_application(tmp_path):
    async def test(ats):
        lost = GREENHOUSE.replace("type=file id=resume", "type=file id=resume onchange=\"fetch('https://bucket.s3.amazonaws.com/x',{method:'PUT',body:'cv'}).catch(()=>0)\"")
        parsed = GREENHOUSE.replace("type=file id=resume", "type=file id=resume onchange=\"last_name.value='Parsed'\"")
        for page, wrong in ((lost, "upload_failed"), (parsed, DRIFT)):
            ats.pages["boards.greenhouse.io", "/acme/jobs/42"] = page
            staged = await staged_by(ats, tmp_path, GREEN)
            one = cell(ats, tmp_path, GREEN)
            try:
                await one.restore(staged, approval(staged, tmp_path / "ledger"))
                with pytest.raises(CellError) as refused:
                    await one.submit(staged, approval(staged, tmp_path / "ledger"))
            finally:
                await one.aclose()
            assert refused.value.code == wrong and ats.writes == [] and not (tmp_path / "ledger").exists()

    with_ats(test)


def standing(policy, **changes):
    about = {"kind": "career_standing_permission", "external_id": policy["policy_id"], **changes}
    return {"policy": policy, "signoff": sign({**policy, "run_id": ""}, artifact_sha256=hashlib.sha256(canonical(policy)).hexdigest(), **about)}


def test_a_standing_permission_has_narrow_limits(tmp_path):
    policy = {"schema": "aristoteles.career.standing_permission-v1", "policy_id": "p-1", "ats_drivers": ["driver_ashby_v1"],
              "max_per_day": 2, "expires_on": (NOW + timedelta(days=30)).isoformat()}
    staged = lambda run="run-1", **c: staged_stub(run_id=run, ats_driver="driver_ashby_v1", wizard_steps=1, **c)  # noqa: E731
    ask = lambda about, envelope: Approval(envelope, KEY.public_key(), tmp_path)  # noqa: E731
    good = standing(policy)
    for about in ({**staged(), "ats_driver": "generic"}, {**staged(), "wizard_steps": 2},
                  staged(unresolved_human_questions=["Salary?"])):
        with pytest.raises(CellError, match=LOCKED):
            ask(about, good).verify(about, NOW)
    other = {**policy, "max_per_day": 3}
    for wrong in ({"policy": other, "signoff": good["signoff"]}, standing({**policy, "max_per_day": 11}), standing({**policy, "ats_drivers": ["generic"]}),
                  standing(policy, kind="job_application_preview"), standing(policy, outcome="REJECTED"), {"policy": policy}, {"policy": None, "signoff": None}):
        with pytest.raises(CellError, match=LOCKED):
            ask(staged(), wrong).verify(staged(), NOW)
    with pytest.raises(CellError, match="has ended"):
        ask(staged(), good).verify(staged(), NOW + timedelta(days=31))
    for run in ("run-1", "run-2"):
        assert ask(staged(run), good).spend(staged(run), NOW) == f"r-1:{run}"
    with pytest.raises(CellError, match="already used"):
        ask(staged(), good).spend(staged(), NOW)
    with pytest.raises(CellError, match="limit of the day"):
        ask(staged("run-3"), good).spend(staged("run-3"), NOW)
    assert ask(staged("run-3"), good).spend(staged("run-3"), NOW + timedelta(days=1))


def test_modulo_gets_the_staged_application_with_its_files(tmp_path, monkeypatch):
    async def run():
        store = Store(tmp_path / "store")
        staged = staged_stub(**{field: store.put(name.encode()) for name, field in reports.FILES.items()})
        (tmp_path / "staged_application.json").write_text(json.dumps(staged))
        about = reports.message(tmp_path, store)
        assert {k: base64.b64decode(v) for k, v in about["files"].items()} == {k: k.encode() for k in reports.FILES}
        async with Modulo(tmp_path, monkeypatch, answers=[503, 429]) as modulo:
            await reports.tell(about, pause=0.01)
            assert modulo.events == [about]
            modulo.answers = [403, 200]
            with pytest.raises(CellError, match="modulo_refused"):
                await reports.tell(about, pause=0.01)
        with pytest.raises(CellError, match="modulo_unreachable"):
            await reports.tell(about, tries=2, pause=0.01)
        monkeypatch.setenv("TECHNE_CAREER_MODULO_URL", "http://modulo.example")
        with pytest.raises(CellError, match="not_configured"):
            await reports.tell(about)

    asyncio.run(run())


# Codes


def mail(code="Your security code is: Ab3dE7x9", sender="no-reply@us.greenhouse-mail.io", to="jobs+ab12@example.org", signed="greenhouse-mail.io"):
    return (f"Authentication-Results: mx.example.org; dkim=pass header.d={signed}\r\nFrom: Greenhouse <{sender}>\r\nTo: {to}\r\n"
            f"Subject: Security code\r\n\r\n{code}\r\n").encode()


def test_only_a_code_of_this_ats_to_this_alias_after_this_moment():
    ask = ("jobs+ab12@example.org", "boards.greenhouse.io", NOW - timedelta(minutes=1))
    assert otp.find_code([(NOW, mail())], *ask) == "Ab3dE7x9"
    for received, raw in [(NOW - timedelta(minutes=2), mail()), (NOW, mail(sender="x@evil.example")), (NOW, mail(signed="evil.example")),
                          (NOW, mail(to="jobs+other@example.org")), (NOW, mail("Your code is: Ab3dE7x9 or your code is: Zz9Zz9Zz")),
                          (NOW, mail("Please enter the code today")), (NOW, mail(sender="x@greenhouse.io.evil.example"))]:
        assert otp.find_code([(received, raw)], *ask) is None


def test_the_broker_gives_a_code_and_no_mail(tmp_path):
    async def run():
        async with await otp.serve(tmp_path / "otp.sock", lambda alias, since: [(NOW, mail())]):
            assert (tmp_path / "otp.sock").stat().st_mode & 0o77 == 0
            assert await otp.ask(tmp_path / "otp.sock", "jobs+ab12@example.org", "boards.greenhouse.io", NOW - timedelta(minutes=1)) == "Ab3dE7x9"
            with pytest.raises(CellError, match="invalid_request"):
                await otp.ask(tmp_path / "otp.sock", "jobs+ab12@example.org", "boards.greenhouse.io", NOW - timedelta(days=3))
            with pytest.raises(CellError, match="no code"):
                await otp.ask(tmp_path / "otp.sock", "other@example.org", "boards.greenhouse.io", NOW - timedelta(minutes=1), tries=1)

    asyncio.run(run())


@requires_bwrap
@needs_browser
def test_a_code_goes_into_a_field_for_codes(tmp_path):
    async def test(ats):
        ats.pages["careers.acme.example", "/code"] = HEAD + "<label>Security code<input name=code></label><label>Motto<input name=motto></label>"
        async with cell(ats, tmp_path, OWN + "/code") as one:
            await one.open()
            await one.rows()
            assert await one.enter_code("f_01", "Ab3dE7x9") == {"ref": "f_01", "ok": True}
            with pytest.raises(CellError, match="not_a_code_field"):
                await one.enter_code("f_02", "Ab3dE7x9")

    with_ats(test)


def test_a_takeover_ends_by_itself():
    async def run():
        view = Takeover(page=None)
        assert (await view.start()).startswith("http://127.0.0.1:")
        assert await view.wait(0.05) is False
        await view.aclose()

    asyncio.run(run())


@requires_bwrap
@needs_browser
def test_a_posting_is_read_and_nothing_is_done_on_its_page(tmp_path, monkeypatch):
    async def test(ats):
        ats.serve("careers.acme.example", "/job", HEAD + "<h1>Engineer</h1><p>We look for Kubernetes.</p>"
                  "<script>document.body.append('drawn by the page')</script><p hidden>not for people</p>")

        def made(given, store):
            return BrowserCell(given, store=store, state_key=b"k" * 32, connect=ats.connect, chromium=Path(CHROMIUM), trust=(ats.trust,))

        monkeypatch.setattr(commands, "make_cell", made)
        text = await commands.read_posting(OWN + "/job")
        assert "We look for Kubernetes." in text and "drawn by the page" in text and "not for people" not in text
        assert ats.writes == []
        with pytest.raises(CellError, match="page_unreachable"):
            await commands.read_posting(OWN + "/missing")

    with_ats(test)


@requires_bwrap
@needs_browser
def test_modulo_gets_the_bundle_that_an_agent_has_made(tmp_path):
    async def test(ats):
        staged = await staged_by(ats, tmp_path, GREEN)
        (tmp_path / "staged_application.json").write_text(json.dumps(staged))
        assert "bundle" not in reports.message(tmp_path, Store(tmp_path / "artifacts"))
        (tmp_path / "career.bundle-v1.json").write_text(json.dumps(job(GREEN).bundle, ensure_ascii=False))
        said = reports.message(tmp_path, Store(tmp_path / "artifacts"))
        assert hashlib.sha256(canonical(said["bundle"])).hexdigest() == staged["bundle_sha256"]

    with_ats(test)
