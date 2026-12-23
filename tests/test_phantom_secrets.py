"""TECHNE-205 and TECHNE-206: no secret inside the sandbox, none to the wrong host, none back into the transcript."""

import asyncio
import base64
import json
import ssl
import sys
import time
from pathlib import Path

import pytest
from praxis.executors.outcomes import OutcomeStatus
from praxis.executors.protocol import ExecutionRequest
from praxis.kernel.spec import ProcessSpec
from praxis.observability.redaction import RedactionPolicy
from praxis.storage.sqlite import SQLiteStore
from praxis.workspaces.local import LocalWorkspaces

from praxis_harness.checkpoint import CheckpointStore
from praxis_harness.cli import load_config
from praxis_harness.egress import EgressProxy, Phantom, _Authority
from praxis_harness.executor import AgentExecutor
from praxis_harness.fence import Fence
from praxis_harness.model import ModelTurn, ScriptedModel, ToolCall
from praxis_harness.sandbox import Sandbox
from praxis_harness.scrub import SecretScrubber, StreamScrubber, marker

from conftest import requires_bwrap
from test_cli import ENV, EXAMPLE

SECRET = "live-key-0d9f8e7c6b5a4f3e2d1c"
# argv: url, header name, header value ({H} = the handle in $API_KEY), Host override
CLIENT = """
import base64, os, sys, urllib.error, urllib.request
handle = os.environ["API_KEY"]
value = sys.argv[3].replace("{H}", handle)
if value.startswith("Basic "):
    value = "Basic " + base64.b64encode(value[6:].encode()).decode()
headers = {sys.argv[2]: value}
if len(sys.argv) > 4:
    headers["Host"] = sys.argv[4]
data = b"x" * 200000 if sys.argv[2] == "X-Big" else None
try:
    with urllib.request.urlopen(urllib.request.Request(sys.argv[1], headers=headers, data=data), timeout=20) as reply:
        print(reply.status, reply.read().decode())
except urllib.error.HTTPError as error:
    print(error.code, error.reason, error.read().decode())
except OSError as error:
    print("ERR", error)
"""


class Upstream:
    """An HTTPS server that answers with what it was sent, in two pieces that split the secret."""

    def __init__(self, directory: Path):
        self.directory, self.authority, self.seen = directory, _Authority(), []

    async def __aenter__(self):
        self.server = await asyncio.start_server(self._serve, "127.0.0.1", 0,
                                                 ssl=self.authority.context("localhost", self.directory))
        self.port = self.server.sockets[0].getsockname()[1]
        self.trust = ssl.create_default_context(cadata=self.authority.pem.decode())
        return self

    async def __aexit__(self, *exc):
        self.server.close()

    async def _serve(self, reader, writer):
        try:
            head = (await reader.readuntil(b"\r\n\r\n")).decode()
            length = next((int(line.split(":")[1]) for line in head.lower().split("\r\n") if line.startswith("content-length")), 0)
            body = await reader.readexactly(length)
            self.seen.append(head)
            text = f"{length} {head}".encode()
            cut = text.find(SECRET.encode()) + 9
            writer.write(b"HTTP/1.1 200 OK\r\nx-echo: " + (SECRET.encode() if SECRET in head else b"-")
                         + f"\r\ncontent-length: {len(text)}\r\n\r\n".encode() + text[:cut])
            await writer.drain()
            await asyncio.sleep(0.05)
            writer.write(text[cut:])
            await writer.drain()
            del body
        except (asyncio.IncompleteReadError, ConnectionError, ssl.SSLError):
            pass
        finally:
            writer.close()


def through_proxy(tmp_path, asks, hosts=("localhost",), allows=lambda host: host in ("localhost", "127.0.0.1")):
    workspace = tmp_path / "ws"
    workspace.mkdir()

    async def go():
        async with Upstream(tmp_path) as upstream:
            phantom = Phantom.issue(SECRET, hosts)
            proxy = EgressProxy(allows, frozenset({upstream.port}), [phantom], upstream.trust)
            box = Sandbox(workspace, egress=proxy, environment={"API_KEY": phantom.handle})
            answers = []
            for argv in asks:
                argv = [a.replace("{PORT}", str(upstream.port)) for a in argv]
                result = await box.run([sys.executable, "-c", CLIENT, *argv])
                assert result.exit_code == 0, result.stderr
                answers.append(result.stdout)
            await box.aclose()
            return answers, upstream.seen, proxy.refused
    return asyncio.run(go())


@requires_bwrap
def test_the_proxy_puts_the_secret_into_credential_headers_and_scrubs_the_echo(tmp_path):
    url = "https://localhost:{PORT}/v1/things?q=1"
    answers, seen, refused = through_proxy(tmp_path, [
        [url, "Authorization", "Bearer {H}"], [url, "x-api-key", "{H}"], [url, "Authorization", "Basic user:{H}"],
        [url, "X-Big", "1"], [url, "Accept", "text/plain"]])
    assert f"authorization: Bearer {SECRET}" in seen[0].replace("Authorization", "authorization")
    assert f"x-api-key: {SECRET}" in seen[1].lower().replace(SECRET.lower(), SECRET)
    assert base64.b64encode(f"user:{SECRET}".encode()).decode() in seen[2]
    assert base64.b64encode(f"user:{SECRET}".encode()).decode() not in answers[2]
    assert answers[3].startswith("200 200000 POST /v1/things?q=1") and "phantom_" not in "".join(seen)
    assert all(a.startswith("200 ") and SECRET not in a for a in answers) and not refused
    assert marker("secret", SECRET) in answers[0] and marker("secret", SECRET) in answers[1]


@requires_bwrap
def test_a_handle_never_leaves_for_another_host_header_or_place(tmp_path):
    other = lambda host: host in ("localhost", "127.0.0.1", "127.0.0.2")  # noqa: E731
    answers, seen, refused = through_proxy(tmp_path, [
        ["https://localhost:{PORT}/", "X-Custom", "{H}"],                       # not a credential header
        ["https://localhost:{PORT}/", "Authorization", "{H}", "evil.example"],  # domain fronting
        ["https://evil.example:{PORT}/", "Authorization", "Bearer {H}"]],       # not granted at all
        allows=other)
    assert '"EgressForbidden", "reason": "secret_not_for_this_destination"' in answers[0] and answers[0].startswith("403 ")
    assert "host_header_mismatch" in answers[1] and answers[1].startswith("403 EgressForbidden")
    assert "403 EgressForbidden" in answers[2]  # refused at CONNECT
    assert seen == [] and len(refused) == 3


@requires_bwrap
def test_two_secrets_are_not_interchangeable(tmp_path):
    """A handle for one host sent to another host that has its own secret is refused, not filled in."""
    workspace = tmp_path / "ws"
    workspace.mkdir()

    async def go():
        async with Upstream(tmp_path) as upstream:
            mine, foreign = Phantom.issue("mine-0123456789", ["localhost"]), Phantom.issue(SECRET, ["api.other.example"])
            proxy = EgressProxy(lambda host: True, frozenset({upstream.port}), [mine, foreign], upstream.trust)
            box = Sandbox(workspace, egress=proxy, environment={"API_KEY": foreign.handle})
            result = await box.run([sys.executable, "-c", CLIENT, f"https://localhost:{upstream.port}/", "Authorization", "{H}"])
            await box.aclose()
            return result.stdout, upstream.seen
    answer, seen = asyncio.run(go())
    assert answer.startswith("403 EgressForbidden") and seen == []


def agent(tmp_path, turns, hosts={"service/api": ("api.example.org",)}, grants=("*",), scrubber=None):  # noqa: B006
    workspaces = LocalWorkspaces(tmp_path / "ws")
    handle = workspaces.create("p")
    model = ScriptedModel(turns)
    store = CheckpointStore(SQLiteStore(tmp_path / "harness.db"))
    executor = AgentExecutor(workspaces, Fence(1), lambda request: model, checkpoints=store, redaction=RedactionPolicy(),
                             secret_bindings={"API_KEY": "service/api"}, secret_hosts=hosts, scrubber=scrubber)
    executor.bind_secrets(lambda request, bindings: {"API_KEY": SECRET})
    request = ExecutionRequest("p", "a", ProcessSpec(f"use {SECRET} well", "harness"), handle.workspace_id,
                               workspaces.path_for(handle, "p"), authority_json=json.dumps(
        [{"resource": "network", "actions": ["connect"], "scope": s} for s in grants]))

    async def go():
        control = await executor.start(request)
        return control, await executor.collect_result("a") if control.applied else None
    control, outcome = asyncio.run(go())
    return control, outcome, model, request.workspace_path


@requires_bwrap
def test_a_sandboxed_process_finds_no_key_in_its_environment(tmp_path):
    look = 'import os; print(dict(os.environ)); print(open("/proc/self/environ").read()); print(open("/proc/1/environ").read())'
    control, outcome, model, workspace = agent(tmp_path, [
        ModelTurn(tool_calls=(ToolCall("1", "workspace_exec", {"argv": [sys.executable, "-c", look + "\nopen('seen','w').write(str(dict(os.environ)))"]}),
                              ToolCall("2", "workspace_exec", {"argv": ["sh", "-c", "cat /proc/*/environ /proc/*/cmdline > dump; env >> dump; true"]}))),
        ModelTurn(text="ok")])
    assert control.applied and outcome.status == OutcomeStatus.COMPLETED
    dump = (workspace / "dump").read_bytes() + (workspace / "seen").read_bytes()  # as written, before any scrubbing
    assert b"API_KEY=phantom_" in dump and SECRET.encode() not in dump
    assert SECRET not in json.dumps(model.calls)


@requires_bwrap
def test_a_memory_dump_of_a_sandboxed_process_holds_no_key(tmp_path):
    dump = """
import os, re
handle = os.environ["API_KEY"]
with open("/proc/self/maps") as maps, open("/proc/self/mem", "rb", 0) as memory, open("core", "wb") as core:
    for line in maps.readlines():
        start, end, mode = re.match(r"([0-9a-f]+)-([0-9a-f]+) (\\S+)", line).groups()
        try:
            memory.seek(int(start, 16)); core.write(memory.read(int(end, 16) - int(start, 16)))
        except (OSError, ValueError, OverflowError):
            pass
"""
    _, _, _, workspace = agent(tmp_path, [
        ModelTurn(tool_calls=(ToolCall("1", "workspace_exec", {"argv": [sys.executable, "-c", dump]}),)), ModelTurn(text="ok")])
    core = (workspace / "core").read_bytes()
    assert b"phantom_" in core and SECRET.encode() not in core  # the handle proves that the dump is a real one


def test_a_secret_without_hosts_is_refused(tmp_path):
    control, *_ = agent(tmp_path, [], hosts={})
    assert not control.applied and control.reason == "secret_hosts_not_configured"


def test_a_secret_needs_its_hosts_and_the_example_shows_how(tmp_path):
    text = EXAMPLE.read_text()
    lines = text[text.index("# [secrets.bindings]"):].split("\n\n")[0].splitlines()
    for hosts in (True, False):
        section = [line.removeprefix("# ") for line in lines if hosts or ("hosts" not in line and "api.github.com" not in line)]
        path = tmp_path / "w.toml"
        path.write_text(text + "\n" + "\n".join(section))
        env = {**ENV, "PRAXIS_HARNESS_SECRET_GITHUB": "s3cret-value"}
        if hosts:
            assert load_config(path, env).secret_hosts == (("service/github", ("api.github.com",)),)
        else:
            with pytest.raises(ValueError, match="needs its hosts"):
                load_config(path, env)


SEEDS = {
    "api_key": "sk-ant-api03-AbCdEf0123456789xyzXYZ", "github_token": "ghp_0123456789abcdefghijABCDEFGHIJ",
    "rpc_url": "https://mainnet.infura.io/v3/0123456789abcdef0123456789abcdef",
    "mnemonic": "legal winner thank year wave sausage worth useful legal winner thank yellow",
    "aws_key": "AKIAIOSFODNN7EXAMPLE"}


@requires_bwrap
def test_no_seeded_secret_reaches_the_model_or_the_disk(tmp_path):
    echo = "\n".join([*SEEDS.values(), "Authorization: Bearer abcdef0123456789ABCDEF", f"known {SECRET}",
                      'db_password = "k3J8sQ0vN5xZ1bT7yR2m"', "commit 9cef23c0a1b2c3d4e5f60718293a4b5c6d7e8f90"])
    control, outcome, model, workspace = agent(tmp_path, [
        ModelTurn(text=f"I will use {SEEDS['api_key']}", tool_calls=(
            ToolCall("1", "workspace_exec", {"argv": ["printf", "%s", echo]}),)),
        ModelTurn(text=f"The key is {SECRET}")])
    assert outcome.stdout == f"The key is {marker('secret', SECRET)}"
    disk = b"".join(p.read_bytes() for p in tmp_path.glob("harness.db*")) \
        + b"".join(p.read_bytes() for p in workspace.rglob("*") if p.is_file())
    for place in (json.dumps(model.calls).encode(), disk, outcome.stdout.encode()):
        for secret in (*SEEDS.values(), SECRET, "abcdef0123456789ABCDEF", "k3J8sQ0vN5xZ1bT7yR2m"):
            assert secret.encode() not in place, secret
    seen = json.dumps(model.calls)
    for kind, secret in SEEDS.items():
        assert marker(kind, secret) in seen, kind
    assert "9cef23c0a1b2c3d4e5f60718293a4b5c6d7e8f90" in seen  # a hash is no secret


def test_a_secret_split_over_chunks_is_still_found():
    for cut in range(1, len(SECRET)):
        stream = StreamScrubber([SECRET])
        raw = f"a {SECRET} b".encode()
        assert stream.feed(raw[:2 + cut]) + stream.feed(raw[2 + cut:]) + stream.end() == f"a {marker('secret', SECRET)} b".encode()


@pytest.mark.parametrize("text", ["the quick brown fox jumps over the lazy dog and then some more words follow here",
                                  "sha256:" + "ab12" * 16, "password: hunter2", "token = os.environ['TOKEN']",
                                  "abandon ability able about above absent absorb abstract absurd abuse access accident"])
def test_ordinary_text_is_left_alone(text):
    assert SecretScrubber().text(text) == text


def test_a_huge_line_is_scrubbed_whole_and_holds_nobody_up():
    rows = [{"id": n, "note": "x" * 30} for n in range(100_000)]
    for n in (0, 4_000, 77_777, 99_999):
        rows[n]["api_key"] = "sk-" + f"{n:05d}" * 5
    text = json.dumps(rows)
    lag = 0.0

    async def go():
        nonlocal lag
        work = asyncio.create_task(asyncio.to_thread(SecretScrubber([SECRET]).text, text))
        while not work.done():
            begin = time.monotonic()
            await asyncio.sleep(0.001)
            lag = max(lag, time.monotonic() - begin)
        return await work
    clean = asyncio.run(go())
    assert clean.count("[REDACTED:api_key:") == 4 and "sk-" not in clean
    assert len(json.loads(clean)) == 100_000 and lag < 0.2  # a cancel has 250 ms


def test_scrubbing_is_stable():
    scrubber = SecretScrubber([SECRET])
    once = scrubber.text("\n".join([*SEEDS.values(), SECRET]))
    assert scrubber.text(once) == once
