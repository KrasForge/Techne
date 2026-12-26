"""Sandboxed headless Cognitive LSP multiplexer (`TECHNE-120`, ADR-0014 / ADR-0016).

Manages on-demand Bubblewrap-fenced language servers (`rust-analyzer`, `clangd`,
`pyright`, `jdtls`, `tsserver`, `slang`) scoped to `praxis-cells.slice` with strict
`<= 180 s` idle eviction so 16 GB compact hosts never accumulate zombie RSS.
"""

from __future__ import annotations

import contextlib
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from techne.contract import ContractError

DEFAULT_SLICE_NAME = "praxis-cells.slice"
MAX_IDLE_EVICTION_SECONDS = 180.0
DEFAULT_IDLE_EVICTION_SECONDS = 180.0
DEFAULT_MAX_ACTIVE_SERVERS = 4
DEFAULT_MEMORY_MAX_MIB = 1024

LSP_BASE_ENV: dict[str, str] = {
    "PATH": "/usr/local/bin:/usr/bin:/bin",
    "HOME": "/tmp",
    "LANG": "C.UTF-8",
    "TMPDIR": "/tmp",
}


@dataclass(frozen=True)
class LspServerSpec:
    """Declarative specification for one headless language server."""

    language: str
    server_name: str
    argv: tuple[str, ...]
    extensions: tuple[str, ...]
    slice_name: str = DEFAULT_SLICE_NAME
    memory_max_mib: int = DEFAULT_MEMORY_MAX_MIB


LSP_SERVER_SPECS: Mapping[str, LspServerSpec] = {
    "rust": LspServerSpec(
        language="rust",
        server_name="rust-analyzer",
        argv=("rust-analyzer",),
        extensions=(".rs",),
        memory_max_mib=1536,
    ),
    "c": LspServerSpec(
        language="c",
        server_name="clangd",
        argv=("clangd", "--background-index=false", "--log=error"),
        extensions=(".c", ".h"),
        memory_max_mib=1024,
    ),
    "cpp": LspServerSpec(
        language="cpp",
        server_name="clangd",
        argv=("clangd", "--background-index=false", "--log=error"),
        extensions=(".cc", ".cpp", ".cxx", ".hh", ".hpp", ".hxx"),
        memory_max_mib=1024,
    ),
    "python": LspServerSpec(
        language="python",
        server_name="pyright",
        argv=("pyright-langserver", "--stdio"),
        extensions=(".py", ".pyi"),
        memory_max_mib=768,
    ),
    "java": LspServerSpec(
        language="java",
        server_name="jdtls",
        argv=("jdtls",),
        extensions=(".java",),
        memory_max_mib=1536,
    ),
    "typescript": LspServerSpec(
        language="typescript",
        server_name="tsserver",
        argv=("typescript-language-server", "--stdio"),
        extensions=(".ts", ".tsx", ".js", ".jsx"),
        memory_max_mib=768,
    ),
    "systemverilog": LspServerSpec(
        language="systemverilog",
        server_name="slang",
        argv=("slang-server", "--stdio"),
        extensions=(".sv", ".svh", ".v"),
        memory_max_mib=768,
    ),
}

SERVER_NAME_TO_LANGUAGE: Mapping[str, str] = {
    "rust-analyzer": "rust",
    "clangd": "cpp",
    "pyright": "python",
    "jdtls": "java",
    "tsserver": "typescript",
    "slang": "systemverilog",
}


class ProcessLike(Protocol):
    """Minimal process handle interface for deterministic testing and real subprocesses."""

    @property
    def pid(self) -> int: ...

    def poll(self) -> int | None: ...

    def terminate(self) -> None: ...

    def kill(self) -> None: ...

    def wait(self, timeout: float | None = None) -> int: ...


ProcessFactory = Callable[[list[str], Path, dict[str, str]], ProcessLike]


@dataclass
class LspDaemonHandle:
    """Live or reaped handle for one sandboxed LSP server instance."""

    language: str
    server_name: str
    workspace: Path
    slice_name: str
    command: tuple[str, ...]
    process: ProcessLike
    started_at: float
    last_used_at: float
    reaped: bool = False

    @property
    def pid(self) -> int:
        return self.process.pid

    def is_alive(self) -> bool:
        return not self.reaped and self.process.poll() is None


@dataclass(frozen=True)
class LspEvictionRecord:
    """Zero-content audit record emitted whenever an LSP daemon is reaped."""

    language: str
    server_name: str
    pid: int
    slice_name: str
    reason: str
    idle_seconds: float
    terminated_cleanly: bool


def resolve_language_spec(language_or_server: str) -> LspServerSpec:
    """Resolve a canonical language key or server binary name to its ``LspServerSpec``."""
    key = language_or_server.strip().lower()
    if key in LSP_SERVER_SPECS:
        return LSP_SERVER_SPECS[key]
    mapped = SERVER_NAME_TO_LANGUAGE.get(key)
    if mapped is not None:
        return LSP_SERVER_SPECS[mapped]
    raise ContractError("unsupported_lsp_language", language_or_server)


def build_bwrap_command(
    language_or_server: str,
    workspace: Path,
    *,
    slice_name: str = DEFAULT_SLICE_NAME,
    extra_ro_binds: Sequence[Path] = (),
    use_systemd_scope: bool = False,
) -> list[str]:
    """Build a network- and PID-unshared Bubblewrap launch command for a language server.

    Always emits ``bwrap --unshare-net --unshare-pid --die-with-parent`` with read-only
    system paths, private ``/tmp``, and the target workspace bound read-write.
    """
    if slice_name != DEFAULT_SLICE_NAME:
        raise ContractError("invalid_lsp_slice", f"LSP servers must run in {DEFAULT_SLICE_NAME}, got {slice_name!r}")
    spec = resolve_language_spec(language_or_server)
    ws = workspace.resolve()
    ws_str = str(ws)

    cmd: list[str] = []
    if use_systemd_scope:
        cmd.extend([
            "systemd-run",
            "--user",
            "--scope",
            f"--slice={slice_name}",
            "-p",
            f"MemoryMax={spec.memory_max_mib}M",
            "--",
        ])

    cmd.extend([
        "bwrap",
        "--unshare-net",
        "--unshare-pid",
        "--die-with-parent",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--tmpfs",
        "/tmp",
        "--ro-bind",
        "/usr",
        "/usr",
    ])
    for sys_dir in ("/bin", "/lib", "/lib64", "/etc"):
        if Path(sys_dir).exists():
            cmd.extend(["--ro-bind", sys_dir, sys_dir])
    for ro_path in extra_ro_binds:
        resolved = ro_path.resolve()
        cmd.extend(["--ro-bind", str(resolved), str(resolved)])

    cmd.extend([
        "--bind",
        ws_str,
        ws_str,
        "--chdir",
        ws_str,
        "--",
        *spec.argv,
    ])
    return cmd


def _default_process_factory(argv: list[str], cwd: Path, env: dict[str, str]) -> ProcessLike:
    return subprocess.Popen(
        argv,
        cwd=str(cwd),
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )


class HeadlessLspMultiplexer:
    """On-demand Bubblewrap-fenced headless LSP daemon manager with strict `<= 180 s` idle eviction."""

    def __init__(
        self,
        *,
        idle_eviction_seconds: float = DEFAULT_IDLE_EVICTION_SECONDS,
        slice_name: str = DEFAULT_SLICE_NAME,
        max_active_servers: int = DEFAULT_MAX_ACTIVE_SERVERS,
        clock: Callable[[], float] = time.monotonic,
        process_factory: ProcessFactory | None = None,
        terminate_timeout: float = 2.0,
        use_systemd_scope: bool = False,
        extra_ro_binds: Sequence[Path] = (),
        environment: Mapping[str, str] | None = None,
    ) -> None:
        if idle_eviction_seconds <= 0 or idle_eviction_seconds > MAX_IDLE_EVICTION_SECONDS:
            raise ContractError(
                "invalid_idle_eviction_seconds",
                f"idle_eviction_seconds must be in (0, {MAX_IDLE_EVICTION_SECONDS}], got {idle_eviction_seconds}",
            )
        if slice_name != DEFAULT_SLICE_NAME:
            raise ContractError(
                "invalid_lsp_slice",
                f"LSP multiplexer must be scoped to {DEFAULT_SLICE_NAME}, got {slice_name!r}",
            )
        if max_active_servers < 1:
            raise ContractError("invalid_max_active_servers", str(max_active_servers))

        self.idle_eviction_seconds = float(idle_eviction_seconds)
        self.slice_name = slice_name
        self.max_active_servers = max_active_servers
        self._clock = clock
        self._process_factory = process_factory or _default_process_factory
        self._terminate_timeout = terminate_timeout
        self.use_systemd_scope = use_systemd_scope
        self.extra_ro_binds = tuple(extra_ro_binds)
        self.environment = {**LSP_BASE_ENV, **(dict(environment) if environment else {})}
        self._handles: dict[tuple[str, Path], LspDaemonHandle] = {}
        self.eviction_history: list[LspEvictionRecord] = []

    def __enter__(self) -> HeadlessLspMultiplexer:
        return self

    def __exit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> None:
        self.shutdown_all()

    @property
    def active_count(self) -> int:
        return len(self._handles)

    def build_command(self, language_or_server: str, workspace: Path) -> list[str]:
        return build_bwrap_command(
            language_or_server,
            workspace,
            slice_name=self.slice_name,
            extra_ro_binds=self.extra_ro_binds,
            use_systemd_scope=self.use_systemd_scope,
        )

    def acquire(self, language_or_server: str, workspace: Path) -> LspDaemonHandle:
        """Return a live fenced daemon for ``(language, workspace)``, reaping idle daemons first."""
        now = self._clock()
        self.evict_idle(now=now)

        spec = resolve_language_spec(language_or_server)
        ws = workspace.resolve()
        key = (spec.language, ws)
        existing = self._handles.get(key)
        if existing is not None:
            if existing.is_alive():
                existing.last_used_at = now
                return existing
            self._reap_handle(key, existing, reason="exited", now=now)

        # Enforce active server cap via LRU eviction so 16 GB compact hosts stay bounded.
        while len(self._handles) >= self.max_active_servers:
            lru_key, lru_handle = min(self._handles.items(), key=lambda item: item[1].last_used_at)
            self._reap_handle(lru_key, lru_handle, reason="lru_capacity", now=now)

        cmd = self.build_command(spec.language, ws)
        proc = self._process_factory(cmd, ws, dict(self.environment))
        handle = LspDaemonHandle(
            language=spec.language,
            server_name=spec.server_name,
            workspace=ws,
            slice_name=self.slice_name,
            command=tuple(cmd),
            process=proc,
            started_at=now,
            last_used_at=now,
        )
        self._handles[key] = handle
        return handle

    def touch(self, language_or_server: str, workspace: Path) -> bool:
        """Refresh the idle timestamp for an active daemon; returns False if absent or dead."""
        spec = resolve_language_spec(language_or_server)
        key = (spec.language, workspace.resolve())
        handle = self._handles.get(key)
        if handle is None or not handle.is_alive():
            return False
        handle.last_used_at = self._clock()
        return True

    def evict_idle(self, *, now: float | None = None) -> list[LspEvictionRecord]:
        """Reap any daemon whose idle age >= ``idle_eviction_seconds`` or that has already exited."""
        current = self._clock() if now is None else now
        evicted: list[LspEvictionRecord] = []
        for key, handle in list(self._handles.items()):
            idle = max(current - handle.last_used_at, 0.0)
            if handle.process.poll() is not None:
                evicted.append(self._reap_handle(key, handle, reason="exited", now=current))
            elif idle >= self.idle_eviction_seconds:
                evicted.append(self._reap_handle(key, handle, reason="idle_timeout", now=current))
        return evicted

    def release(self, language_or_server: str, workspace: Path) -> LspEvictionRecord | None:
        """Explicitly terminate and reap one daemon handle."""
        spec = resolve_language_spec(language_or_server)
        key = (spec.language, workspace.resolve())
        handle = self._handles.get(key)
        if handle is None:
            return None
        return self._reap_handle(key, handle, reason="explicit_release", now=self._clock())

    def shutdown_all(self) -> list[LspEvictionRecord]:
        """Terminate and reap all managed daemons."""
        now = self._clock()
        records: list[LspEvictionRecord] = []
        for key, handle in list(self._handles.items()):
            records.append(self._reap_handle(key, handle, reason="shutdown", now=now))
        return records

    def status(self) -> list[dict[str, Any]]:
        """Return zero-content metadata snapshots for all currently managed servers."""
        now = self._clock()
        rows: list[dict[str, Any]] = []
        for (_lang, _ws), handle in sorted(self._handles.items(), key=lambda kv: (kv[0][0], str(kv[0][1]))):
            rows.append({
                "language": handle.language,
                "server_name": handle.server_name,
                "slice_name": handle.slice_name,
                "pid": handle.pid,
                "alive": handle.is_alive(),
                "idle_seconds": round(max(now - handle.last_used_at, 0.0), 3),
                "idle_eviction_seconds": self.idle_eviction_seconds,
            })
        return rows

    def _reap_handle(
        self,
        key: tuple[str, Path],
        handle: LspDaemonHandle,
        *,
        reason: str,
        now: float,
    ) -> LspEvictionRecord:
        self._handles.pop(key, None)
        terminated_cleanly = True
        if not handle.reaped:
            proc = handle.process
            if proc.poll() is None:
                with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                    proc.terminate()
                try:
                    proc.wait(timeout=self._terminate_timeout)
                except Exception:
                    terminated_cleanly = False
                    with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                        proc.kill()
                    with contextlib.suppress(Exception):
                        proc.wait(timeout=self._terminate_timeout)
            else:
                with contextlib.suppress(Exception):
                    proc.wait(timeout=0.0)
            handle.reaped = True

        record = LspEvictionRecord(
            language=handle.language,
            server_name=handle.server_name,
            pid=handle.pid,
            slice_name=handle.slice_name,
            reason=reason,
            idle_seconds=round(max(now - handle.last_used_at, 0.0), 3),
            terminated_cleanly=terminated_cleanly,
        )
        self.eviction_history.append(record)
        return record
