"""Declarative specialist profiles (TECHNE-209): what a kind of agent needs, and nothing it does not.

``profiles/<name>.toml`` names a pinned playbook, the exact MCP tools (``scopes``), the phases that split them,
and hard limits. A process picks one with ``metadata.harness.profile``. A profile never grants anything: the
tools a run can reach are those in the kernel's grant and in the profile and in the current phase.
"""

import hashlib
import re
import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from praxis_harness.limits import LimitError, Limits
from praxis_harness.playbooks import MAX_BYTES, NAME, Playbook

SCOPE = re.compile(r"[a-z0-9][a-z0-9-]*/[a-z0-9][a-z0-9_]*")


class ProfileError(ValueError):
    def __init__(self, code: str, detail: str = ""):
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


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

    @property
    def servers(self) -> tuple[str, ...]:
        return tuple(sorted({s.split("/")[0] for s in self.scopes}))

    def capabilities(self) -> list[dict[str, Any]]:
        """The least authority a kernel has to grant for this profile."""
        return [{"resource": "executor", "actions": ["execute"], "scope": f"mcp:{scope}"} for scope in self.scopes]


def load_profile(path: Path) -> Profile:
    try:
        raw = tomllib.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise ProfileError("invalid_profile", f"{path.name}: {exc}") from None

    def bad(detail: str) -> ProfileError:
        return ProfileError("invalid_profile", f"{path.name}: {detail}")

    known = {"name", "version", "task_class", "description", "playbook", "scopes", "phases", "first_phase", "limits"}
    if set(raw) - known or (known - {"phases", "first_phase", "limits"}) - set(raw):
        raise bad("unknown or missing keys")
    if raw["name"] != path.stem or not NAME.fullmatch(raw["name"]):
        raise bad("name must be the file's name")
    if not all(isinstance(raw[k], str) and raw[k] for k in ("version", "task_class", "description")):
        raise bad("version, task_class and description are strings")
    scopes, phases = raw["scopes"], raw.get("phases", {})
    if not isinstance(scopes, list) or not scopes or not all(isinstance(s, str) and SCOPE.fullmatch(s) for s in scopes) \
            or len(set(scopes)) != len(scopes):
        raise bad("scopes must be distinct <server>/<tool> names, without wildcards")
    if not isinstance(phases, dict) or not all(isinstance(p, list) and p and set(p) <= set(scopes) for p in phases.values()):
        raise bad("a phase may only list tools of the scopes")
    if phases and set().union(*phases.values()) != set(scopes):
        raise bad("a scope is part of no phase")
    first = raw.get("first_phase")
    if (first is None) != (not phases) or (phases and first not in phases):
        raise bad("first_phase must name a phase")
    pin = raw["playbook"]
    if not isinstance(pin, dict) or set(pin) != {"path", "sha256"} or not isinstance(pin["path"], str):
        raise bad("playbook needs path and sha256")
    source = (path.parent / pin["path"]).resolve()
    if path.parent.resolve() not in source.parents:
        raise bad("the playbook must be next to the profile")
    try:
        text = source.read_bytes()
    except OSError:
        raise bad("playbook unreadable") from None
    digest = hashlib.sha256(text).hexdigest()
    if digest != pin["sha256"] or len(text) > MAX_BYTES:
        raise bad(f"playbook digest is {digest}")
    try:
        limits = Limits.parse(raw.get("limits"))
    except LimitError:
        raise bad("invalid limits") from None
    return Profile(raw["name"], raw["version"], raw["task_class"], raw["description"],
                   Playbook(raw["name"], raw["version"], digest, text.decode()), tuple(sorted(scopes)),
                   {k: tuple(v) for k, v in phases.items()}, first, limits)


class ProfileLibrary:
    def __init__(self, profiles: Iterable[Profile] = ()):
        self.profiles = {p.name: p for p in profiles}

    @classmethod
    def load(cls, directory: Path | None) -> "ProfileLibrary":
        if directory is None:
            return cls()
        if not directory.is_dir():
            raise ProfileError("invalid_profile", f"{directory} is not a directory")
        return cls(load_profile(p) for p in sorted(directory.glob("*.toml")))

    def resolve(self, name: Any) -> Profile | None:
        if name is None:
            return None
        if not isinstance(name, str) or name not in self.profiles:
            raise ProfileError("profile_not_found", str(name)[:80])
        return self.profiles[name]
