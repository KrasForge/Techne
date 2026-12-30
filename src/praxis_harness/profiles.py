"""Declarative specialist profiles (TECHNE-209) and playbook files (``playbook_api = "v1"``).

``profiles/<name>.toml`` names a pinned playbook, the exact MCP tools (``scopes``), the phases that split them,
and hard limits. A process picks one with ``metadata.harness.profile``. A profile never grants anything: the
tools a run can reach are those in the kernel's grant and in the profile and in the current phase.

With ``playbook_api = "v1"`` the file also declares its inputs, the schema of its result, a critic and depths.
A run that names a depth is a mission: it needs the inputs, and only a result that fits the schema and that the
critic accepts is a success. A playbook without depths is always run that way.

An older version stays usable as ``<name>@<version>.toml``: a run that started with it goes on with it.
"""

import hashlib
import json
import math
import re
import tomllib
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from praxis_harness.fanout import OutputError, validator
from praxis_harness.limits import LimitError, Limits
from praxis_harness.playbooks import MAX_BYTES, NAME, Playbook
from praxis_harness.tools import TOOL_SCHEMAS

SCOPE = re.compile(r"[a-z0-9][a-z0-9-]*/[a-z0-9][a-z0-9_]*")
COMMAND = re.compile(r"/[a-z][a-z-]{0,30}")
INPUT = re.compile(r"[a-z][a-z0-9_]{0,62}")
PLAYBOOK_API = "v1"
CATALOGUE_SCHEMA = "techne.catalogue-v1"
DEPTHS = ("recon", "deep", "campaign")
MAX_SUBAGENTS = 12  # Praxis allows 16 children, and up to three reviews are children too
TOOLS = frozenset(str(t["name"]) for t in TOOL_SCHEMAS)
KINDS: dict[str, tuple[type, ...]] = {"string": (str,), "integer": (int,), "number": (int, float), "boolean": (bool,),
                                      "json": (str, int, float, bool, list, dict, type(None))}
REQUIRED = frozenset({"name", "version", "task_class", "description", "playbook", "scopes"})
OPTIONAL = frozenset({"phases", "first_phase", "limits"})
V1 = frozenset({"playbook_api", "command", "tools", "inputs", "result", "critic", "depths"})


class ProfileError(ValueError):
    """``code`` is what a process is refused with; ``reason`` says what is wrong with a file."""

    def __init__(self, code: str, detail: str = "", reason: str = ""):
        self.code = code
        self.detail = detail
        self.reason = reason or code
        super().__init__(": ".join(part for part in (code, reason, detail) if part))


@dataclass(frozen=True)
class InputSpec:
    """One declared input. The names of the fields are those of Praxis workflow files."""

    name: str
    type: str
    description: str
    required: bool = True
    default: Any = None
    choices: tuple[Any, ...] = ()
    max_length: int = 65536

    def check(self, value: Any) -> None:
        good = type(value) in KINDS[self.type] and not (isinstance(value, float) and not math.isfinite(value))
        if not good or (isinstance(value, str) and len(value) > self.max_length) \
                or (self.choices and not any(type(c) is type(value) and c == value for c in self.choices)):
            raise ProfileError("invalid_input", self.name)

    def describe(self) -> dict[str, Any]:
        view = {"name": self.name, "type": self.type, "description": self.description, "required": self.required}
        if not self.required:
            view["default"] = self.default
        if self.choices:
            view["choices"] = list(self.choices)
        if self.type == "string":
            view["max_length"] = self.max_length
        return view


@dataclass(frozen=True)
class Depth:
    limits: Limits
    subagents: int

    def to_dict(self) -> dict[str, Any]:
        return {**self.limits.to_dict(), "subagents": self.subagents}


@dataclass(frozen=True)
class Critic:
    playbook: Playbook
    scopes: tuple[str, ...] = ()


@dataclass(frozen=True)
class Profile:
    name: str
    version: str
    task_class: str
    description: str
    playbook: Playbook
    scopes: tuple[str, ...]  # "<server>/<tool>": single tools only
    phases: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    first_phase: str | None = None
    limits: Limits = Limits()
    sha256: str = ""  # of the file, which pins everything it names
    api: str | None = None
    command: str | None = None
    tools: frozenset[str] = TOOLS  # which of the fixed tools of a run it may use
    inputs: tuple[InputSpec, ...] = ()
    result: Mapping[str, Any] | None = None
    critic: Critic | None = None
    depths: Mapping[str, Depth] = field(default_factory=dict)

    @property
    def ref(self) -> str:
        return f"sha256:{self.sha256}"

    @property
    def servers(self) -> tuple[str, ...]:
        return tuple(sorted({s.split("/")[0] for s in self.scopes}))

    def capabilities(self) -> list[dict[str, Any]]:
        """The least authority a kernel has to grant for this profile."""
        return [{"resource": "executor", "actions": ["execute"], "scope": f"mcp:{scope}"} for scope in self.scopes]

    def complete(self, given: Mapping[str, Any]) -> dict[str, Any]:
        """The inputs of a mission with their defaults, or an error that names the input."""
        unknown = sorted(set(given) - {spec.name for spec in self.inputs})
        if unknown:
            raise ProfileError("unknown_input", str(unknown[0])[:80])
        values = {}
        for spec in self.inputs:
            if spec.name in given:
                spec.check(given[spec.name])
            elif spec.required:
                raise ProfileError("missing_input", spec.name)
            values[spec.name] = given.get(spec.name, spec.default)
        return values

    def describe(self) -> dict[str, Any]:
        """What a client needs to offer this playbook and to submit it to Praxis."""
        return {"name": self.name, "version": self.version, "digest": self.ref, "description": self.description,
                "command": self.command, "inputs": [spec.describe() for spec in self.inputs],
                "depths": {name: self.depths[name].to_dict() for name in DEPTHS if name in self.depths},
                "phases": list(self.phases), "result": self.result, "critic": self.critic is not None,
                "capabilities": self.capabilities(),
                "submit": {"executor": "harness", "metadata": {"harness": {
                    "profile": self.name, "profile_sha256": self.ref, "task_class": self.task_class}}}}


def _beside(path: Path, pin: Any, what: str) -> tuple[bytes, str]:
    """A file next to the profile, with the digest the profile pins."""
    if not isinstance(pin, dict) or set(pin) != {"path", "sha256"} or not isinstance(pin["path"], str):
        raise ProfileError("invalid_profile", f"{path.name}: {what} needs path and sha256", "invalid_value")
    source = (path.parent / pin["path"]).resolve()
    if path.parent.resolve() not in source.parents:
        raise ProfileError("invalid_profile", f"{path.name}: the {what} must be next to the profile", "file_outside")
    try:
        raw = source.read_bytes()
    except OSError:
        raise ProfileError("invalid_profile", f"{path.name}: {what} unreadable", "unreadable_file") from None
    digest = hashlib.sha256(raw).hexdigest()
    if digest != pin["sha256"]:
        raise ProfileError("invalid_profile", f"{path.name}: {what} digest is {digest}", "digest_mismatch")
    if len(raw) > MAX_BYTES:
        raise ProfileError("invalid_profile", f"{path.name}: {what} over {MAX_BYTES} bytes", "file_too_large")
    return raw, digest


def _inputs(raw: Any, bad: Any) -> tuple[InputSpec, ...]:
    if not isinstance(raw, dict):
        raise bad("invalid_value", "inputs must be a table")
    specs = []
    for name, entry in raw.items():
        known = {"type", "description", "required", "default", "choices", "max_length"}
        if not INPUT.fullmatch(name) or name.startswith("harness_") or not isinstance(entry, dict):
            raise bad("invalid_input", f"inputs.{name}")
        if set(entry) - known:
            raise bad("unknown_key", f"inputs.{name}.{sorted(set(entry) - known)[0]}")
        choices, length = entry.get("choices", []), entry.get("max_length", 65536)
        if entry.get("type") not in KINDS or not isinstance(entry.get("description"), str) or not entry["description"] \
                or type(entry.get("required", True)) is not bool or not isinstance(choices, list) \
                or type(length) is not int or not 0 < length <= 1_000_000:
            raise bad("invalid_input", f"inputs.{name}")
        spec = InputSpec(name, entry["type"], entry["description"], entry.get("required", True), entry.get("default"),
                         tuple(choices), length)
        try:
            for value in choices:
                InputSpec(name, spec.type, "", max_length=length).check(value)
            if "default" in entry:
                spec.check(spec.default)
        except ProfileError:
            raise bad("invalid_input", f"inputs.{name}") from None
        if "default" in entry and spec.required:
            raise bad("invalid_input", f"inputs.{name}: a required input has no default")
        specs.append(spec)
    return tuple(specs)


def _depths(raw: Any, bad: Any) -> dict[str, Depth]:
    if not isinstance(raw, dict) or set(raw) - set(DEPTHS):
        raise bad("unknown_depth", "depths are recon, deep and campaign")
    depths = {}
    for name, entry in raw.items():
        entry = dict(entry) if isinstance(entry, dict) else {}
        subagents = entry.pop("subagents", None)
        try:
            limits = Limits.parse(entry)
        except LimitError:
            raise bad("invalid_limits", f"depths.{name}") from None
        if type(subagents) is not int or not 0 <= subagents <= MAX_SUBAGENTS \
                or limits.input_tokens is None or limits.wall_seconds is None:
            raise bad("invalid_limits", f"depths.{name} needs input_tokens, wall_seconds and subagents")
        depths[name] = Depth(limits, subagents)
    return depths


def load_profile(path: Path) -> Profile:
    def bad(reason: str, detail: str) -> ProfileError:
        return ProfileError("invalid_profile", f"{path.name}: {detail}", reason)

    try:
        source = path.read_bytes()
        raw = tomllib.loads(source.decode())
    except OSError as exc:
        raise bad("unreadable_file", str(exc)) from None
    except ValueError as exc:
        raise bad("invalid_toml", str(exc)) from None
    api = raw.get("playbook_api")
    if "playbook_api" in raw and api != PLAYBOOK_API:
        raise bad("unsupported_playbook_api", f'playbook_api must be "{PLAYBOOK_API}"')
    unknown = set(raw) - REQUIRED - OPTIONAL - (V1 if api else frozenset())
    if unknown:
        raise bad("unknown_key", sorted(unknown)[0])
    if REQUIRED - set(raw):
        raise bad("missing_key", sorted(REQUIRED - set(raw))[0])
    if not all(isinstance(raw[k], str) and raw[k] for k in ("name", "version", "task_class", "description")):
        raise bad("invalid_value", "name, version, task_class and description are strings")
    if path.stem not in (raw["name"], f"{raw['name']}@{raw['version']}") or not NAME.fullmatch(raw["name"]):
        raise bad("invalid_name", "name must be the file's name")
    scopes, phases = raw["scopes"], raw.get("phases", {})
    if not isinstance(scopes, list) or not (scopes or api) or len({str(s) for s in scopes}) != len(scopes) \
            or not all(isinstance(s, str) and SCOPE.fullmatch(s) for s in scopes):
        raise bad("invalid_scope", "scopes must be distinct <server>/<tool> names, without wildcards")
    if not isinstance(phases, dict) or not all(isinstance(p, list) and p for p in phases.values()):
        raise bad("invalid_value", "a phase is a list of tools")
    for name, tools in phases.items():
        if outside := [t for t in tools if t not in scopes]:
            raise bad("tool_outside_scopes", f"phases.{name}: {outside[0]}")
    if phases and set().union(*phases.values()) != set(scopes):
        raise bad("scope_in_no_phase", sorted(set(scopes) - set().union(*phases.values()))[0])
    first = raw.get("first_phase")
    if (first is None) != (not phases) or (phases and first not in phases):
        raise bad("unknown_phase", "first_phase must name a phase")
    text, digest = _beside(path, raw["playbook"], "playbook")
    try:
        playbook = Playbook(raw["name"], raw["version"], digest, text.decode())
    except UnicodeDecodeError:
        raise bad("invalid_value", "playbook is not UTF-8") from None
    try:
        limits = Limits.parse(raw.get("limits"))
    except LimitError:
        raise bad("invalid_limits", "limits") from None

    command, tools, result, critic = raw.get("command"), raw.get("tools", sorted(TOOLS)), None, None
    if command is not None and (not isinstance(command, str) or not COMMAND.fullmatch(command)):
        raise bad("invalid_value", "command must look like /research")
    if not isinstance(tools, list) or not all(isinstance(t, str) for t in tools) or set(tools) - TOOLS:
        raise bad("unknown_tool", "tools may only name the fixed tools of a run")
    if "result" in raw:
        try:
            result = json.loads(_beside(path, raw["result"], "result schema")[0])
            validator(result)
        except (OutputError, ValueError) as exc:
            if isinstance(exc, ProfileError):
                raise
            raise bad("invalid_result_schema", "result") from None
    if "critic" in raw:
        entry = raw["critic"]
        if not isinstance(entry, dict) or set(entry) - {"playbook", "scopes"} or "playbook" not in entry:
            raise bad("unknown_key" if isinstance(entry, dict) and "playbook" in entry else "missing_key",
                      "critic has playbook and scopes")
        own = entry.get("scopes", [])
        if not isinstance(own, list) or any(s not in scopes for s in own):
            raise bad("tool_outside_scopes", "critic.scopes")
        if result is None:
            raise bad("missing_key", "a critic needs a result schema")
        text, digest = _beside(path, entry["playbook"], "critic playbook")
        critic = Critic(Playbook(f"{raw['name']}-critic", raw["version"], digest, text.decode(errors="replace")),
                        tuple(sorted(own)))
    return Profile(raw["name"], raw["version"], raw["task_class"], raw["description"], playbook, tuple(sorted(scopes)),
                   {k: tuple(v) for k, v in phases.items()}, first, limits, hashlib.sha256(source).hexdigest(), api,
                   command, frozenset(tools), _inputs(raw.get("inputs", {}), bad), result, critic,
                   _depths(raw.get("depths", {}), bad))


class ProfileLibrary:
    def __init__(self, profiles: Iterable[Profile] = (), older: Iterable[Profile] = ()):
        self.profiles = {p.name: p for p in profiles}
        self.versions = {p.sha256: p for p in (*older, *self.profiles.values())}
        commands = [p.command for p in self.profiles.values() if p.command]
        if len(set(commands)) != len(commands):
            twice = next(c for c in commands if commands.count(c) > 1)
            raise ProfileError("invalid_profile", twice, "command_in_use")

    @classmethod
    def load(cls, directory: Path | None) -> "ProfileLibrary":
        if directory is None:
            return cls()
        if not directory.is_dir():
            raise ProfileError("invalid_profile", f"{directory} is not a directory")
        files = sorted(directory.glob("*.toml"))
        return cls((load_profile(p) for p in files if "@" not in p.stem), [load_profile(p) for p in files if "@" in p.stem])

    def resolve(self, name: Any, ref: Any = None) -> Profile | None:
        """The installed profile of this name, or exactly the version with the digest ``ref``."""
        if name is None:
            return None
        if ref is not None:
            pinned = self.versions.get(ref.removeprefix("sha256:")) if isinstance(ref, str) else None
            if pinned is None or pinned.name != name:
                raise ProfileError("profile_version_not_installed", str(name)[:80])
            return pinned
        if not isinstance(name, str) or name not in self.profiles:
            raise ProfileError("profile_not_found", str(name)[:80])
        return self.profiles[name]

    def catalogue(self, servers: Collection[str] | None = None, repositories: Sequence[str] = (),
                  granted: Collection[str] | None = None) -> dict[str, Any]:
        """With ``servers``, the tool servers of a worker, each entry says which it lacks there: one that is
        not connected, or whose tools are not all in ``granted``, what the host allows a run at most. ``repositories``: the names
        that a playbook with the files of a workspace may ask for."""
        entries = []
        for _, profile in sorted(self.profiles.items()):
            if profile.api is None:
                continue
            entry = profile.describe()
            if servers is not None:
                entry["missing"] = sorted({scope.split("/", 1)[0] for scope in profile.scopes
                                           if scope.split("/", 1)[0] not in servers or granted is not None and scope not in granted})
                entry["repositories"] = list(repositories) if "workspace_fs" in profile.tools else []
            entries.append(entry)
        return {"schema": CATALOGUE_SCHEMA, "playbooks": entries}


def lint(paths: Iterable[Path]) -> list[dict[str, Any]]:
    """Check playbook files and whole directories of them. Needs no worker, no server and no model."""
    found: list[dict[str, Any]] = []
    for path in paths:
        files = sorted(path.glob("*.toml")) if path.is_dir() else [path]
        good = []
        for file in files:
            try:
                profile = load_profile(file)
                good.append(profile)
                found.append({"file": str(file), "ok": True, "name": profile.name, "version": profile.version,
                              "digest": profile.ref})
            except ProfileError as exc:
                found.append({"file": str(file), "ok": False, "code": exc.reason, "detail": exc.detail})
        if path.is_dir():
            try:
                ProfileLibrary(p for p in good if f"{p.name}.toml" in {f.name for f in files})
            except ProfileError as exc:
                found.append({"file": str(path), "ok": False, "code": exc.reason, "detail": exc.detail})
            if not files:
                found.append({"file": str(path), "ok": False, "code": "unreadable_file", "detail": "no playbook files"})
    return found
