"""BROWSER-SEC-05: a verification code out of a mail, without a model and without the mailbox near the browser.

``python -m techne.browser_cell.otp --socket PATH`` is a process of its own. Only it has the password of the mailbox. The
cell asks it for one alias, one domain and one moment, and gets a code or nothing; never a mail.
"""

import argparse
import asyncio
import email
import email.policy
import imaplib
import json
import os
import re
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import getaddresses
from html import unescape
from pathlib import Path

from techne.browser_cell.policy import FAMILIES, family_of, within
from techne.browser_cell.submit_lock import CellError

#: Codes are sent from other domains than the forms are at.
SENDERS = {"greenhouse": ("greenhouse.io", "greenhouse-mail.io"), "workday": ("myworkday.com", "workday.com")}
_NEAR = re.compile(r"(?:code|passcode|pin)\b\D{0,3}[^\n]{0,60}?[:\s]\s*([A-Za-z0-9]{6,8})(?![\w@-])", re.I)
_ALONE = re.compile(r"^\s*([A-Za-z0-9]{6,8})\s*$", re.M)
Source = Callable[[str, datetime], Iterable[tuple[datetime, bytes]]]


def _senders(domain: str) -> tuple[str, ...]:
    family = family_of(domain)
    return (domain,) if family is None else (*FAMILIES[family], *SENDERS.get(family, ()))


def _authentic(message: EmailMessage, domains: tuple[str, ...]) -> bool:
    """From the ATS, as our own mail server has checked it. Only the topmost header is by that server."""
    sender = [a.rpartition("@")[2].lower() for _, a in getaddresses(message.get_all("From", []))]
    checked = str((message.get_all("Authentication-Results") or [""])[0])
    signed = re.findall(r"dkim=pass[^;]*?header\.[di]=@?(?:[^\s;@]*@)?([\w.-]+)", checked, re.I)
    return len(sender) == 1 and any(within(sender[0], d) for d in domains) and any(within(s.lower(), d) for s in signed for d in domains)


def code_in(text: str) -> str | None:
    """The one code of a mail. With a digit in it or in capitals; two different ones are none."""
    found = {c for pattern in (_NEAR, _ALONE) for c in pattern.findall(text) if re.search(r"\d", c) or c.isupper()}
    return found.pop() if len(found) == 1 else None


def find_code(mails: Iterable[tuple[datetime, bytes]], alias: str, domain: str, since: datetime) -> str | None:
    for received, raw in sorted(mails, key=lambda m: m[0], reverse=True):
        message = email.message_from_bytes(raw, policy=email.policy.default)
        to = {a.lower() for _, a in getaddresses([*message.get_all("To", []), *message.get_all("Delivered-To", [])])}
        if received < since or alias.lower() not in to or not _authentic(message, _senders(domain)):
            continue
        body = message.get_body(("plain", "html"))
        text = body.get_content() if body is not None else ""
        if body is not None and body.get_content_subtype() == "html":
            text = unescape(re.sub(r"<[^>]+>", "\n", re.sub(r"(?is)<(script|style).*?</\1>", "", text)))
        if code := code_in(f"{message.get('Subject', '')}\n{text}"):
            return code
    return None


def imap(host: str, user: str, password: str) -> Source:
    def read(alias: str, since: datetime) -> list[tuple[datetime, bytes]]:
        with imaplib.IMAP4_SSL(host, timeout=15) as box:
            box.login(user, password)
            box.select("INBOX", readonly=True)
            _, found = box.search(None, "SINCE", since.strftime("%d-%b-%Y"), "TO", f'"{alias}"')
            mails = []
            for number in found[0].split()[-10:]:
                _, parts = box.fetch(number, "(INTERNALDATE BODY.PEEK[])")
                for part in parts:
                    if isinstance(part, tuple) and (at := re.search(rb'INTERNALDATE "([^"]+)"', part[0])):
                        mails.append((datetime.strptime(at[1].decode().strip(), "%d-%b-%Y %H:%M:%S %z"), part[1]))
            return mails

    return read


async def serve(path: Path, source: Source) -> asyncio.Server:
    async def answer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            asked = json.loads(await asyncio.wait_for(reader.readline(), 5))
            alias, domain, since = str(asked["alias"]), str(asked["domain"]).lower(), datetime.fromisoformat(asked["since"])
            if not re.fullmatch(r"[\w.+-]+@[\w.-]+", alias) or not re.fullmatch(r"[\w.-]+\.[a-z]{2,}", domain) \
                    or since < datetime.now(timezone.utc) - timedelta(hours=1):
                raise ValueError
            mails = await asyncio.to_thread(lambda: list(source(alias, since)))
            reply: dict[str, str | None] = {"code": find_code(mails, alias, domain, since)}
        except (ValueError, KeyError, TypeError, asyncio.TimeoutError):
            reply = {"error": "invalid_request"}
        except (OSError, imaplib.IMAP4.error):
            reply = {"error": "mailbox_unavailable"}
        writer.write(json.dumps(reply).encode() + b"\n")
        await writer.drain()
        writer.close()

    path.unlink(missing_ok=True)
    old = os.umask(0o177)
    try:
        return await asyncio.start_unix_server(answer, str(path))
    finally:
        os.umask(old)


async def ask(path: Path, alias: str, domain: str, since: datetime, *, tries: int = 12, pause: float = 5) -> str:
    for turn in range(tries):
        if turn:
            await asyncio.sleep(pause)
        try:
            reader, writer = await asyncio.open_unix_connection(str(path))
            writer.write(json.dumps({"alias": alias, "domain": domain, "since": since.isoformat()}).encode() + b"\n")
            reply = json.loads(await asyncio.wait_for(reader.readline(), 60))
            writer.close()
        except (OSError, ValueError, asyncio.TimeoutError):
            raise CellError("otp_broker_unavailable") from None
        if "error" in reply:
            raise CellError(str(reply["error"]))
        if reply["code"]:
            return str(reply["code"])
    raise CellError("NEEDS_HUMAN_INPUT", "no code has arrived")


def main() -> None:
    parser = argparse.ArgumentParser(prog="techne-career-otp", description="Needs CAREER_IMAP_HOST, _USER and _PASSWORD_FILE.")
    parser.add_argument("--socket", type=Path, required=True)
    args = parser.parse_args()
    env = os.environ
    source = imap(env["CAREER_IMAP_HOST"], env["CAREER_IMAP_USER"], Path(env["CAREER_IMAP_PASSWORD_FILE"]).read_text().strip())

    async def run() -> None:
        async with await serve(args.socket, source) as server:
            await server.serve_forever()

    asyncio.run(run())


if __name__ == "__main__":
    main()
