"""The state of a git working copy, for work that is parked and taken up again. Read only.

A record names the commit and every path that differs from it, with mode and SHA-256. It holds no contents.
Git says which paths differ; the digests are taken from the files themselves.
"""

import hashlib
import hmac
import json
import os
import re
import stat
import subprocess
import tomllib
from pathlib import Path
from typing import Any

from techne.contract import ContractError

SCHEMA = "techne.worktree-v1"
FIELDS = {"schema", "repository", "branch", "commit", "changes", "changes_sha256", "next_verification"}
NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,62}")
OID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
MAX_CHANGES = 20_000
MAX_NEXT = 4000
MAX_NESTED = 4
TIMEOUT_S = 120
LOOPBACK = ("127.0.0.1", "::1", "localhost")


class _Moved(Exception):
    """The working copy changed while it was read."""


def load_repositories(path: Path) -> dict[str, Path]:
    try:
        raw = tomllib.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise ContractError("invalid_config", f"{path}: {exc}") from None
    found = raw.get("repositories")
    if set(raw) != {"repositories"} or not isinstance(found, dict) or not all(
            NAME.fullmatch(name) and isinstance(root, str) and Path(root).is_absolute() for name, root in found.items()):
        raise ContractError("invalid_config", f"{path}: only [repositories] with <name> = <absolute path>")
    return {name: Path(root) for name, root in found.items()}


def _git(root: Path, *arguments: str, stdin: bytes | None = None, missing_ok: bool = False) -> bytes | None:
    # No lock and so no refreshed index; no monitor program; modes count whatever the repository says.
    command = ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-c", "core.fileMode=true", "-C", str(root), *arguments]
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")} | {"LC_ALL": "C", "GIT_TERMINAL_PROMPT": "0"}
    try:
        done = subprocess.run(command, input=stdin, stdin=subprocess.DEVNULL if stdin is None else None,
                              capture_output=True, env=env, timeout=TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired):
        raise ContractError("git_failed", arguments[0]) from None
    if done.returncode:
        if missing_ok:
            return None
        raise ContractError("git_failed", f"{arguments[0]}: exit {done.returncode}")
    return done.stdout


def _read(root: Path, *arguments: str, stdin: bytes | None = None) -> bytes:
    return _git(root, *arguments, stdin=stdin) or b""


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _overlooked(root: Path) -> set[str]:
    """Changed files that ``git status`` keeps quiet about, because it was told to."""
    flagged = [os.fsdecode(row[2:]) for row in _read(root, "ls-files", "-v", "-z").split(b"\0")
               if row and (row[:1].islower() or row[:1] == b"S")]
    if not flagged:
        return set()
    index = {}
    for row in _read(root, "ls-files", "-s", "-z").split(b"\0"):
        if row:
            facts, _, raw_name = row.partition(b"\t")
            index[os.fsdecode(raw_name)] = facts.decode().split()[:2]
    changed = set()
    for name in flagged:
        path = root / name
        mode, oid = index[name]
        try:
            info = path.lstat()
        except (FileNotFoundError, NotADirectoryError):
            sparse = _read(root, "ls-files", "-v", "-z", "--", f":(literal){name}")[:1] == b"S"
            if not sparse:  # a sparse checkout leaves files out on purpose
                changed.add(name)
            continue
        if _mode(info) != mode:
            changed.add(name)
        elif stat.S_ISREG(info.st_mode):
            now = _read(root, "hash-object", f"--path={name}", "--stdin", stdin=path.read_bytes()).decode().strip()
            if now != oid:
                changed.add(name)
        elif stat.S_ISLNK(info.st_mode) and os.fsencode(os.readlink(path)) != _read(root, "cat-file", "blob", oid):
            changed.add(name)
    return changed


def _status(root: Path) -> dict[str, str | None]:
    """Every path that differs from the commit, with what the index alone holds of it."""
    paths: dict[str, str | None] = {}
    for row in _read(root, "status", "--porcelain=v2", "-z", "--untracked-files=all", "--no-renames",
                     "--ignore-submodules=none").split(b"\0"):
        kind = row[:1]
        if kind == b"?":
            paths[os.fsdecode(row[2:])] = None
        elif kind == b"1":  # 1 XY sub mH mI mW hH hI path
            part = row.split(b" ", 8)
            only_staged = part[1][:1] != b"." and part[1][1:2] != b"."
            paths[os.fsdecode(part[8])] = _digest([part[4].decode(), part[7].decode()]) if only_staged else None
        elif kind == b"u":  # u XY sub m1 m2 m3 mW h1 h2 h3 path
            part = row.split(b" ", 10)
            paths[os.fsdecode(part[10])] = _digest([p.decode() for p in (*part[3:6], *part[7:10])])
    for name in _overlooked(root):
        paths.setdefault(name, None)
    if len(paths) > MAX_CHANGES:
        raise ContractError("too_many_changes", f"over {MAX_CHANGES} files; ignore what is generated")
    return paths


def _mode(info: os.stat_result) -> str:
    if stat.S_ISLNK(info.st_mode):
        return "120000"
    return "100755" if info.st_mode & 0o100 else "100644"


def _entry(root: Path, name: str, staged: str | None, nested: int) -> dict[str, Any]:
    path = root / name
    row: dict[str, Any] = {"path": name.rstrip("/"), "mode": None, "sha256": None}  # neither: the file is gone
    try:
        info = path.lstat()
        if stat.S_ISDIR(info.st_mode):
            if not (path / ".git").exists() or nested >= MAX_NESTED:
                raise ContractError("unreadable_change", name)
            _, commit, changes = _state(path, nested + 1)
            row.update({"mode": "160000", "sha256": _digest([commit, changes])})
        elif stat.S_ISLNK(info.st_mode):
            row.update({"mode": "120000", "sha256": hashlib.sha256(os.fsencode(os.readlink(path))).hexdigest()})
        elif stat.S_ISREG(info.st_mode):
            with path.open("rb") as handle:
                row.update({"mode": _mode(info), "sha256": hashlib.file_digest(handle, "sha256").hexdigest()})
            after = path.lstat()
            if (after.st_mtime_ns, after.st_size, after.st_ino) != (info.st_mtime_ns, info.st_size, info.st_ino):
                raise _Moved
        else:
            raise ContractError("unreadable_change", name)
    except (FileNotFoundError, NotADirectoryError):
        pass
    except OSError:
        raise ContractError("unreadable_change", name) from None
    if staged is not None:
        row["staged"] = staged
    return row


def _state(root: Path, nested: int = 0) -> tuple[str | None, str | None, list[dict[str, Any]]]:
    head = _git(root, "rev-parse", "--verify", "--quiet", "HEAD^{commit}", missing_ok=True)
    branch = _git(root, "symbolic-ref", "--quiet", "--short", "HEAD", missing_ok=True)
    status = _status(root)
    changes = sorted((_entry(root, name, staged, nested) for name, staged in status.items()), key=lambda r: str(r["path"]))
    if _status(root) != status or _git(root, "rev-parse", "--verify", "--quiet", "HEAD^{commit}", missing_ok=True) != head:
        raise _Moved
    return os.fsdecode(branch).strip() if branch else None, head.decode().strip() if head else None, changes


def _root(repositories: dict[str, Path], name: Any) -> Path:
    if not isinstance(name, str) or name not in repositories:
        raise ContractError("repository_not_configured", str(name)[:80])
    root = repositories[name]
    top = _git(root, "rev-parse", "--show-toplevel", missing_ok=True) if root.is_dir() else None
    if top is None or Path(os.fsdecode(top).rstrip("\n")).resolve() != root.resolve():
        raise ContractError("not_a_working_copy", name)
    return root


def park(repositories: dict[str, Path], name: Any, next_verification: Any = "") -> dict[str, Any]:
    if not isinstance(next_verification, str) or len(next_verification) > MAX_NEXT:
        raise ContractError("invalid_verification_command", f"text of at most {MAX_NEXT} characters")
    root = _root(repositories, name)
    for _ in range(3):
        try:
            branch, commit, changes = _state(root)
            break
        except _Moved:
            continue
    else:
        raise ContractError("worktree_is_changing", str(name))
    return {"schema": SCHEMA, "repository": name, "branch": branch, "commit": commit, "changes": changes,
            "changes_sha256": _digest(changes), "next_verification": next_verification}


def _checked(record: Any) -> dict[str, Any]:
    def text(value: Any) -> bool:
        return value is None or isinstance(value, str)

    good = isinstance(record, dict) and set(record) == FIELDS and record["schema"] == SCHEMA \
        and text(record["branch"]) and isinstance(record["next_verification"], str) \
        and (record["commit"] is None or (isinstance(record["commit"], str) and OID.fullmatch(record["commit"]))) \
        and isinstance(record["changes"], list) and all(
            isinstance(row, dict) and {"path", "mode", "sha256"} <= set(row) <= {"path", "mode", "sha256", "staged"}
            and isinstance(row["path"], str) and all(text(v) for v in row.values()) for row in record["changes"])
    if not good or _digest(record["changes"]) != record["changes_sha256"]:
        raise ContractError("invalid_record", "not a complete record of techne worktree park")
    return dict(record)


def compare(repositories: dict[str, Path], record: Any) -> dict[str, Any]:
    """What is different from ``record``. The verification command comes back as the text it was; it is not run."""
    parked = _checked(record)
    now = park(repositories, parked["repository"], parked["next_verification"])
    differences: list[dict[str, Any]] = [
        {"kind": kind, "parked": parked[kind], "now": now[kind]} for kind in ("branch", "commit") if parked[kind] != now[kind]]
    if parked["commit"] != now["commit"]:
        names = None
        if parked["commit"] and now["commit"]:
            names = _git(_root(repositories, now["repository"]), "diff-tree", "-r", "-z", "--name-only", "--no-renames",
                         parked["commit"], now["commit"], missing_ok=True)
        if names is None:
            differences.append({"kind": "history", "detail": "the parked commit is not in this repository"})
        else:
            differences += [{"kind": "committed", "path": os.fsdecode(n)} for n in names.split(b"\0") if n]
    before, after = ({row["path"]: row for row in state["changes"]} for state in (parked, now))
    for path in sorted(before.keys() | after.keys()):
        if before.get(path) != after.get(path):
            change = "new" if path not in before else "gone" if path not in after else "changed"
            differences.append({"kind": "file", "path": path, "change": change})
    return {"schema": "techne.worktree-comparison-v1", "same": not differences, "differences": differences, "now": now,
            "next_verification": parked["next_verification"]}


def application(repositories: dict[str, Path], bearer: str) -> Any:
    """Both as MCP tools behind a bearer token."""
    import asyncio

    from mcp.server.fastmcp import FastMCP
    from mcp.server.transport_security import TransportSecuritySettings

    # A browser cannot get past the bearer token, so the check of the Host header adds nothing.
    server = FastMCP("techne-worktree", stateless_http=True, json_response=True,
                     transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))

    async def answer(work: Any, *arguments: Any) -> dict[str, Any]:
        try:
            found: dict[str, Any] = await asyncio.to_thread(work, repositories, *arguments)
            return found
        except ContractError as exc:
            return {"error": {"code": exc.code, "detail": exc.detail}}

    @server.tool()
    async def park_state(repository: str, next_verification: str = "") -> dict[str, Any]:
        """Branch, commit and digests of every uncommitted change of a configured working copy. Reads only."""
        return await answer(park, repository, next_verification)

    @server.tool()
    async def compare_state(record: dict[str, Any]) -> dict[str, Any]:
        """What differs now from a record of park_state. Reads only, runs nothing."""
        return await answer(compare, record)

    inner = server.streamable_http_app()

    async def guarded(scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            sent = dict(scope["headers"]).get(b"authorization", b"")
            if not hmac.compare_digest(sent, f"Bearer {bearer}".encode()):
                await send({"type": "http.response.start", "status": 401, "headers": [(b"content-type", b"application/json")]})
                await send({"type": "http.response.body", "body": b'{"error":{"code":"not_authorized"}}'})
                return
        await inner(scope, receive, send)
    return guarded


def serve(repositories: dict[str, Path], bearer: str, host: str, port: int, certfile: str | None = None,
          keyfile: str | None = None, client_ca: str | None = None) -> None:
    import ssl

    import uvicorn

    if host not in LOOPBACK and not (certfile and keyfile and client_ca):
        raise ContractError("unauthenticated_listener", "an address other than loopback needs --certfile, --keyfile and --client-ca")
    uvicorn.run(application(repositories, bearer), host=host, port=port, server_header=False, ssl_certfile=certfile,
                ssl_keyfile=keyfile, ssl_ca_certs=client_ca,
                ssl_cert_reqs=ssl.CERT_REQUIRED if client_ca else ssl.CERT_NONE)
