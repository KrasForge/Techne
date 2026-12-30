"""What a run may do on GitHub with the token of this worker (``[github]`` in its configuration).

The sandbox holds only a handle for the token, so every request that uses it passes the egress proxy, and the proxy asks this
module. That makes the limits hold whatever a command does, and leaves the owner's own work on GitHub as it is:

- git may push to ``<prefix>...`` branches only, never to another branch or a tag;
- the REST API may be read, and may open and change pull requests from these branches, comment, and run CI again;
- a pull request from these branches may be merged into the default branch when all of its CI has succeeded. This module asks
  GitHub itself, and merges only the commit that it asked about;
- all of it only in public repositories of the owners on the list.

What is not named here is refused, GraphQL included, because one GraphQL request can hold any change.
"""

import base64
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import httpx

API, GIT = "api.github.com", "github.com"
HOSTS = (API, GIT)
GOOD = frozenset({"success", "skipped", "neutral"})
# GitHub obeys X-HTTP-Method-Override, so headers are on a list too.
HEADERS = frozenset({"accept", "authorization", "user-agent", "content-type", "x-github-api-version", "if-none-match", "git-protocol",
                     "accept-encoding", "content-encoding"})
_NAME = r"([A-Za-z0-9][A-Za-z0-9_.-]{0,99})"
_GIT = re.compile(rf"/{_NAME}/{_NAME}/(info/refs\?service=git-(?:upload|receive)-pack|git-upload-pack|git-receive-pack)")
_API = re.compile(rf"/repos/{_NAME}/{_NAME}(/[^?]*)?(\?.*)?")
_LIST = re.compile(rf"/users/{_NAME}/repos(?:\?.*)?")  # public ones only, for any token
_AUTHOR = re.compile(r"([^<>\n]+) <([^<>\s]+)>")
_OID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9_./-]{0,200}")
MAX_PAGES = 10


class Refused(ValueError):
    pass


@dataclass(frozen=True)
class Outgoing:
    target: str
    headers: list[tuple[str, str]]
    body: bytes


@dataclass(frozen=True)
class GitHub:
    variable: str  # the variable of a command that holds the handle
    owners: tuple[str, ...]
    prefix: str = "agent/"
    author: str = "agent <agent@localhost>"
    api: str = f"https://{API}"

    def __post_init__(self) -> None:
        if not self.owners or not all(re.fullmatch(_NAME, o) for o in self.owners):
            raise ValueError('github.owners is a list of accounts such as ["Example"]')
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*/", self.prefix):
            raise ValueError('github.prefix is the start of a branch name such as "agent/"')
        if not _AUTHOR.fullmatch(self.author):
            raise ValueError('github.author is "name <address>"')

    def environment(self) -> dict[str, str]:
        """Who commits, and where git finds the handle. git asks for it only when GitHub wants a login."""
        found = _AUTHOR.fullmatch(self.author)
        assert found is not None
        name, address = found.groups()
        return {"GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": address, "GIT_COMMITTER_NAME": name, "GIT_COMMITTER_EMAIL": address,
                "GIT_TERMINAL_PROMPT": "0"}

    def git_config(self) -> dict[str, str]:
        return {f"credential.https://{GIT}.helper":
                f'!f() {{ test "$1" = get && echo username=x-access-token && echo "password=${self.variable}"; }}; f'}

    async def check(self, client: httpx.AsyncClient, host: str, method: str, target: str, headers: list[tuple[str, str]],
                    body: bytes) -> Outgoing:
        """The request as it may go out. ``headers`` hold the real token."""
        kept = [(k, v) for k, v in headers if k in HEADERS]
        token = {"authorization": v for k, v in kept if k == "authorization"}
        if host == GIT:
            return await self._git(client, method, target, kept, body, token)
        if host != API:
            raise Refused("github_unknown_host")
        path = target.partition("?")[0]
        if "%" in path or "\\" in path or "//" in path or any(p in (".", "..") for p in path.split("/")):
            raise Refused("github_path_not_allowed")  # it could name something else at the far end
        if method == "GET" and not body and (listed := _LIST.fullmatch(target)) and self._owner(listed[1]):
            return Outgoing(target, kept, b"")
        found = _API.fullmatch(target)
        if found is None:
            raise Refused("github_path_not_allowed")
        owner, name, rest = found[1], found[2], found[3] or ""
        repository = await self._repository(client, owner, name, token)
        if method in ("GET", "HEAD"):
            if body:
                raise Refused("github_path_not_allowed")
            return Outgoing(target, kept, b"")
        if found[4]:
            raise Refused("github_action_not_allowed")
        said = self._json(kept, body)
        base = f"/repos/{owner}/{name}"
        content = await self._write(client, method, base, rest, said, repository, token)
        kept = [(k, v) for k, v in kept if k not in ("content-type", "content-encoding")] + [("content-type", "application/json")]
        return Outgoing(target, kept, json.dumps(content).encode())  # what was read is what is sent

    async def _write(self, client: httpx.AsyncClient, method: str, base: str, rest: str, said: dict[str, Any],
                     repository: dict[str, Any], token: Mapping[str, str]) -> dict[str, Any]:
        default = repository["default_branch"]
        if (method, rest) == ("POST", "/pulls"):
            head = str(said.get("head", ""))
            if not self._ours(head) or said.get("base") != default:
                raise Refused("github_pull_request_from_agent_branch_to_default_only")
            return {k: said[k] for k in ("title", "body", "head", "base", "draft") if k in said}
        if method == "POST" and re.fullmatch(r"/issues/\d+/comments", rest):
            return {"body": str(said.get("body", ""))}
        if method == "POST" and re.fullmatch(r"/actions/runs/\d+/rerun(-failed-jobs)?", rest):
            return {}
        if method == "PATCH" and (found := re.fullmatch(r"/pulls/(\d+)", rest)):
            await self._pull(client, base, found[1], default, token)
            return {k: said[k] for k in ("title", "body", "state") if k in said}
        if method == "PUT" and (found := re.fullmatch(r"/pulls/(\d+)/merge", rest)):
            pull = await self._pull(client, base, found[1], default, token)
            await self._green(client, base, pull["head"]["sha"], token)
            how = said.get("merge_method", "squash")
            if how not in ("squash", "merge", "rebase"):
                raise Refused("github_action_not_allowed")
            return {"sha": pull["head"]["sha"], "merge_method": how}  # GitHub refuses if the branch moved since
        raise Refused("github_action_not_allowed")

    def _owner(self, name: str) -> bool:
        return name.lower() in {o.lower() for o in self.owners}

    def _ours(self, branch: str) -> bool:
        return branch.startswith(self.prefix) and _REF.fullmatch(branch.removeprefix(self.prefix)) is not None and ".." not in branch

    async def _pull(self, client: httpx.AsyncClient, base: str, number: str, default: str, token: Mapping[str, str]) -> dict[str, Any]:
        pull = await self._get(client, f"{base}/pulls/{number}", token)
        head, into = pull["head"], pull["base"]
        same = head.get("repo") is not None and head["repo"]["id"] == into["repo"]["id"]
        if not same or not self._ours(head["ref"]) or into["ref"] != default:
            raise Refused("github_pull_request_from_agent_branch_to_default_only")
        return pull

    async def _green(self, client: httpx.AsyncClient, base: str, sha: str, token: Mapping[str, str]) -> None:
        """The runs too, not only their checks: a job that waits for another one has no check yet."""
        runs = await self._all(client, f"{base}/actions/runs?head_sha={sha}", "workflow_runs", token)
        checks = await self._all(client, f"{base}/commits/{sha}/check-runs?filter=latest", "check_runs", token)
        states = await self._all(client, f"{base}/commits/{sha}/status", "statuses", token)
        if any(r["status"] != "completed" for r in runs + checks) or any(s["state"] == "pending" for s in states):
            raise Refused("github_ci_not_finished")
        if any(r["conclusion"] not in GOOD for r in runs + checks) or any(s["state"] != "success" for s in states):
            raise Refused("github_ci_not_green")
        if not any(r["conclusion"] == "success" for r in runs):
            raise Refused("github_no_ci_for_this_commit")

    async def _all(self, client: httpx.AsyncClient, path: str, key: str, token: Mapping[str, str]) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        for page in range(1, MAX_PAGES + 1):
            answer = await self._get(client, f"{path}{'&' if '?' in path else '?'}per_page=100&page={page}", token)
            found += answer[key]
            if len(found) >= answer["total_count"]:
                return found
            if not answer[key]:
                break
        raise Refused("github_unreadable_answer")

    async def _repository(self, client: httpx.AsyncClient, owner: str, name: str, token: Mapping[str, str]) -> dict[str, Any]:
        if not self._owner(owner):
            raise Refused("github_repository_not_allowed")
        found = await self._get(client, f"/repos/{owner}/{name}", token)  # each time: it may have become private
        if found["private"] is not False or found["full_name"].lower() != f"{owner}/{name}".lower():
            raise Refused("github_repository_not_allowed")  # also if the token could do more
        return found

    async def _get(self, client: httpx.AsyncClient, path: str, token: Mapping[str, str]) -> dict[str, Any]:
        headers = dict(token)
        scheme, _, encoded = headers.get("authorization", "").partition(" ")
        if scheme.lower() == "basic":  # as git sends it; the API wants the token alone
            headers["authorization"] = "Bearer " + base64.b64decode(encoded).decode().partition(":")[2]
        accept = {"accept": "application/vnd.github+json"}
        answer = await client.get(self.api + path, headers={**headers, **accept})
        if answer.status_code == 403:  # a token of one's own cannot be given every right to read, and all this is public
            answer = await client.get(self.api + path, headers=accept)
        if answer.status_code != 200:
            raise Refused(f"github_answered_{answer.status_code}")
        try:
            found = answer.json()
        except ValueError as exc:
            raise Refused("github_unreadable_answer") from exc
        if not isinstance(found, dict):
            raise Refused("github_unreadable_answer")
        return found

    async def _git(self, client: httpx.AsyncClient, method: str, target: str, headers: list[tuple[str, str]], body: bytes,
                   token: Mapping[str, str]) -> Outgoing:
        found = _GIT.fullmatch(target)
        if found is None:
            raise Refused("github_path_not_allowed")
        owner, name, what = found[1], found[2].removesuffix(".git"), found[3]
        if method != ("GET" if what.startswith("info/") else "POST"):
            raise Refused("github_action_not_allowed")
        await self._repository(client, owner, name, token)
        if what == "git-receive-pack":
            if any(k == "content-encoding" for k, _ in headers):
                raise Refused("github_push_not_readable")
            for ref in pushed(body):
                if not ref.startswith("refs/heads/") or not self._ours(ref.removeprefix("refs/heads/")):
                    raise Refused(f"github_push_only_to_{self.prefix}branches")
        return Outgoing(target, headers, body)

    @staticmethod
    def _json(headers: list[tuple[str, str]], body: bytes) -> dict[str, Any]:
        if any(k == "content-encoding" for k, _ in headers):
            raise Refused("github_body_not_readable")
        try:
            said = json.loads(body or b"{}")
        except (ValueError, UnicodeDecodeError) as exc:
            raise Refused("github_body_not_readable") from exc
        if not isinstance(said, dict):
            raise Refused("github_body_not_readable")
        return said


def pushed(body: bytes) -> list[str]:
    """The refs that a push changes: the packet lines before the pack. git first sends an empty list to try the login."""
    refs: list[str] = []
    at = 0
    while True:
        size = body[at:at + 4]
        if re.fullmatch(rb"[0-9a-f]{4}", size) is None:
            raise Refused("github_push_not_readable")
        length = int(size, 16)
        if length == 0:
            if not refs and body[at + 4:]:
                raise Refused("github_push_not_readable")
            return refs
        line = body[at + 4:at + length]
        if length <= 4 or len(line) != length - 4:
            raise Refused("github_push_not_readable")
        at += length
        try:
            words = line.partition(b"\0")[0].decode("ascii").removesuffix("\n").split(" ")
        except UnicodeDecodeError as exc:
            raise Refused("github_push_not_readable") from exc
        if words[0] == "shallow" and len(words) == 2 and _OID.fullmatch(words[1]):
            continue
        if len(words) != 3 or not _OID.fullmatch(words[0]) or not _OID.fullmatch(words[1]):
            raise Refused("github_push_not_readable")  # a signed push too: its commands are elsewhere
        refs.append(words[2])


def parse_github(raw: Any, bindings: Mapping[str, str]) -> GitHub | None:
    if raw is None:
        return None
    if not isinstance(raw, dict) or not {"secret", "owners"} <= set(raw) <= {"secret", "owners", "prefix", "author"} \
            or not isinstance(raw["owners"], list) or not all(isinstance(raw[k], str) for k in set(raw) - {"owners"}):
        raise ValueError("github supports secret and owners (required), prefix and author")
    variables = [v for v, name in bindings.items() if name == raw["secret"]]
    if len(variables) != 1:
        raise ValueError("github.secret names one bound secret")
    return GitHub(variables[0], tuple(raw["owners"]), **{k: raw[k] for k in ("prefix", "author") if k in raw})
