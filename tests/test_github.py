"""What a run may do on GitHub: the proxy decides, not the command."""

import asyncio
import base64
import json
import os
import shutil
import ssl
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from praxis_harness import egress, github
from praxis_harness.cli import load_config
from praxis_harness.egress import EgressProxy, Phantom, _Authority
from praxis_harness.github import API, GIT, GitHub, Refused, parse_github
from praxis_harness.sandbox import Sandbox

from conftest import requires_bwrap
from test_cli import ENV, EXAMPLE

TOKEN = "github_pat_0123456789abcdef"
POLICY = GitHub("GITHUB_TOKEN", ("Ours",), author="Agent <agent@example.org>")
OLD, NEW = "0" * 40, "a" * 40
SHA = "b" * 40


def line(text):
    return f"{len(text) + 4:04x}{text}".encode()


def push(*refs, tail=b"0000PACK..."):
    return b"".join(line(f"{OLD} {NEW} {r}" + ("\0 report-status" if n == 0 else "")) for n, r in enumerate(refs)) + tail


class Hub:
    """GitHub's answers to the questions of the policy."""

    def __init__(self, **changes):
        repo = {"full_name": "Ours/tool", "private": False, "default_branch": "main"}
        self.run = {"status": "completed", "conclusion": "success"}
        pull = {"head": {"ref": "agent/fix", "sha": SHA, "repo": {"id": 1}}, "base": {"ref": "main", "repo": {"id": 1}}}
        self.answers = {"/repos/Ours/tool": repo, "/repos/Ours/tool/pulls/7": pull,
                        "/repos/Ours/tool/actions/runs": {"total_count": 1, "workflow_runs": [self.run]},
                        f"/repos/Ours/tool/commits/{SHA}/check-runs": {"total_count": 1, "check_runs": [dict(self.run)]},
                        f"/repos/Ours/tool/commits/{SHA}/status": {"total_count": 0, "statuses": []}}
        for path, value in changes.items():
            self.answers[path] = value
        self.tokens = []

    def reply(self, request):
        self.tokens.append(request.headers.get("authorization"))
        found = self.answers.get(request.url.path)
        return httpx.Response(200, json=found) if found is not None else httpx.Response(404, json={})

    def ask(self, method, target, body=None, host=API, headers=(), scheme="Bearer"):
        given = base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode() if scheme == "Basic" else TOKEN
        raw = body if isinstance(body, bytes) else b"" if body is None else json.dumps(body).encode()

        async def go():
            async with httpx.AsyncClient(transport=httpx.MockTransport(self.reply)) as client:
                return await POLICY.check(client, host, method, target, [("authorization", f"{scheme} {given}"), *headers], raw)
        return asyncio.run(go())

    def refuses(self, *args, **kwargs):
        with pytest.raises(Refused) as caught:
            self.ask(*args, **kwargs)
        return str(caught.value)


R = "/repos/Ours/tool"


def test_git_pushes_to_agent_branches_only():
    hub, there = Hub(), "/Ours/tool.git/git-receive-pack"
    assert hub.ask("POST", there, push("refs/heads/agent/fix"), GIT, scheme="Basic").body == push("refs/heads/agent/fix")
    assert hub.tokens == [f"Bearer {TOKEN}"]
    hub.ask("POST", there, b"0000", GIT)  # git tries the login first
    hub.ask("POST", there, line(f"shallow {SHA}") + push("refs/heads/agent/a", "refs/heads/agent/b"), GIT)
    hub.ask("GET", "/Ours/tool/info/refs?service=git-receive-pack", host=GIT)
    for refs in (("refs/heads/main",), ("refs/heads/agent/a", "refs/heads/main"), ("refs/tags/v1",), ("refs/heads/agentx",),
                 ("refs/heads/agent/../main",), ("refs/heads/agent/",), ("HEAD",)):
        assert hub.refuses("POST", there, push(*refs), GIT) == "github_push_only_to_agent/branches", refs
    for body in (b"", b"00", b"0000PACK", b"0003", b"zzzz", line("push-cert\0x") + b"0000", push("refs/heads/agent/a", tail=b""),
                 b"0001" + push("refs/heads/main")):
        assert hub.refuses("POST", there, body, GIT) == "github_push_not_readable", body
    assert hub.refuses("POST", there, push("refs/heads/agent/a"), GIT, [("content-encoding", "gzip")]) == "github_push_not_readable"
    for target in ("/Ours/tool/settings", "/Ours/tool/info/refs?service=git-receive-pack&x=1", "/Ours/tool/git-receive-pack?x"):
        assert hub.refuses("GET", target, host=GIT) == "github_path_not_allowed"


def test_only_public_repositories_of_the_owners():
    assert Hub().refuses("GET", "/repos/Other/tool") == "github_repository_not_allowed"
    secret = Hub(**{R: {"full_name": "Ours/tool", "private": True, "default_branch": "main"}})
    assert secret.refuses("GET", R + "/contents/x") == "github_repository_not_allowed"
    assert secret.refuses("POST", "/Ours/tool/git-upload-pack", b"0000", GIT) == "github_repository_not_allowed"
    moved = Hub(**{R: {"full_name": "Ours/else", "private": False, "default_branch": "main"}})
    assert moved.refuses("GET", R) == "github_repository_not_allowed"
    assert Hub().refuses("GET", "/repos/Ours/gone") == "github_answered_404"


def test_the_api_reads_and_makes_only_the_changes_on_the_list():
    hub = Hub()
    hub.ask("GET", "/users/Ours/repos?per_page=100")
    for other in ("/users/Other/repos", "/orgs/Ours/repos", "/users/Ours/repos/x"):
        assert hub.refuses("GET", other) == "github_path_not_allowed"
    assert hub.ask("GET", R + "/actions/runs/5/logs?x=1").target == R + "/actions/runs/5/logs?x=1"
    made = hub.ask("POST", R + "/pulls", {"title": "T", "head": "agent/fix", "base": "main", "maintainer_can_modify": True})
    assert json.loads(made.body) == {"title": "T", "head": "agent/fix", "base": "main"}
    assert json.loads(hub.ask("POST", R + "/issues/7/comments", {"body": "Hi", "x": 1}).body) == {"body": "Hi"}
    hub.ask("POST", R + "/actions/runs/5/rerun-failed-jobs")
    assert json.loads(hub.ask("PATCH", R + "/pulls/7", {"state": "closed", "base": "other"}).body) == {"state": "closed"}
    for head in ("main", "Else:agent/fix", "feature"):
        assert "agent_branch" in hub.refuses("POST", R + "/pulls", {"title": "T", "head": head, "base": "main"})
    assert "agent_branch" in hub.refuses("POST", R + "/pulls", {"title": "T", "head": "agent/fix", "base": "release"})
    for method, rest in (("PUT", "/contents/a.py"), ("POST", "/git/refs"), ("PATCH", "/git/refs/heads/main"), ("DELETE", ""), ("PATCH", ""),
                         ("POST", "/merges"), ("POST", "/actions/workflows/5/dispatches"), ("PUT", "/actions/secrets/X"), ("POST", "/hooks"),
                         ("PUT", "/branches/main/protection"), ("POST", "/releases"), ("POST", "/issues/7/comments?x=1")):
        assert hub.refuses(method, R + rest, {}) == "github_action_not_allowed", rest
    for target in ("/graphql", "/user", "/repos/Ours/tool/../../user", "/repos/Ours/tool%2F..", "/repos/Ours//tool", "/user/repos"):
        assert hub.refuses("POST", target, {}) == "github_path_not_allowed", target
    sent = hub.ask("GET", R, headers=[("x-http-method-override", "DELETE"), ("accept", "x")])
    assert [k for k, _ in sent.headers] == ["authorization", "accept"]


def test_a_merge_needs_green_ci_that_the_proxy_saw_itself():
    merge = ("PUT", R + "/pulls/7/merge")
    assert json.loads(Hub().ask(*merge, {"sha": "c" * 40, "commit_title": "x"}).body) == {"sha": SHA, "merge_method": "squash"}
    runs, checks, states = f"{R}/actions/runs", f"{R}/commits/{SHA}/check-runs", f"{R}/commits/{SHA}/status"

    def one(key, **said):
        return {"total_count": 1, key: [said]}
    for changes, why in (
            ({runs: one("workflow_runs", status="completed", conclusion="failure")}, "github_ci_not_green"),
            ({checks: one("check_runs", status="completed", conclusion="cancelled")}, "github_ci_not_green"),
            ({states: one("statuses", state="failure")}, "github_ci_not_green"),
            ({runs: one("workflow_runs", status="in_progress", conclusion=None)}, "github_ci_not_finished"),
            ({states: one("statuses", state="pending")}, "github_ci_not_finished"),
            ({runs: {"total_count": 0, "workflow_runs": []}}, "github_no_ci_for_this_commit"),
            ({runs: one("workflow_runs", status="completed", conclusion="skipped")}, "github_no_ci_for_this_commit"),
            ({runs: {"total_count": 2, "workflow_runs": []}}, "github_unreadable_answer")):
        assert Hub(**changes).refuses(*merge, {}) == why
    for head, base in ((("feature", 1), "main"), (("agent/fix", 2), "main"), (("agent/fix", 1), "release")):
        pull = {"head": {"ref": head[0], "sha": SHA, "repo": {"id": head[1]}}, "base": {"ref": base, "repo": {"id": 1}}}
        assert "agent_branch" in Hub(**{R + "/pulls/7": pull}).refuses(*merge, {})


def test_configuration():
    raw = {"secret": "github/agent", "owners": ["Ours"]}
    found = parse_github(raw, {"GITHUB_TOKEN": "github/agent"})
    assert found is not None and found.variable == "GITHUB_TOKEN" and parse_github(None, {}) is None
    for wrong in ({}, {**raw, "x": "y"}, {**raw, "owners": []}, {**raw, "prefix": ""}, {**raw, "secret": "other"}, {**raw, "author": "x"}):
        with pytest.raises(ValueError):
            parse_github(wrong, {"GITHUB_TOKEN": "github/agent"})


def test_a_worker_starts_without_an_optional_secret(tmp_path):
    text = EXAMPLE.read_text().split("[secrets")[0] + """
[secrets]
optional = ["github/agent"]
[secrets.bindings]
GITHUB_TOKEN = "github/agent"
[secrets.sources]
"github/agent" = "AGENT_GITHUB_TOKEN"
[secrets.hosts]
"github/agent" = ["github.com", "api.github.com"]
[github]
secret = "github/agent"
owners = ["Ours"]
"""
    file = tmp_path / "worker.toml"
    file.write_text(text)
    without, given = load_config(file, ENV), load_config(file, {**ENV, "AGENT_GITHUB_TOKEN": TOKEN})
    assert without.github is None and without.secret_bindings == ()
    assert given.github is not None and given.secret_bindings == (("GITHUB_TOKEN", "github/agent"),)
    file.write_text(text.replace('optional = ["github/agent"]', ""))
    with pytest.raises(ValueError, match="no set source"):
        load_config(file, ENV)


class Server(BaseHTTPRequestHandler):
    """git's own server, behind a login."""

    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_GET(self):
        path, _, query = self.path.partition("?")
        chunked = self.headers.get("transfer-encoding") == "chunked"
        assert not chunked
        body = self.rfile.read(int(self.headers.get("content-length", 0)))
        login = base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()
        if "receive-pack" in self.path and self.headers.get("authorization") != f"Basic {login}":
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="x"')
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        done = subprocess.run(["git", "http-backend"], input=body, capture_output=True, env={
            "PATH": os.environ["PATH"], "GIT_PROJECT_ROOT": self.server.root, "GIT_HTTP_EXPORT_ALL": "1", "PATH_INFO": path, "QUERY_STRING": query,
            "REQUEST_METHOD": self.command, "CONTENT_TYPE": self.headers.get("content-type", ""), "REMOTE_USER": "x",
            "HTTP_CONTENT_ENCODING": self.headers.get("content-encoding", ""), "CONTENT_LENGTH": str(len(body))})
        head, _, content = done.stdout.partition(b"\r\n\r\n")
        said = dict(h.split(": ", 1) for h in head.decode().split("\r\n"))
        self.send_response(int(said.pop("Status", "200").split()[0]))
        for name, value in said.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    do_POST = do_GET


@requires_bwrap
def test_git_in_the_sandbox_pushes_with_a_token_that_it_never_sees(tmp_path, monkeypatch):
    if shutil.which("git") is None:
        pytest.skip("no git")
    root, work = tmp_path / "root", tmp_path / "ws"
    work.mkdir()
    bare = root / "Ours" / "tool.git"
    run = lambda *argv, cwd=tmp_path: subprocess.run(argv, cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()  # noqa: E731
    run("git", "init", "-q", "--bare", "-b", "main", str(bare))
    run("git", "init", "-q", "-b", "main", str(tmp_path / "seed"))
    run("git", "-c", "user.name=a", "-c", "user.email=a@b", "commit", "-q", "--allow-empty", "-m", "first", cwd=tmp_path / "seed")
    run("git", "push", "-q", str(bare), "main", cwd=tmp_path / "seed")
    first = run("git", "-C", str(bare), "rev-parse", "main")
    authority = _Authority()
    server = ThreadingHTTPServer(("127.0.0.1", 0), Server)
    server.root = str(root)
    server.socket = authority.context("localhost", tmp_path).wrap_socket(server.socket, server_side=True)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(github, "GIT", "localhost")
    monkeypatch.setattr(egress, "HOSTS", ("localhost",))

    async def public(self, client, owner, name, token):
        return {"default_branch": "main"}
    monkeypatch.setattr(GitHub, "_repository", public)
    phantom = Phantom.issue(TOKEN, ("localhost",))
    policy = GitHub("GITHUB_TOKEN", ("Ours",), author="Agent <agent@example.org>")
    monkeypatch.setattr(GitHub, "git_config", lambda self, real=GitHub.git_config: {
        k.replace("localhost", f"localhost:{port}"): v for k, v in real(self).items()})
    proxy = EgressProxy(lambda host: host == "localhost", frozenset({port}), [phantom],
                        ssl.create_default_context(cadata=authority.pem.decode()), policy=policy)
    box = Sandbox(work, egress=proxy, environment={"GITHUB_TOKEN": phantom.handle})

    async def go():
        script = f"""set -e; git clone -q --depth 1 https://localhost:{port}/Ours/tool.git repo; cd repo; git switch -qc agent/fix
            head -c 3000000 /dev/urandom > big; git add big; git commit -qm second; git push -q origin agent/fix 2>&1; echo pushed
            git push origin agent/fix:main 2>&1 || echo refused; git tag v1; git push origin v1 2>&1 || echo refused; env"""
        done = await box.run(["bash", "-c", script])
        await box.aclose()
        return done
    done = asyncio.run(go())
    server.shutdown()
    assert done.exit_code == 0 and "pushed" in done.stdout, (done.stdout, done.stderr)
    assert done.stdout.count("refused") >= 2 and TOKEN not in done.stdout + done.stderr
    assert run("git", "-C", str(bare), "rev-parse", "main") == first and run("git", "-C", str(bare), "tag") == ""
    assert run("git", "-C", str(bare), "log", "-1", "--format=%an <%ae> %s", "agent/fix") == "Agent <agent@example.org> second"
