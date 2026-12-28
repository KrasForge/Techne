"""BROWSER-SEC-04: nothing that changes something leaves the browser until a person has signed (CAREER-INV-04).

The lock denies by default. GET, HEAD and OPTIONS pass, to the hosts of this application. Any other request is refused
with ``SUBMIT_LOCKED_AWAITING_MODULO_SIGNOFF``, except the few that a driver names because its site reads with POST. A form
can be sent with GET as well, so while the lock is closed the page cannot navigate on its own either.

``accept`` verifies the signature of a person and then lets pass what a site wants before the last request: the upload of
a file or the draft of a field. So an employer gets nothing, not even a CV, that nobody has signed. ``arm`` opens the lock
for the last request, once for each signature.
"""

import base64
import json
import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

LOCKED = "SUBMIT_LOCKED_AWAITING_MODULO_SIGNOFF"
DRIFT = "ArtifactDrift"
STAGED_SCHEMA = "aristoteles.career.staged_application-v1"
SIGNOFF_FIELDS = ("format", "key_id", "receipt_id", "card_id", "card_revision", "source", "kind", "external_id",
                  "artifact_sha256", "artifact_checked", "outcome", "principal", "rationale", "decided_at")
SIGNOFF_LASTS = timedelta(hours=72)
#: The limits of a standing permission. praxis.career.signoff has the same.
POLICY_SCHEMA = "aristoteles.career.standing_permission-v1"
POLICY_LASTS = timedelta(days=90)
MOST_PER_DAY = 10
TIER_A = frozenset({"driver_greenhouse_v2", "driver_lever_v1", "driver_ashby_v1", "driver_personio_workable_v1"})
SAFE = frozenset({"GET", "HEAD", "OPTIONS"})
#: A step of a wizard may save. An address that sounds like the end may not, whatever the button said.
FINAL_PATH = re.compile(r"submit|apply(?!ing)|finali[sz]e|complete|send|absenden|einreichen", re.I)


class CellError(ValueError):
    def __init__(self, code: str, detail: str = "", status: int = 422):
        self.code = code
        self.detail = detail
        self.status = status
        super().__init__(f"{code}: {detail}" if detail else code)


@dataclass(frozen=True)
class Write:
    """A request other than GET that a site needs, as narrow as the site allows."""

    method: str
    host: str  # a regular expression for the whole host
    target: str  # one for the start of the path with its query

    def matches(self, method: str, url: str) -> bool:
        parts = urlsplit(url)
        target = parts.path + (f"?{parts.query}" if parts.query else "")
        return (method == self.method and re.fullmatch(self.host, parts.hostname or "") is not None
                and re.match(self.target, target) is not None)


def canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()


def load_signer(encoded: str) -> Ed25519PublicKey:
    """The public key of Modulo's approvals, as base64 of its SubjectPublicKeyInfo."""
    try:
        key = serialization.load_der_public_key(base64.b64decode(encoded, validate=True))
    except ValueError:
        raise CellError("invalid_signer_key") from None
    if not isinstance(key, Ed25519PublicKey):
        raise CellError("invalid_signer_key")
    return key


def _complete(staged: Mapping[str, Any]) -> None:
    if staged.get("schema") != STAGED_SCHEMA or staged.get("submit_interceptor_locked") is not True \
            or staged.get("unresolved_human_questions") != []:
        raise CellError(LOCKED, "the application was not staged completely", 403)


def _signed(envelope: Any, signer: Ed25519PublicKey, *, kind: str, about: Any, now: datetime) -> tuple[dict[str, str], datetime]:
    """The fields of a signature that approves the thing of this kind and name, and when it was given."""
    if not isinstance(envelope, dict) or envelope.get("algorithm") != "Ed25519" or envelope.get("formatVersion") != 1:
        raise CellError(LOCKED, "there is no signature", 403)
    statement, signature = envelope.get("statement"), envelope.get("signature")
    try:
        if not isinstance(statement, str) or not isinstance(signature, str):
            raise ValueError
        signer.verify(base64.b64decode(signature, validate=True), statement.encode())
        values = json.loads(statement)
        if not isinstance(values, list) or len(values) != len(SIGNOFF_FIELDS) or not all(isinstance(v, str) for v in values):
            raise ValueError
        fields = dict(zip(SIGNOFF_FIELDS, values, strict=True))
        decided = datetime.fromisoformat(fields["decided_at"].replace("Z", "+00:00"))
        if decided.tzinfo is None:
            raise ValueError
    except (ValueError, InvalidSignature):
        raise CellError(LOCKED, "the signature is not valid", 403) from None
    spki = signer.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    wanted = {"format": "modulo.signoff-v1", "key_id": sha256(spki).hexdigest(), "source": "praxis", "kind": kind,
              "external_id": about, "outcome": "APPROVED"}
    if wrong := [name for name, value in wanted.items() if fields[name] != value]:
        raise CellError(LOCKED, f"the signature is not an approval of this application ({wrong[0]})", 403)
    if decided > now + timedelta(minutes=5):
        raise CellError(LOCKED, "the signature is too old or from the future", 403)
    return fields, decided


def verify_signoff(staged: Mapping[str, Any], envelope: Any, signer: Ed25519PublicKey, now: datetime) -> str:
    """The id of the receipt, if a person has approved exactly this staged application."""
    fields, decided = _signed(envelope, signer, kind="job_application_preview", about=staged.get("run_id"), now=now)
    _complete(staged)
    if fields["artifact_sha256"] != sha256(canonical(staged)).hexdigest():
        raise CellError(DRIFT, "the staged application is not the one that was signed", 409)
    if decided < now - SIGNOFF_LASTS:
        raise CellError(LOCKED, "the signature is too old or from the future", 403)
    return str(fields["receipt_id"])


def verify_standing(staged: Mapping[str, Any], policy: Any, envelope: Any, signer: Ed25519PublicKey, now: datetime) -> str:
    """The same for a standing permission: a signed policy that names known drivers, a limit for each day and an end.
    It never covers a form with an open question or with more than one page (CAREER-111)."""
    keys = {"schema", "policy_id", "ats_drivers", "max_per_day", "expires_on"}
    try:
        if set(policy) != keys or policy["schema"] != POLICY_SCHEMA or not re.fullmatch(r"[A-Za-z0-9][\w:-]{0,127}", policy["policy_id"]):
            raise ValueError
        if type(policy["max_per_day"]) is not int or not 1 <= policy["max_per_day"] <= MOST_PER_DAY:
            raise ValueError
        if not policy["ats_drivers"] or not set(policy["ats_drivers"]) <= TIER_A:
            raise ValueError
        expires = datetime.fromisoformat(policy["expires_on"].replace("Z", "+00:00"))
        if expires.tzinfo is None:
            raise ValueError
    except (TypeError, ValueError, KeyError, AttributeError):
        raise CellError(LOCKED, "not a valid standing permission", 403) from None
    fields, decided = _signed(envelope, signer, kind="career_standing_permission", about=policy["policy_id"], now=now)
    if fields["artifact_sha256"] != sha256(canonical(policy)).hexdigest():
        raise CellError(LOCKED, "the policy is not the one that was signed", 403)
    if now >= min(expires, decided + POLICY_LASTS):
        raise CellError(LOCKED, "the standing permission has ended", 403)
    _complete(staged)
    if staged.get("ats_driver") not in policy["ats_drivers"] or staged.get("wizard_steps") != 1:
        raise CellError(LOCKED, "the standing permission does not cover this form", 403)
    return f"{fields['receipt_id']}:{staged['run_id']}"


def _claim(path: Path, text: str = "") -> bool:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        out = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return False
    with os.fdopen(out, "w") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    return True


@dataclass(frozen=True)
class Approval:
    """What a person has signed: the envelope over one application, or ``{"policy", "signoff"}`` for a standing permission."""

    envelope: Any
    signer: Ed25519PublicKey
    ledger: Path  # remembers used signatures

    @property
    def _policy(self) -> Any:
        return self.envelope["policy"] if isinstance(self.envelope, dict) and "policy" in self.envelope else None

    def verify(self, staged: Mapping[str, Any], now: datetime) -> str:
        if self._policy is not None:
            receipt = verify_standing(staged, self._policy, self.envelope.get("signoff"), self.signer, now)
        else:
            receipt = verify_signoff(staged, self.envelope, self.signer, now)
        if any(path.exists() for path in self._used(staged, receipt)):
            raise CellError(LOCKED, "this signature was already used", 409)
        return receipt

    def _used(self, staged: Mapping[str, Any], receipt: str) -> list[Path]:
        return [self.ledger / sha256(used.encode()).hexdigest() for used in (f"receipt:{receipt}", f"run:{staged['run_id']}")]

    def spend(self, staged: Mapping[str, Any], now: datetime) -> str:
        """Before the form goes out, not after: if the machine stops in between, nobody sends it twice."""
        receipt = self.verify(staged, now)
        if self._policy is not None:
            day = self.ledger / "standing" / sha256(self._policy["policy_id"].encode()).hexdigest() / now.strftime("%Y-%m-%d")
            if not any(_claim(day / str(number), staged["run_id"]) for number in range(self._policy["max_per_day"])):
                raise CellError(LOCKED, "the limit of the day is reached", 429)
        for path in self._used(staged, receipt):
            if not _claim(path):
                raise CellError(LOCKED, "this signature was already used", 409)
        return receipt


@dataclass
class SubmitLock:
    allows: Callable[[str], bool]  # hosts of this application
    staging: tuple[Write, ...] = ()
    final: tuple[Write, ...] = ()  # how the last request looks; without it: any write to the page's own host
    blocked: list[dict[str, str]] = field(default_factory=list)
    captcha: Callable[[str], bool | None] = lambda url: None  # whether an address belongs to a captcha
    uploads: tuple[Write, ...] = ()  # what the site wants before the last request; only with a signature
    storage: set[str] = field(default_factory=set)  # hosts that the site itself has named for a file
    _accepted: bool = False
    _wall: bool = False
    _armed: bool = False
    _sent: int = 0
    _navigation: bool = False
    _step_host: str | None = None

    @property
    def locked(self) -> bool:
        return not self._armed

    @property
    def accepted(self) -> bool:
        """Whether a person has signed. Files may leave then."""
        return self._accepted

    @property
    def sent(self) -> int:
        return self._sent

    def refusal(self, method: str, url: str, *, navigation: bool) -> str | None:
        """Why a request may not leave, or None. Everything the browser wants to load comes through here."""
        parts = urlsplit(url)
        if parts.scheme in ("data", "blob", "about"):
            return None
        host = (parts.hostname or "").lower()
        if self._accepted and method == "POST" and parts.scheme == "https" and host in self.storage:
            return None
        if parts.scheme != "https" or not self.allows(host):
            return "EGRESS_FORBIDDEN"
        if (known := self.captcha(url)) is not None:
            return None if known else "EGRESS_FORBIDDEN"
        if method in SAFE:
            return LOCKED if navigation and not self._navigation and not self._armed and not self._wall else None
        if self._wall or any(w.matches(method, url) for w in self.staging):
            return None
        if self._accepted and any(w.matches(method, url) for w in self.uploads):
            return None
        if self._armed and self._sent == 0 and self._is_final(method, url):
            self._sent += 1
            return None
        if self._step_host == host and not FINAL_PATH.search(parts.path + parts.query):
            return None
        return LOCKED

    def _is_final(self, method: str, url: str) -> bool:
        if self.final:
            return any(w.matches(method, url) for w in self.final)
        return method in ("POST", "PUT")

    def record(self, method: str, url: str, reason: str) -> None:
        """Without the address: a refused request can carry what the page wanted to steal."""
        if len(self.blocked) < 100:
            self.blocked.append({"method": method, "host": urlsplit(url).hostname or "", "reason": reason})

    def open_page(self, allowed: bool) -> None:
        self._navigation = allowed

    def step(self, host: str | None) -> None:
        """The host that may save for the length of one wizard step, or None for the end of the step."""
        self._step_host = host
        self._navigation = host is not None

    def wall(self, up: bool) -> None:
        """While a person gets past a page that is only a captcha. There is no form yet, so nothing of theirs can leave."""
        self._wall = up

    def accept(self, staged: Mapping[str, Any], approval: Approval, now: datetime | None = None) -> None:
        """Verify the signature. Files and drafts may leave from now on, the application itself not yet."""
        approval.verify(staged, now or datetime.now(timezone.utc))
        self._accepted = True

    @staticmethod
    def compare(staged: Mapping[str, Any], live: Mapping[str, str]) -> None:
        """``live`` are the digests as they are in the browser at this moment."""
        signed = {"apply_url_sha256": staged["apply_url_sha256"], "staged_form_state_sha256": staged["staged_form_state_sha256"],
                  "cv_pdf_sha256": staged["cv_pdf_artifact"].removeprefix("artifact://sha256:"),
                  "cover_pdf_sha256": staged["cover_pdf_artifact"].removeprefix("artifact://sha256:")}
        if drifted := sorted(k for k in signed if live.get(k) != signed[k]):
            raise CellError(DRIFT, ", ".join(drifted), 409)

    def arm(self, staged: Mapping[str, Any], approval: Approval, live: Mapping[str, str], now: datetime | None = None) -> str:
        """Open the lock for one request and use the signature up."""
        now = now or datetime.now(timezone.utc)
        approval.verify(staged, now)
        self.compare(staged, live)
        receipt = approval.spend(staged, now)
        self._armed, self._sent = True, 0
        return receipt

    def close(self) -> None:
        self._armed = self._accepted = self._wall = False
        self._step_host = None
        self._navigation = False


#: The same rule inside the page, so that a button does not even try. The network rule above does not depend on it.
PAGE_LOCK = """(() => {
  const stop = (event) => { if (!window.__cellOpen) { event.preventDefault(); event.stopImmediatePropagation(); } };
  addEventListener('submit', stop, true);
  for (const name of ['submit', 'requestSubmit']) {
    const real = HTMLFormElement.prototype[name];
    HTMLFormElement.prototype[name] = function (...given) { if (window.__cellOpen) return real.apply(this, given); };
  }
})();"""
