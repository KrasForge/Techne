"""Puts a public repository into the workspace of a run (``[repositories]`` in the worker's configuration).

``metadata.harness.repository = {"name": "Owner/project", "ref": "main"}`` asks for one. The worker fetches it, because a
sandboxed command has no network: one commit, from one server, only names on the list, and never with a credential. The run
finds it in ``repo/`` and answers with a patch; nothing here can push.

A workspace that goes back to the kernel may hold 8 MB, so the code never travels. Between two attempts of a run it waits on
this worker, unchanged, because a resumed run is checked against the digest of all its files.
"""

import asyncio
import contextlib
import os
import re
import shutil
import tempfile
import time
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

from praxis.executors.protocol import ExecutionRequest

from praxis_harness.routing import RoutingError, harness_options
from techne.harness.telemetry import RESTRICTED_CUSTODY_CLASSES

DIRECTORY = "repo"
KEEP_S = 14 * 24 * 3600.0  # the longest a subscription window lasts is a week
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}/[A-Za-z0-9][A-Za-z0-9_.-]{0,99}")
_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}")


class RepositoryError(Exception):
    pass


@dataclass(frozen=True)
class Repository:
    name: str
    ref: str | None = None


@dataclass(frozen=True)
class Repositories:
    waiting: Path
    allow: tuple[str, ...] = ()
    url: str = "https://github.com"
    max_mb: int = 300
    timeout_s: float = 180.0
    git: str = "git"

    def wanted(self, request: ExecutionRequest) -> Repository | None:
        """What the run asks for. Raises ``RoutingError`` when it may not have it."""
        asked = harness_options(request).get("repository")
        if asked is None:
            return None
        if not isinstance(asked, dict) or set(asked) - {"name", "ref"} or not _matches(_NAME, asked.get("name")) \
                or not (asked.get("ref") is None or _matches(_REF, asked["ref"])):
            raise RoutingError("invalid_repository")
        if not any(fnmatchcase(asked["name"], pattern) for pattern in self.allow) \
                or harness_options(request).get("enclave") in RESTRICTED_CUSTODY_CLASSES:
            raise RoutingError("repository_not_allowed")
        return Repository(asked["name"], asked.get("ref"))

    async def fetch(self, repository: Repository, workspace: Path) -> None:
        """Clones into ``repo/``. Links become plain files: a workspace may hold none."""
        target = workspace / DIRECTORY
        with tempfile.TemporaryDirectory(prefix="harness-git-") as home:
            environment = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": home, "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0",
                           "GIT_ASKPASS": "false", "GIT_ALLOW_PROTOCOL": self.url.split(":", 1)[0],
                           **{k: v for k, v in os.environ.items() if k == "SSL_CERT_FILE"}}
            branch = ["--branch", repository.ref] if repository.ref else []
            try:
                process = await asyncio.create_subprocess_exec(
                    self.git, "-c", "core.symlinks=false", "-c", "credential.helper=", "clone", "--quiet", "--depth", "1", "--no-tags", "--template=",
                    *branch, "--", f"{self.url}/{repository.name}.git", str(target),
                    env=environment, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            except OSError as exc:
                raise RepositoryError("no_git") from exc
            try:
                code = await self._watched(process, target)
            finally:
                if process.returncode is None:
                    with contextlib.suppress(ProcessLookupError):
                        process.kill()
                    await process.wait()
        if code != 0:
            raise RepositoryError("not_found_or_not_public")

    async def _watched(self, process: asyncio.subprocess.Process, target: Path) -> int:
        end = time.monotonic() + self.timeout_s
        while True:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(process.wait(), 0.5)
            if await asyncio.to_thread(_size, target) > self.max_mb * 1024 * 1024:
                raise RepositoryError("too_large")
            if process.returncode is not None:
                return process.returncode
            if time.monotonic() > end:
                raise RepositoryError("timeout")

    def put_aside(self, process_id: str, workspace: Path, *, again: bool) -> None:
        """At the end of an attempt. ``again``: the run may go on later, and then needs the code as it was."""
        code, place = workspace / DIRECTORY, self.waiting / process_id
        if not code.is_dir():
            return
        shutil.rmtree(place, ignore_errors=True)
        if again:
            self.waiting.mkdir(parents=True, exist_ok=True, mode=0o700)
            code.rename(place)
            os.utime(place)
        else:
            shutil.rmtree(code)

    def bring_back(self, process_id: str, workspace: Path) -> None:
        place = self.waiting / process_id
        if place.is_dir() and not (workspace / DIRECTORY).exists():
            place.rename(workspace / DIRECTORY)

    def sweep(self) -> None:
        """Forgets the code of runs that nobody resumed."""
        for place in self.waiting.iterdir() if self.waiting.is_dir() else ():
            if time.time() - place.stat().st_mtime > KEEP_S:
                shutil.rmtree(place, ignore_errors=True)


def _matches(pattern: re.Pattern[str], value: Any) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None and ".." not in value


def _size(root: Path) -> int:
    total = 0
    for directory, _, files in os.walk(root):
        for name in files:
            with contextlib.suppress(OSError):  # git moves its files while it works
                total += os.lstat(os.path.join(directory, name)).st_size
    return total


def parse(raw: Any, data_dir: Path) -> Repositories | None:
    if raw is None:
        return None
    if not isinstance(raw, dict) or set(raw) - {"allow", "url", "max_mb"} or not isinstance(raw.get("allow"), list) \
            or not raw["allow"] or not all(isinstance(p, str) and p.count("/") == 1 for p in raw["allow"]):
        raise ValueError('repositories needs allow = ["Owner/*"], and supports url and max_mb')
    url, max_mb = raw.get("url", "https://github.com"), raw.get("max_mb", 300)
    if not isinstance(url, str) or not url.startswith("https://") or "@" in url or not isinstance(max_mb, int) or max_mb < 1:
        raise ValueError("repositories.url has to be https without a login, and max_mb a positive number")
    return Repositories(data_dir / "repositories", tuple(raw["allow"]), url.rstrip("/"), max_mb)
