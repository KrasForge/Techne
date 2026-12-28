"""What is known in advance about the forms of an applicant tracking system. Each driver names its own exceptions to
the submit lock; none can do without the lock."""

import re
from dataclasses import dataclass
from importlib import import_module
from urllib.parse import urlsplit

from techne.browser_cell.policy import family_of
from techne.browser_cell.submit_lock import Write


@dataclass(frozen=True)
class Driver:
    name: str
    family: str | None
    #: (regular expression for "name|id" of a control, source). Sources: $pii.<key>, $cover_letter, cv, cover.
    fields: tuple[tuple[str, str], ...]
    #: Requests that only read, on a site that reads with POST. They pass before a signature, so none may carry an answer.
    staging: tuple[Write, ...] = ()
    #: Files and drafts that a site wants before the last request. They pass after a signature is verified.
    uploads: tuple[Write, ...] = ()
    final: tuple[Write, ...] = ()
    #: The upload whose answer names, as ``url`` anywhere in its JSON, the address that takes the file itself.
    handle: Write | None = None

    def source(self, name: str, ident: str) -> str | None:
        return next((source for pattern, source in self.fields
                     if any(re.fullmatch(pattern, value, re.I) for value in (name, ident) if value)), None)


#: The driver of a family. The names are those in ``ats_driver`` of a staged application.
MODULES = {"greenhouse": "greenhouse_v2", "lever": "lever_v1", "ashby": "ashby_v1", "personio": "personio_workable_v1",
           "workable": "personio_workable_v1", "softgarden": "softgarden_v1", "recruitee": "recruitee_v1"}
#: Employers often have these under a name of their own. The path tells it then; which hosts are allowed does not change.
PATHS = ((re.compile(r"/(?:l/[a-z-]{2,5}/)?o/[^/]+/c/new/?"), "recruitee"),)


def driver_for(family: str | None) -> Driver:
    module = import_module(f"{__name__}.{MODULES.get(family or '', 'generic')}")
    found: Driver = module.DRIVER
    return found


def driver_of(apply_url: str) -> Driver:
    parts = urlsplit(apply_url)
    return driver_for(family_of(parts.hostname or "") or next((name for path, name in PATHS if path.fullmatch(parts.path)), None))
