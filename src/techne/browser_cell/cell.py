"""One application in one browser: fill it in, stage it, and later send exactly what was signed.

A model that uses this never types. It says which source goes into which field: ``$pii.email`` from the vault,
``$answer.<field_key>`` or ``$cover_letter`` from the verified bundle. So nothing it was talked into can end up in a form,
and nothing personal passes through it.
"""

import asyncio
import json
import os
import re
import shutil
import tempfile
import unicodedata
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from praxis_harness.egress import PROXY_URL, Connect, EgressProxy
from praxis_harness.scrub import SecretScrubber

from techne.browser_cell import lens
from techne.browser_cell.confine import launcher
from techne.browser_cell.drivers import driver_of
from techne.browser_cell.policy import HostPolicy, connect_public, family_of
from techne.browser_cell.submit_lock import DRIFT, LOCKED, PAGE_LOCK, STAGED_SCHEMA, Approval, CellError, SubmitLock, canonical

NEEDS_HUMAN = "NEEDS_HUMAN_INPUT"
MOST_STEPS = 12
STEP_RETRIES = 3
SETTLE_MS = 8000
SUBMIT_MS = 30000
#: What each piece of contact data may be put into. A page that asks for a street in its cover letter gets none.
PII: dict[str, str] = {
    "first_name": r"first|given|vorname|preferred|rufname", "last_name": r"last|family|surname|nachname",
    "full_name": r"\bname|full.?name|vor- und nachname", "email": r"e-?mail", "phone_e164": r"phone|tel|mobil|handy",
    "city": r"city|location|stadt|\bort\b|wohnort|where", "country": r"country|land\b", "postal_address": r"address|adresse|anschrift",
    "linkedin_url": r"linked ?in", "github_url": r"git ?hub", "website_url": r"website|portfolio|other|url|blog",
}
NEXT = re.compile(r"\b(?:next|continue|weiter|nächste[rn]? schritt|save (?:and|&) continue|speichern und weiter)\b", re.I)
FINAL = re.compile(r"submit|send|apply|finish|complete|absenden|senden|einreichen|abschicken|bewerben", re.I)
#: Where sites keep files. An upload to one that is not in the driver would be lost without a word.
STORAGE = re.compile(r"amazonaws\.com|googleapis\.com|blob\.core\.windows\.net|r2\.cloudflarestorage\.com|upload", re.I)
#: The button of a posting that leads to its form. "Apply with ..." goes to somebody else.
OPENER = re.compile(r"(?:apply|bewerben|jetzt bewerben|hier bewerben)(?: now| here| for (?:this|the) (?:job|position|role))?!?", re.I)
#: Fields that say what they want, on sites that name them with a random number.
LABELS = ((r"(?:legal |full )*name", "$pii.full_name"), (r"first name|given name|vorname", "$pii.first_name"),
          (r"last name|family name|surname|nachname", "$pii.last_name"), (r"e-?mail(?: address|-adresse)?", "$pii.email"),
          (r"(?:vor- und nachname|vollständiger name)", "$pii.full_name"),
          (r"(?:mobile |cell )?(?:phone|telefon|mobil|handy)(?: ?number|nummer)?", "$pii.phone_e164"),
          (r"linked ?in(?: profile| url| profile url)?", "$pii.linkedin_url"), (r"git ?hub (?:profile|url|profile url)", "$pii.github_url"),
          (r"(?:current )?(?:location|city)|stadt|wohnort|ort", "$pii.city"),
          (r"cover letter|anschreiben|motivationsschreiben", "$cover_letter"))
#: The same for files.
FILE_LABELS = ((re.compile(r"\b(?:cover letter|anschreiben|motivationsschreiben)\b", re.I), "cover"),
               (re.compile(r"\b(?:lebenslauf|cv|resume|curriculum vitae)\b", re.I), "cv"))
#: Buttons that hand the application to somebody else.
ELSEWHERE = re.compile(r"\bwith\b|\bmit\b|\bvia\b", re.I)
#: What a cookie banner calls its way out without optional cookies. It covers the form until something is chosen.
NO_COOKIES = re.compile(r"(?:alle(?:s)? )?ablehnen|nur (?:technisch |unbedingt )?(?:notwendige|erforderliche)(?: cookies)?(?: akzeptieren| zulassen)?"
                        r"|(?:reject|decline|deny)(?: all)?(?: cookies)?|(?:only |use |accept )*(?:strictly )?necessary(?: cookies)?(?: only)?", re.I)
#: Stands in for a file that a page wants to see before a signature. It says nothing about anybody.
BLANK = (b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
         b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 595 842]>>endobj\ntrailer<</Root 1 0 R>>\n%%EOF\n")
FILENAMES = {"cv": "cv.pdf", "cover": "cover_letter.pdf"}
CAPTCHA_S = 10  # some boxes solve themselves in this time
DONE = re.compile(r"thank you|thanks for|application (?:has been |was )?(?:submitted|received|sent)|vielen dank|bewerbung (?:ist )?"
                  r"(?:wurde )?(?:eingegangen|erhalten|gesendet|übermittelt)", re.I)


@dataclass(frozen=True)
class Job:
    run_id: str
    bundle: Mapping[str, Any]
    pii: Mapping[str, str] = field(repr=False)
    cv: bytes = field(repr=False)
    cover: bytes = field(repr=False)

    def __post_init__(self) -> None:
        if self.bundle.get("schema") != "aristoteles.career.bundle-v1" or not re.fullmatch(r"[A-Za-z0-9][\w.:-]{0,127}", self.run_id):
            raise CellError("invalid_job")
        if set(self.pii) - set(PII) or not all(isinstance(v, str) and v for v in self.pii.values()):
            raise CellError("invalid_pii_template")
        if not all(raw.startswith(b"%PDF-") for raw in (self.cv, self.cover)):
            raise CellError("invalid_document")

    @property
    def apply_url(self) -> str:
        return str(self.bundle["vacancy"]["apply_url"])

    @property
    def files(self) -> dict[str, bytes]:
        return {"cv": self.cv, "cover": self.cover}

    @property
    def answers(self) -> dict[str, Mapping[str, Any]]:
        return {str(a["field_key"]): a for a in self.bundle["screening_answers"]}

    @property
    def letter(self) -> str:
        letter = self.bundle["cover_letter"]
        return "\n\n".join([letter["salutation"], *(p["text"] for p in letter["paragraphs"])])


class Store:
    """``.praxis/artifacts/<sha256>``: contents by digest, readable for their owner only."""

    def __init__(self, directory: Path):
        self.directory = directory

    def put(self, raw: bytes) -> str:
        digest = sha256(raw).hexdigest()
        self.directory.mkdir(parents=True, exist_ok=True)
        path = self.directory / digest
        if not path.exists():
            with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as out:
                out.write(raw)
        return f"artifact://sha256:{digest}"

    def get(self, uri: str) -> bytes:
        digest = uri.removeprefix("artifact://sha256:")
        if not re.fullmatch("[0-9a-f]{64}", digest):
            raise CellError("invalid_artifact")
        try:
            raw = (self.directory / digest).read_bytes()
        except OSError:
            raise CellError("artifact_not_found") from None
        if sha256(raw).hexdigest() != digest:
            raise CellError(DRIFT, "an artifact was changed", 409)
        return raw


def _words(text: str) -> set[str]:
    plain = unicodedata.normalize("NFKC", text).lower()
    return set(re.findall(r"[^\W_]+", plain)) - {"the", "a", "an", "you", "your", "are", "is", "do", "to", "in", "of", "der", "die", "das"}


def same_question(asked: str, answered: str) -> bool:
    """Whether a field asks what an answer is for. "Yes" to the wrong question is worse than no answer."""
    one, two = _words(asked), _words(answered)
    negation = {"not", "without", "no", "nicht", "ohne", "kein", "keine"}
    return bool(one and two) and len(one & two) / len(one | two) >= 0.6 and one & negation == two & negation


class BrowserCell:
    def __init__(self, job: Job, *, store: Store, state_key: bytes, connect: Connect = connect_public,
                 chromium: Path | None = None, trust: tuple[str, ...] = (),
                 person: "Callable[[BrowserCell, Callable[[], bool]], Awaitable[None]] | None" = None):
        self.job, self.store = job, store
        self.policy = HostPolicy.of(job.apply_url)
        self.driver = driver_of(job.apply_url)
        self.lock = SubmitLock(self.policy.allows, self.driver.staging, self.driver.final, captcha=self.policy.captcha,
                               uploads=self.driver.uploads)
        self.scrubber = SecretScrubber(job.pii.values())
        self._cipher = AESGCM(state_key)
        self._connect, self._chromium, self._trust = connect, chromium, trust
        self._person = person  # shows the browser to a person until they are done, or until the second argument says so
        self.proxy = EgressProxy(lambda host: self.policy.allows(host) or host in self.lock.storage, connect=connect)
        self._handles = 0  # uploads whose answer will name another host
        self.plan: list[list[dict[str, str]]] = [[]]  # for each step what was put where
        self._steps: list[list[dict[str, Any]]] = []  # the finished steps, as they were
        self._rows: list[tuple[str, Any, dict[str, Any]]] = []
        self._retries = 0
        self._ready: list[dict[str, Any]] | None = None  # the form as it was when the site had the files
        self._directory: Path | None = None
        self._playwright: Any = None
        self._browser: Any = None
        self.context: Any = None
        self.page: Any = None

    # Start and stop

    async def __aenter__(self) -> "BrowserCell":
        try:
            await self.start()
        except BaseException:
            await self.aclose()
            raise
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    async def start(self, storage: Any = None) -> None:
        from playwright.async_api import async_playwright

        self._directory = Path(tempfile.mkdtemp(prefix="cell-"))
        self._playwright = await async_playwright().start()
        chromium = self._chromium or Path(self._playwright.chromium.executable_path)
        program = launcher(self._directory, chromium, await self.proxy.start())
        arguments = ["--disable-quic", "--force-webrtc-ip-handling-policy=disable_non_proxied_udp", "--no-pings",
                     "--proxy-bypass-list=<-loopback>"]
        if self._trust:
            arguments.append(f"--ignore-certificate-errors-spki-list={','.join(self._trust)}")
        self._browser = await self._playwright.chromium.launch(
            executable_path=str(program), proxy={"server": PROXY_URL}, chromium_sandbox=True, args=arguments,
            env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"})
        self.context = await self._browser.new_context(
            storage_state=storage, service_workers="block", accept_downloads=False, locale="en-US",
            viewport={"width": 1280, "height": 900})
        await self.context.route("**/*", self._route)
        await self.context.route_web_socket("**/*", lambda socket: socket.close())
        await self.context.add_init_script(PAGE_LOCK)
        self.page = await self.context.new_page()
        # Registered after the page of the cell exists, or it would be closed as a popup of itself.
        self.context.on("page", lambda popup: asyncio.ensure_future(popup.close()))

    async def aclose(self) -> None:
        self.lock.close()
        for closing in (self._browser and self._browser.close, self._playwright and self._playwright.stop, self.proxy.aclose):
            if closing:
                with suppress(Exception):
                    await asyncio.wait_for(closing(), 5)
        if self._directory is not None:
            shutil.rmtree(self._directory, ignore_errors=True)
        self._browser = self._playwright = self._directory = None

    async def _route(self, route: Any) -> None:
        request = route.request
        reason = self.lock.refusal(request.method, request.url, navigation=request.is_navigation_request())
        for _ in range(50):  # the page may be faster than the reading of the answer that names this host
            if reason != "EGRESS_FORBIDDEN" or request.method != "POST" or not self._handles:
                break
            await asyncio.sleep(0.1)
            reason = self.lock.refusal(request.method, request.url, navigation=request.is_navigation_request())
        with suppress(Exception):  # the page may be gone by now
            if reason is None:
                await route.continue_()
            else:
                self.lock.record(request.method, request.url, reason)
                await route.abort("blockedbyclient")

    async def _settle(self) -> None:
        with suppress(Exception):
            await self.page.wait_for_load_state("networkidle", timeout=SETTLE_MS)

    async def read_page(self) -> str:
        """What a visitor reads at the address, without filling in or clicking anything."""
        self.lock.open_page(True)
        try:
            answer = await self.page.goto(self.job.apply_url, wait_until="domcontentloaded", timeout=SUBMIT_MS)
            await self._settle()
            if answer is None or not answer.ok:
                raise CellError("page_unreachable", str(answer.status if answer else ""))
            return str(await self.page.evaluate("document.body.innerText"))
        except CellError:
            raise
        except Exception as error:
            raise CellError("page_unreachable", type(error).__name__) from None
        finally:
            self.lock.open_page(False)

    async def open(self) -> None:
        self.lock.open_page(True)
        try:
            answer = await self.page.goto(self.job.apply_url, wait_until="domcontentloaded", timeout=SUBMIT_MS)
            await self._settle()
        except Exception as error:
            raise CellError("page_unreachable", type(error).__name__) from None
        finally:
            self.lock.open_page(False)
        if answer is None or not answer.ok:
            if not await self.captcha():  # a wall answers with 403 and still has to be shown
                raise CellError("page_unreachable", str(answer.status if answer else ""))
        if not await self._form() and self._person is not None and await self._captcha_stays():
            await self._ask_at_the_wall()
        if not await self._form():
            openers = [(e, r) for _, e, r in self._rows if r["kind"] == "button" and OPENER.fullmatch(r["label"].strip())]
            if openers:
                self.lock.open_page(True)  # nothing is filled in yet
                try:
                    await openers[0][0].click(timeout=5000)
                    await self._form()
                    await self._settle()
                except Exception as error:
                    raise CellError("page_unreachable", type(error).__name__) from None
                finally:
                    self.lock.open_page(False)
        await self._decline_cookies()

    async def _decline_cookies(self) -> None:
        for _, element, row in await self.rows():
            if row["kind"] == "button" and NO_COOKIES.fullmatch(row["label"].strip()):
                with suppress(Exception):  # a banner that stays is no reason to stop
                    if await element.evaluate("(e) => { for (let n = 0; e && n < 8; n++, e = e.parentElement || e.getRootNode().host) if (/cookie/i.test(e.innerText || '')) return true; return false; }"):
                        await element.click(timeout=3000)
                        await self.page.wait_for_timeout(300)
                        return

    async def _form(self, seconds: float = 6) -> bool:
        """Whether there is something to fill in. Many sites draw their form after the page has loaded."""
        for _ in range(int(seconds * 4)):
            if any(r["kind"] in ("text", "textarea", "file") for _, _, r in await self.rows()):
                return True
            if await self.captcha() or any(r["kind"] == "button" and OPENER.fullmatch(r["label"].strip()) for _, _, r in self._rows):
                return False
            await asyncio.sleep(0.25)
        return False

    async def _captcha_stays(self) -> bool:
        for _ in range(CAPTCHA_S * 2):
            if not await self.captcha():
                return False
            await asyncio.sleep(0.5)
        return True

    async def _ask_at_the_wall(self) -> None:
        self.lock.wall(True)
        try:
            await self._ask(lambda: False)
            await self._settle()
        finally:
            self.lock.wall(False)
        if await self.captcha():
            raise CellError("captcha_detected", "it is still there", 409)

    async def _ask(self, settled: Callable[[], bool]) -> None:
        """Hand the browser to a person. A captcha inside the form can wait until the form is sent: its answer soon expires."""
        if self._person is None:
            raise CellError("captcha_detected", "use request_human_takeover", 409)
        await self._person(self, settled)

    # Reading

    async def rows(self) -> list[tuple[str, Any, dict[str, Any]]]:
        """(ref, element, what is known) of each control, numbered in the order of the page."""
        found: list[tuple[str, Any, dict[str, Any]]] = []
        seen: dict[str, int] = {}
        for frame in self.page.frames:
            if frame != self.page.main_frame and (not self.policy.allows(urlsplit(frame.url).hostname or "") or self.policy.captcha(frame.url) is not None):
                continue
            try:
                rows = await frame.evaluate(lens.WALKER)
                elements = await frame.evaluate_handle("() => window.__cellRows")
            except Exception as error:  # a frame that went away
                if re.search(r"(?:Syntax|Type|Reference)Error", str(error)):
                    raise  # but not a mistake in the walker, which would make every form look empty
                continue
            for index, row in enumerate(rows[: lens.MAX_FIELDS - len(found)]):
                name = row["name"] or ("" if re.search(r"[:«»]|\d{3}", row["id"]) else row["id"])
                key = "|".join([row["kind"], name, " ".join(sorted(_words(f"{row['group']} {row['label']}")))])[:300]
                seen[key] = seen.get(key, 0) + 1
                row["key"] = f"{key}|{seen[key]}"
                if row["type"] == "tel" and len(_digits(row["value"])) <= 3:
                    row["value"] = ""  # the code of a country, which the site has put there, is no number
                found.append((f"f_{len(found) + 1:02d}", (await elements.get_property(str(index))).as_element(), row))
        self._rows = found
        return found

    async def observe(self, page: int = 1) -> dict[str, Any]:
        views = []
        for ref, _, row in await self.rows():
            view = lens.describe(ref, row, self.scrubber)
            if "options_total" in view:  # a list of 250 countries is for a file, not for a prompt
                view["options_artifact"] = self.store.put(canonical([lens.clean(o, self.scrubber) for o in row["options"]]))[18:]
            views.append(view)
        if await self.captcha():
            raise CellError("captcha_detected", "use request_human_takeover", 409)
        return lens.fence(views, page) if views else {"page": 1, "pages": 1, "form": ""}

    async def captcha(self) -> bool:
        for frame in self.page.frames:
            with suppress(Exception):
                if await frame.evaluate(lens.CAPTCHA):
                    return True
        return False

    def _find(self, ref: str) -> tuple[Any, dict[str, Any]]:
        found = next(((element, row) for name, element, row in self._rows if name == ref), None)
        if found is None:
            raise CellError("unknown_field", f"{str(ref)[:20]}: call observe_form first")
        return found

    # Filling in

    def _value(self, source: str, row: dict[str, Any]) -> str:
        """What a source stands for, if it may be put into this field."""
        asks = f"{row['label']} {row['group']} {row['name']}"
        if source.startswith("$pii."):
            key = source[5:]
            if key not in PII:
                raise CellError("unknown_source", source[:60])
            if not re.search(PII[key], asks, re.I) or row["kind"] in ("textarea", "file", "button"):
                raise CellError("PII_FIELD_MISMATCH", f"{key} does not belong into this field")
            if key not in self.job.pii:
                raise CellError(NEEDS_HUMAN, f"the vault template has no {key}")
            return self.job.pii[key]
        if source == "$cover_letter":
            if row["kind"] != "textarea":
                raise CellError("unknown_source", "a cover letter needs a text area")
            return self.job.letter
        answer = self.job.answers.get(source.removeprefix("$answer.")) if source.startswith("$answer.") else None
        if answer is None:
            raise CellError("unknown_source", "expected $pii.<key>, $answer.<field_key> or $cover_letter")
        if not same_question(_question(row), str(answer["question_label"])):
            raise CellError(NEEDS_HUMAN, "the answer is for another question")
        value = str(answer["answer_value"])
        if _is_option(row):
            given = [value] if row["kind"] == "radio" else re.split(r"[;\n]", value)
            if row["label"].strip().lower() not in [v.strip().lower() for v in given]:
                raise CellError(NEEDS_HUMAN, "this is not the option of the answer")
        elif row["kind"] == "checkbox" and value.strip().lower() not in ("yes", "ja"):
            raise CellError(NEEDS_HUMAN, "the answer is not yes")
        return value

    async def fill(self, fields: list[dict[str, str]]) -> dict[str, Any]:
        """Each entry is {"field_ref", "value"}, where value names a source."""
        results = []
        for entry in fields[:64]:
            ref, source = str(entry.get("field_ref")), str(entry.get("value"))
            try:
                element, row = self._find(ref)
                await self._put(element, row, self._value(source, row))
                self._note(row, source)
                results.append({"ref": ref, "ok": True})
            except CellError as error:
                results.append({"ref": ref, "ok": False, "error": error.code, "detail": error.detail})
        return {"fields": results}

    def _note(self, row: dict[str, Any], source: str) -> None:
        self.plan[-1] = [p for p in self.plan[-1] if p["key"] != row["key"]] + [{"key": row["key"], "source": source}]

    async def _put(self, element: Any, row: dict[str, Any], value: str) -> None:
        kind = row["kind"]
        try:
            if kind == "select":
                match = [o for o in row["options"] if o.strip().lower() == value.strip().lower()]
                if len(match) != 1:
                    raise CellError(NEEDS_HUMAN, "no option says exactly this")
                await element.select_option(label=match[0], timeout=5000)
            elif kind in ("checkbox", "radio"):
                if row["type"] in ("radio", "checkbox"):
                    await element.check(timeout=5000, force=True)
                elif not row["value"]:  # drawn by the site; a second click would take it back
                    await element.click(timeout=5000)
            elif kind in ("combobox", "text") and value == self.job.pii.get("city") and await self._choose_place(element, value):
                return
            elif kind == "combobox":
                await element.click(timeout=5000)
                await element.type(value, timeout=10000)
                frame = await element.owner_frame()
                option = frame.get_by_role("option", name=value, exact=True)
                await option.first.wait_for(timeout=5000)
                await option.first.click(timeout=5000)
                return
            elif kind in ("text", "textarea"):
                await element.fill(value, timeout=5000)
                left = await element.input_value()
                if _digits(left) != _digits(value) if row["type"] == "tel" else left.replace("\r\n", "\n") != value:
                    raise CellError("not_accepted", "the page changed what was filled in")
            else:
                raise CellError("not_a_field")
        except CellError:
            raise
        except Exception as error:
            raise CellError("not_accepted", type(error).__name__) from None

    async def _choose_place(self, element: Any, city: str) -> bool:
        """Some sites take a place only from their own list. Whoever signs sees which one it was."""
        await element.fill("", timeout=5000)
        await element.type(city, timeout=5000)  # some lists open for keys only
        frame = await element.owner_frame()
        options = frame.locator("[role=option]:visible, .dropdown-results:visible > *")
        with suppress(Exception):
            await options.first.wait_for(timeout=4000)
        found = [(n, text.strip()) for n, text in enumerate(await options.all_inner_texts()) if text.strip().lower().startswith(city.lower())]
        country = self.job.pii.get("country", "").lower()
        best = [n for n, text in found if country and country in text.lower()] or [n for n, _ in found]
        if not best:
            return False
        await options.nth(best[0]).click(timeout=5000)
        return True

    async def upload(self, ref: str, artifact: str) -> dict[str, Any]:
        """``artifact`` is cv or cover, or the digest of one of them. No other file can be attached.

        This only plans it. Many sites send a file as soon as the page has it, so the page gets it after the signature."""
        _, row = self._find(ref)
        named = {f"artifact://sha256:{sha256(raw).hexdigest()}": name for name, raw in self.job.files.items()}
        name = named.get(artifact, artifact)
        if name not in self.job.files:
            raise CellError("artifact_not_verified", "only cv.pdf and cover_letter.pdf of this application")
        if row["kind"] != "file":
            raise CellError("not_a_file_field")
        self._note(row, name)
        return {"ref": ref, "ok": True}

    async def _attach(self) -> None:
        """Give the page the planned files and wait until the site has them. Needs an accepted signature."""
        planned = [p for p in self.plan[-1] if p["source"] in self.job.files]
        if not planned:
            return
        before = {row["key"]: row["value"] for _, _, row in await self.rows() if row["kind"] not in ("file", "button")}
        refused, answers, waiting = len(self.lock.blocked), [], set()

        def left(request: Any) -> None:
            if request.method not in ("GET", "HEAD", "OPTIONS") and (
                    urlsplit(request.url).hostname in self.lock.storage or any(w.matches(request.method, request.url) for w in self.driver.uploads)):
                waiting.add(request)

        async def named(response: Any) -> None:
            try:
                self.lock.storage |= _hosts(await response.json())
            except Exception:  # then the file is refused, and the upload fails below
                pass
            finally:
                self._handles -= 1

        reading: set[Any] = set()

        def answered(response: Any) -> None:
            method, url = response.request.method, response.request.url
            if response.request in waiting:
                answers.append(response.status)
            if self.driver.handle is not None and self.driver.handle.matches(method, url):
                self._handles += 1
                reading.add(asyncio.ensure_future(named(response)))

        self.page.on("request", left)
        self.page.on("response", answered)
        for event in ("requestfinished", "requestfailed"):
            self.page.on(event, waiting.discard)
        for entry in planned:
            element, _ = next(((e, r) for _, e, r in await self.rows() if r["key"] == entry["key"]), (None, None))
            if element is None:
                raise CellError(DRIFT, "a file field of the form is gone", 409)
            try:
                await element.set_input_files({"name": FILENAMES[entry["source"]], "mimeType": "application/pdf",
                                               "buffer": self.job.files[entry["source"]]}, timeout=10000)
            except Exception as error:
                raise CellError("not_accepted", type(error).__name__) from None
            quiet = 0
            for _ in range(SUBMIT_MS // 100):
                await asyncio.sleep(0.1)
                quiet = 0 if waiting else quiet + 1
                if quiet >= 8:
                    break
            else:
                raise CellError("upload_failed", "the site does not finish taking the file")
        lost = [b for b in self.lock.blocked[refused:] if b["method"] not in ("GET", "HEAD", "OPTIONS") and STORAGE.search(b["host"])]
        if lost or any(not 200 <= status < 400 for status in answers):
            raise CellError("upload_failed", lost[0]["host"] if lost else "the site refused the file")
        # Some sites read a CV and fill in the form from it. That is not what was signed.
        now = {row["key"]: row["value"] for _, _, row in await self.rows() if row["kind"] not in ("file", "button")}
        if now != before:
            raise CellError(DRIFT, "the site changed the form after it got the files", 409)

    async def enter_code(self, ref: str, code: str) -> dict[str, Any]:
        """A code from a mail goes into a field that asks for one, and nowhere else."""
        element, row = self._find(ref)
        if row["kind"] != "text" or not re.search(r"\bcode\b|otp|verif|bestätigung", f"{row['label']} {row['name']}", re.I):
            raise CellError("not_a_code_field")
        await self._put(element, row, code)
        return {"ref": ref, "ok": True}

    async def autofill(self) -> list[str]:
        """Everything that the driver and the bundle settle without a model. Returns what is required and still open."""
        for ref, element, row in await self.rows():
            if row["kind"] == "button" or row["value"]:
                continue
            source = self.driver.source(row["name"], row["id"])
            if source is None and row["kind"] == "file":
                source = next((s for pattern, s in FILE_LABELS if pattern.search(f"{row['label']} {row['group']}")), None)
            if source in ("cv", "cover"):
                # Some pages show the field of an earlier step again. The site has that file by then.
                if row["kind"] == "file" and row["key"] not in self._attached():
                    with suppress(CellError):
                        await self.upload(ref, source)
                continue
            question = _question(row)
            known = [source] if source else [f"$answer.{key}" for key, a in self.job.answers.items()
                                             if same_question(question, str(a["question_label"]))]
            if not known and not _is_option(row):
                known = [s for pattern, s in LABELS if re.fullmatch(pattern, re.sub(r"\s*[*✱]\s*$", "", row["label"]).strip(), re.I)
                         and (s != "$cover_letter" or row["kind"] == "textarea")]
            for candidate in known:
                with suppress(CellError):
                    await self._put(element, row, self._value(candidate, row))
                    self._note(row, candidate)
                    break
        return await self.unresolved()

    def _attached(self) -> set[str]:
        return {p["key"] for step in self.plan for p in step if p["source"] in self.job.files}

    async def fill_known_steps(self) -> None:
        """Without a model: fill in and go on while there is one plain way on. Whether a form is complete is not guessed."""
        for _ in range(MOST_STEPS):
            unresolved = await self.autofill()
            buttons = [(ref, row) for ref, _, row in self._rows if row["kind"] == "button"]
            if any(FINAL.search(row["label"]) and not ELSEWHERE.search(row["label"]) for _, row in buttons):
                return
            following = [ref for ref, row in buttons if self._is_next(row)]
            if not following or unresolved:
                return  # a person or a model has to look; what is open is in the staged application
            if len(following) > 1 or not (await self.advance(following[0]))["advanced"]:
                raise CellError(NEEDS_HUMAN, "the page does not go on")

    async def unresolved(self) -> list[str]:
        rows = [row for _, _, row in await self.rows()]
        chosen = {(row["group"], row["name"]) for row in rows if _is_option(row) and row["value"]}
        attached = self._attached()
        open_ones = []
        for row in rows:
            if row["kind"] == "button" or not (row["required"] or row["invalid"] or re.search(r"[*✱]\s*$", row["label"])):
                continue
            there = row["value"] or row["key"] in attached or _is_option(row) and (row["group"], row["name"]) in chosen
            if row["invalid"] or not there:
                open_ones.append(lens.clean(_question(row) or row["group"], self.scrubber) or row["kind"])
        return list(dict.fromkeys(open_ones))

    # Steps

    @staticmethod
    def _is_next(row: dict[str, Any]) -> bool:
        return row["kind"] == "button" and NEXT.search(row["label"]) is not None and FINAL.search(row["label"]) is None

    async def advance(self, ref: str) -> dict[str, Any]:
        """Click *Next*. Never a button that could be the last one."""
        element, row = self._find(ref)
        if not self._is_next(row):
            raise CellError(LOCKED, "this button is not a plain next step", 403)
        if len(self.plan) > MOST_STEPS:
            raise CellError("too_many_steps")
        files = any(p["source"] in self.job.files for p in self.plan[-1])
        before = [r["key"] for _, _, r in await self.rows()]
        state = await self._step_state()
        if files and self.lock.accepted:
            await self._attach()
            element = next((e for _, e, r in await self.rows() if r["key"] == row["key"]), None)
            if element is None:
                raise CellError(DRIFT, "the button for the next step is gone", 409)
        if files and not self.lock.accepted:
            # Some pages only want to see that there is a file. They see an empty one, and nothing of it leaves: unlike in
            # any other step, this one may not save. The real file follows when a person has signed.
            for entry in [p for p in self.plan[-1] if p["source"] in self.job.files]:
                field = next((e for _, e, r in await self.rows() if r["key"] == entry["key"]), None)
                if field is None:
                    continue
                with suppress(Exception):
                    await field.set_input_files({"name": FILENAMES[entry["source"]], "mimeType": "application/pdf", "buffer": BLANK}, timeout=5000)
            await self.page.wait_for_timeout(500)
            element = next((e for _, e, r in await self.rows() if r["key"] == row["key"]), element)
        else:
            self.lock.step(urlsplit(self.page.url).hostname)
        try:
            await element.evaluate("() => { window.__cellOpen = true; }")
            await element.click(timeout=5000)
            await self._settle()
            await self.page.wait_for_timeout(300)
        except Exception as error:
            raise CellError("not_accepted", type(error).__name__) from None
        finally:
            self.lock.step(None)
            for frame in self.page.frames:
                with suppress(Exception):
                    await frame.evaluate("() => { window.__cellOpen = false; }")
        rows = [r for _, _, r in await self.rows()]
        if [r["key"] for r in rows] == before:
            if files and not self.lock.accepted:  # without a signature the site does not get them
                raise CellError(NEEDS_HUMAN, "this site wants the files before its last step, so before a signature")
            self._retries += 1
            if self._retries >= STEP_RETRIES:
                raise CellError(NEEDS_HUMAN, "the page does not go on")
            return {"advanced": False, "errors": [lens.clean(r["error"], self.scrubber) for r in rows if r["error"]][:5]}
        self._retries = 0
        self._steps.append(state)
        self.plan[-1].append({"key": row["key"], "source": "next"})
        self.plan.append([])
        return {"advanced": True, "step": len(self.plan)}

    async def _step_state(self) -> list[dict[str, Any]]:
        """What the form says, as a person would read it. A changed option or question is a change as well."""
        sources = {p["key"]: p["source"] for p in self.plan[-1]}
        state = []
        for _, _, row in await self.rows():
            if row["kind"] == "button":
                continue
            source = sources.get(row["key"])
            value = sha256(self.job.files[source]).hexdigest() if source in self.job.files else row["value"]
            state.append({"key": row["key"], "label": row["label"], "group": row["group"], "required": row["required"],
                          "options": row["options"], "value": value, "source": source or ("page" if value else "")})
        return state

    async def form_state(self) -> tuple[str, list[dict[str, Any]]]:
        steps = [*self._steps, await self._step_state()]
        bare = [[{k: v for k, v in row.items() if k != "source"} for row in step] for step in steps]
        return sha256(canonical(bare)).hexdigest(), [row for step in steps for row in step]

    async def screenshot(self) -> bytes:
        import base64

        session = await self.context.new_cdp_session(self.page)
        try:
            size = (await session.send("Page.getLayoutMetrics"))["cssContentSize"]
            area = {"x": 0, "y": 0, "width": size["width"], "height": min(size["height"], 12000), "scale": 1}
            shot = await session.send("Page.captureScreenshot", {"format": "webp", "quality": 80, "captureBeyondViewport": True, "clip": area})
            return base64.b64decode(shot["data"])
        finally:
            await session.detach()

    def telemetry(self, outcome: str, fields: int, unresolved: int) -> dict[str, Any]:
        """Counts and digests only (OBS-INV-01): no employer, no address, no answer."""
        return {"aristoteles.career.ats_driver": family_of(urlsplit(self.job.apply_url).hostname or "") or "generic",
                "aristoteles.career.bundle_sha256": sha256(canonical(self.job.bundle)).hexdigest(),
                "aristoteles.career.form_fields_total": fields, "aristoteles.career.form_fields_unresolved": unresolved,
                "aristoteles.career.wizard_steps": len(self.plan), "aristoteles.career.stage_outcome": outcome}

    # Staging and sending

    async def stage(self) -> dict[str, Any]:
        """The staged application, for a person to sign. The browser is not needed after this."""
        if not self._steps and not await self._form():
            raise CellError("no_form", "the page has nothing to fill in")
        unresolved = await self.unresolved()
        digest, fields = await self.form_state()
        shown = [{"label": lens.clean(f["label"] or f["group"] or f["key"], self.scrubber), "question": lens.clean(f["group"], self.scrubber),
                  "required": f["required"], "source": f["source"],
                  # The reviewer sees which contact data goes where, and the text of everything else.
                  "value": f["source"] if f["source"].startswith("$pii.") else self.scrubber.text(f["value"])} for f in fields]
        secret = canonical({"storage": await self.context.storage_state(), "plan": self.plan})
        nonce = os.urandom(12)
        return {
            "schema": STAGED_SCHEMA, "run_id": self.job.run_id, "bundle_sha256": sha256(canonical(self.job.bundle)).hexdigest(),
            "cv_pdf_artifact": self.store.put(self.job.cv), "cover_pdf_artifact": self.store.put(self.job.cover),
            "presubmit_screenshot_artifact": self.store.put(await self.screenshot()),
            "form_fields_artifact": self.store.put(canonical(shown)),
            "encrypted_storage_state_artifact": self.store.put(nonce + self._cipher.encrypt(nonce, secret, self.job.run_id.encode())),
            "ats_driver": self.driver.name, "apply_url_sha256": sha256(self.job.apply_url.encode()).hexdigest(),
            "staged_form_state_sha256": digest, "wizard_steps": len(self.plan), "unresolved_human_questions": unresolved,
            "submit_interceptor_locked": self.lock.locked and self.lock.sent == 0,
        }

    async def restore(self, staged: Mapping[str, Any], approval: Approval) -> None:
        """Open the form again and put in the same. What is different then shows in the digest of the form."""
        self.lock.accept(staged, approval)
        raw = self.store.get(str(staged["encrypted_storage_state_artifact"]))
        try:
            saved = json.loads(self._cipher.decrypt(raw[:12], raw[12:], self.job.run_id.encode()))
        except (InvalidTag, ValueError):
            raise CellError("invalid_saved_state") from None
        await self.start(saved["storage"])
        await self.open()
        for step in saved["plan"]:
            for entry in step:
                rows = await self.rows()
                found = next(((ref, element, row) for ref, element, row in rows if row["key"] == entry["key"]), None)
                if found is None:
                    raise CellError(DRIFT, "a field of the form is gone", 409)
                ref, element, row = found
                try:
                    if entry["source"] == "next":
                        if not (await self.advance(ref))["advanced"]:
                            raise CellError(DRIFT, "a step of the form does not go on", 409)
                    elif entry["source"] in self.job.files:
                        await self.upload(ref, entry["source"])
                    else:
                        await self._put(element, row, self._value(entry["source"], row))
                        self._note(row, entry["source"])
                except CellError as error:
                    raise error if error.code == DRIFT else CellError(DRIFT, f"a field takes no more what was signed ({error.code})", 409) from None

    async def _final_button(self, ref: str | None) -> Any:
        found = [(name, element, row) for name, element, row in await self.rows() if row["kind"] == "button"
                 and FINAL.search(row["label"]) and not ELSEWHERE.search(row["label"])]
        if ref is not None:
            # Whoever chooses, chooses among the buttons that say that they send. The signature covers the form, not a button.
            found = [f for f in found if f[0] == ref]
            if not found:
                raise CellError("not_a_final_button", f"{ref[:20]} does not say that it sends the application")
        elif len(submits := [f for f in found if f[2]["type"] == "submit"]) == 1:
            found = submits
        if len(found) != 1:
            raise CellError(NEEDS_HUMAN, f"{len(found)} buttons could send this form")
        return found[0][1]

    async def submit(self, staged: Mapping[str, Any], approval: Approval, button: str | None = None) -> dict[str, Any]:
        """Send the form once, if it is what a person has signed. Never tries again on its own.

        ``button`` is the ref of the button to click. Without it there has to be exactly one that could send the form. As
        long as nothing was sent, this can be called again, with another button or after a person has solved a captcha."""
        self.lock.accept(staged, approval)
        if staged.get("bundle_sha256") != sha256(canonical(self.job.bundle)).hexdigest():
            raise CellError(DRIFT, "the bundle is not the one that was staged", 409)
        live = {"apply_url_sha256": sha256(self.job.apply_url.encode()).hexdigest(), "staged_form_state_sha256": (await self.form_state())[0],
                "cv_pdf_sha256": sha256(self.job.cv).hexdigest(), "cover_pdf_sha256": sha256(self.job.cover).hexdigest()}
        self.lock.compare(staged, live)
        if self._ready is None:
            await self._attach()
            self._ready = await self._step_state()
        if await self._captcha_stays():
            await self._ask(lambda: False)
            if await self.captcha():
                raise CellError("captcha_detected", "it is still there", 409)
        if await self._step_state() != self._ready:  # a person or a model had the page, and this was not signed
            raise CellError(DRIFT, "the form was changed", 409)
        element = await self._final_button(button)
        receipt = self.lock.arm(staged, approval, live)
        answers: list[Any] = []
        self.page.on("response", lambda r: answers.append(r) if r.request.method not in ("GET", "HEAD", "OPTIONS") else None)
        try:
            for frame in self.page.frames:
                with suppress(Exception):
                    await frame.evaluate("() => { window.__cellOpen = true; }")
            with suppress(Exception):  # whatever happens now, the answer of the site tells what became of it
                await element.click(timeout=5000)
            asked = False
            for _ in range(SUBMIT_MS // 250):
                if self.lock.sent and answers:
                    break
                if not self.lock.sent and not asked and self._person is not None and await self.captcha():
                    asked = True  # some sites ask only now, and send the form when it is solved
                    with suppress(CellError):
                        await self._ask(lambda: bool(self.lock.sent))
                await asyncio.sleep(0.25)
            await self._settle()
        finally:
            self.lock.close()
        status, body = 0, b""
        if answers:
            status = answers[-1].status
            with suppress(Exception):
                body = await answers[-1].body()
        text = ""
        for frame in self.page.frames:
            with suppress(Exception):
                text += await frame.evaluate("() => document.body ? document.body.innerText.slice(0, 20000) : ''")
        good = 200 <= status < 400
        outcome = "not_sent" if not self.lock.sent else "submitted" if good and DONE.search(text) else "unconfirmed"
        return {"outcome": outcome, "receipt_id": receipt, "http_status": status, "requests_sent": self.lock.sent,
                "response_artifact": self.store.put(body), "confirmation_screenshot_artifact": self.store.put(await self.screenshot())}


def _digits(text: str) -> str:
    return re.sub(r"\D", "", text)


def _is_option(row: Mapping[str, Any]) -> bool:
    return row["kind"] == "radio" or row["kind"] == "checkbox" and bool(row["set"])


def _question(row: Mapping[str, Any]) -> str:
    return str(row["group"] if _is_option(row) and row["group"] else row["label"])


def _hosts(value: Any) -> set[str]:
    """The hosts of all ``url`` in an answer."""
    if isinstance(value, dict):
        found = set().union(*(_hosts(v) for v in value.values())) if value else set()
        parts = urlsplit(value["url"]) if isinstance(value.get("url"), str) else None
        return found | {parts.hostname} if parts is not None and parts.scheme == "https" and parts.hostname and parts.port in (None, 443) else found
    return set().union(*(_hosts(v) for v in value)) if isinstance(value, list) and value else set()
