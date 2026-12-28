"""BROWSER-SEC-03: which hosts one application may reach, and that a host of a posting is a public one."""

import asyncio
import ipaddress
import re
import socket
from collections.abc import Iterable
from dataclasses import dataclass
from urllib.parse import urlsplit

from techne.browser_cell.submit_lock import CellError

#: The families of hosts an applicant tracking system needs. An application gets the family of its own address only.
FAMILIES: dict[str, tuple[str, ...]] = {
    "greenhouse": ("greenhouse.io", "grnhse-prod-jben-us-west-2.s3.amazonaws.com", "grnhse-prod-jben-us-east-1.s3.amazonaws.com"),
    "lever": ("lever.co",),
    "ashby": ("ashbyhq.com", "cdn.ashbyprd.com"),
    "personio": ("personio.de", "personio.com"),
    "workable": ("workable.com",),
    "workday": ("myworkdayjobs.com", "myworkday.com", "workdaycdn.com"),
    "smartrecruiters": ("smartrecruiters.com",),
    "softgarden": ("softgarden.io", "softgarden.de"),
    "recruitee": ("recruitee.com", "recruiteecdn.com", "recruitee-main.s3.eu-central-1.amazonaws.com"),
    "join": ("join.com",),
    "icims": ("icims.com",),
}
#: They may load, so that a person can solve one. Nothing here solves any. Of Google only the path of reCAPTCHA is open.
CAPTCHA_HOSTS = ("hcaptcha.com", "challenges.cloudflare.com", "captcha-delivery.com", "www.google.com", "www.gstatic.com", "www.recaptcha.net")
CAPTCHA_PATH = {"www.google.com": "/recaptcha/", "www.gstatic.com": "/recaptcha/", "www.recaptcha.net": "/recaptcha/"}
_HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")
_TWO_PART = frozenset({"co.uk", "ac.uk", "org.uk", "co.at", "or.at", "com.au", "co.nz", "co.jp", "com.br", "co.in", "com.sg"})


def within(host: str, domain: str) -> bool:
    return host == domain or host.endswith("." + domain)


def family_of(host: str) -> str | None:
    return next((name for name, domains in FAMILIES.items() if any(within(host, d) for d in domains)), None)


@dataclass(frozen=True)
class HostPolicy:
    domains: tuple[str, ...]

    @classmethod
    def of(cls, apply_url: str) -> "HostPolicy":
        """The employer's site or the ATS, whichever the address is at. Not both: the posting would choose the other."""
        parts = urlsplit(apply_url)
        host = (parts.hostname or "").lower()
        if parts.scheme != "https" or parts.username is not None or parts.port not in (None, 443) or not _HOST.fullmatch(host):
            raise CellError("invalid_apply_url")
        family = family_of(host)
        if family is not None:
            return cls(FAMILIES[family])
        labels = host.split(".")
        site = ".".join(labels[-3 if ".".join(labels[-2:]) in _TWO_PART else -2:])
        # A career page often shows the form of an ATS in a frame.
        embedded = tuple(d for name in ("greenhouse", "lever", "ashby", "personio", "workable") for d in FAMILIES[name])
        return cls((site, *embedded))

    def allows(self, host: str) -> bool:
        host = host.lower().rstrip(".")
        if not _HOST.fullmatch(host):
            return False  # no address, no localhost
        return any(within(host, d) for d in (*self.domains, *CAPTCHA_HOSTS))


    @staticmethod
    def captcha(url: str) -> bool | None:
        """Whether a request belongs to a captcha. None: it goes to another host."""
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        if not any(within(host, d) for d in CAPTCHA_HOSTS):
            return None
        return parts.path.startswith(CAPTCHA_PATH.get(host, "/"))


def public_addresses(found: Iterable[str]) -> list[str]:
    return [a for a in found if ipaddress.ip_address(a).is_global]


async def connect_public(host: str, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """Connect to an address that was checked, not to a name that may mean something else a moment later."""
    loop = asyncio.get_running_loop()
    rows = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    for address in public_addresses(dict.fromkeys(str(r[4][0]) for r in rows)):
        try:
            return await asyncio.wait_for(asyncio.open_connection(address, port), 8)
        except (OSError, asyncio.TimeoutError):
            continue
    raise OSError("no public address")
