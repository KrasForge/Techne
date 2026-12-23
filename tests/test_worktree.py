"""The state of a working copy for parked work: exact, read only, and without contents."""

import asyncio
import hashlib
import json
import os
import subprocess

import httpx
import pytest

from techne import worktree
from techne.cli import main
from techne.contract import ContractError
from techne.worktree import application, compare, load_repositories, park, serve


def git(root, *arguments):
    subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.org", "-c",
                    "commit.gpgsign=false", "-c", "protocol.file.allow=always", *arguments], check=True, capture_output=True)


def fill(root):
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    (root / ".gitignore").write_text("*.log\n")
    (root / "a.py").write_text("a = 1\n")
    (root / "b.py").write_text("b = 1\n")
    (root / "run.sh").write_text("true\n")
    os.symlink("a.py", root / "link")
    git(root, "add", ".")
    git(root, "commit", "-q", "-m", "first", "--date", "2026-01-01T00:00:00Z")
    (root / "a.py").write_text("a = 2\n")
    (root / "new file\n.txt").write_text("SECRET-TOKEN-123")
    (root / "b.py").unlink()
    return root


@pytest.fixture
def repo(tmp_path):
    return fill(tmp_path / "repo")


def everything(root):
    """Every byte, mode and time below ``root``, .git included."""
    found = {}
    for directory, names, files in os.walk(root):
        for name in names + files:
            path = os.path.join(directory, name)
            info = os.lstat(path)
            content = b"" if os.path.islink(path) or os.path.isdir(path) else open(path, "rb").read()
            found[path] = (info.st_mode, info.st_mtime_ns, info.st_ino, hashlib.sha256(content).hexdigest())
    return found


def test_a_record_is_the_same_elsewhere_and_holds_no_contents(tmp_path, repo):
    other = fill(tmp_path / "elsewhere")
    git(other, "add", "a.py")  # staged or not, it is the same change
    (repo / "x.log").write_text("ignored")
    here, there = park({"r": repo}, "r", "pytest -q"), park({"r": other}, "r")
    assert here["changes_sha256"] == there["changes_sha256"]
    assert [c["path"] for c in here["changes"]] == ["a.py", "b.py", "new file\n.txt"]
    assert here["changes"][1] == {"path": "b.py", "mode": None, "sha256": None}
    assert (here["branch"], here["next_verification"]) == ("main", "pytest -q")
    assert "SECRET" not in json.dumps(here) and str(tmp_path) not in json.dumps(here)


def edit(path, text):
    return lambda root: (root / path).write_text(text)


def relink(root):
    (root / "link").unlink()
    os.symlink("run.sh", root / "link")


def hidden(flag):
    def change(root):
        git(root, "update-index", flag, "run.sh")
        (root / "run.sh").write_text("false\n")
    return change


def quiet_mode(root):
    git(root, "config", "core.fileMode", "false")
    (root / "run.sh").chmod(0o755)


def staged_only(root):
    (root / "run.sh").write_text("staged\n")
    git(root, "add", "run.sh")
    (root / "run.sh").write_text("true\n")


@pytest.mark.parametrize("change,path,how", [
    (edit("a.py", "a = 3\n"), "a.py", "changed"), (edit("run.sh", "false\n"), "run.sh", "new"),
    (edit("a.py", "a = 1\n"), "a.py", "gone"), (edit("c.txt", ""), "c.txt", "new"),
    (edit("new file\n.txt", "SECRET-TOKEN-124"), "new file\n.txt", "changed"),
    (lambda r: (r / "new file\n.txt").chmod(0o755), "new file\n.txt", "changed"),
    (lambda r: (r / "run.sh").chmod(0o755), "run.sh", "new"), (relink, "link", "new"),
    (hidden("--assume-unchanged"), "run.sh", "new"), (hidden("--skip-worktree"), "run.sh", "new"),
    (quiet_mode, "run.sh", "new"), (staged_only, "run.sh", "new"),
])
def test_every_change_is_found_and_named(repo, change, path, how):
    record = park({"r": repo}, "r")
    assert compare({"r": repo}, record)["same"] is True
    change(repo)
    found = compare({"r": repo}, record)
    assert found["same"] is False and found["now"]["changes_sha256"] != record["changes_sha256"]
    assert found["differences"] == [{"kind": "file", "path": path, "change": how}]


def test_another_branch_or_commit_names_the_files_between(repo, tmp_path):
    record = park({"r": repo}, "r")
    git(repo, "checkout", "-q", "-b", "other")
    git(repo, "commit", "-q", "-am", "second")
    found = compare({"r": repo}, record)
    assert [d["kind"] for d in found["differences"]] == ["branch", "commit", "committed", "committed", "file", "file"]
    assert [d["path"] for d in found["differences"][2:]] == ["a.py", "b.py", "a.py", "b.py"]
    git(repo, "checkout", "-q", "--detach")
    assert park({"r": repo}, "r")["branch"] is None
    unknown = compare({"r": repo}, {**record, "commit": "0" * 40})
    assert {"kind": "history", "detail": "the parked commit is not in this repository"} in unknown["differences"]
    empty = tmp_path / "empty"
    empty.mkdir()
    git(empty, "init", "-q")
    assert park({"e": empty}, "e")["commit"] is None


def test_a_change_inside_a_submodule_counts(tmp_path, repo):
    inner = fill(tmp_path / "inner")
    git(inner, "checkout", "-q", ".")
    git(repo, "submodule", "add", "-q", str(inner), "sub")
    git(repo, "commit", "-q", "-am", "sub")
    record = park({"r": repo}, "r")
    (repo / "sub" / "deep.txt").write_text("x")
    first = compare({"r": repo}, record)
    assert first["differences"] == [{"kind": "file", "path": "sub", "change": "new"}]
    (repo / "sub" / "deep.txt").write_text("y")
    assert compare({"r": repo}, first["now"])["differences"] == [{"kind": "file", "path": "sub", "change": "changed"}]


def test_nothing_is_written_and_nothing_runs(repo, tmp_path):
    marker = tmp_path / "ran"
    hook = tmp_path / "monitor"
    hook.write_text(f"#!/bin/sh\ntouch {marker}\n")
    hook.chmod(0o755)
    git(repo, "config", "core.fsmonitor", str(hook))
    os.utime(repo / "run.sh")  # the index is stale now; a normal git status would write it again
    before = everything(repo)
    record = park({"r": repo}, "r", f"touch {marker}")
    found = compare({"r": repo}, record)
    assert found["same"] and found["next_verification"] == f"touch {marker}"
    assert everything(repo) == before and not marker.exists()


def test_only_configured_working_copies_and_whole_records(repo, tmp_path):
    record = park({"r": repo}, "r")
    (repo / "dir").mkdir()
    for call, code in ((lambda: park({"r": repo}, "other"), "repository_not_configured"),
                       (lambda: park({"r": repo}, str(repo)), "repository_not_configured"),
                       (lambda: park({"r": repo / "dir"}, "r"), "not_a_working_copy"),
                       (lambda: park({"r": tmp_path / "none"}, "r"), "not_a_working_copy"),
                       (lambda: compare({"r": repo}, {**record, "repository": "other"}), "repository_not_configured"),
                       (lambda: compare({"r": repo}, {**record, "changes": record["changes"][1:]}), "invalid_record"),
                       (lambda: compare({"r": repo}, {**record, "commit": "--output=x"}), "invalid_record"),
                       (lambda: compare({"r": repo}, []), "invalid_record")):
        with pytest.raises(ContractError) as caught:
            call()
        assert caught.value.code == code


def test_a_working_copy_that_keeps_changing_has_no_record(repo, monkeypatch):
    real, count = worktree._entry, iter(range(100))

    def busy(root, name, staged, nested):
        (root / f"t{next(count)}").write_text("x")
        return real(root, name, staged, nested)
    monkeypatch.setattr(worktree, "_entry", busy)
    with pytest.raises(ContractError) as caught:
        park({"r": repo}, "r")
    assert caught.value.code == "worktree_is_changing"


def test_the_commands(repo, tmp_path, capsys):
    config, parked = tmp_path / "w.toml", tmp_path / "parked.json"
    config.write_text(f'[repositories]\nr = "{repo}"\n')
    assert main(["worktree", "park", "r", "--config", str(config), "--next", "make test"]) == 0
    parked.write_text(capsys.readouterr().out)
    assert main(["worktree", "compare", str(parked), "--config", str(config)]) == 0
    (repo / "a.py").write_text("other")
    assert main(["worktree", "compare", str(parked), "--config", str(config)]) == 1
    config.write_text('[repositories]\nr = "relative"\n')
    with pytest.raises(ContractError):
        load_repositories(config)
    with pytest.raises(ContractError, match="unauthenticated_listener"):
        serve({}, "t", "0.0.0.0", 1)


def test_the_tools_need_the_token(repo):
    app = application({"r": repo}, "t")

    async def go():
        started, stop = asyncio.Event(), asyncio.Event()

        async def receive():
            if not started.is_set():
                return {"type": "lifespan.startup"}
            await stop.wait()
            return {"type": "lifespan.shutdown"}

        async def send(message):
            started.set()
        life = asyncio.create_task(app({"type": "lifespan", "asgi": {"version": "3.0"}}, receive, send))
        await started.wait()

        async def ask(token, tool, arguments):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://worktree") as client:
                reply = await client.post("/mcp", headers={"authorization": f"Bearer {token}", "accept": "application/json"},
                                          json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                                "params": {"name": tool, "arguments": arguments}})
            return reply.status_code, reply.json().get("result", {}).get("structuredContent")
        assert (await ask("wrong", "park_state", {"repository": "r"}))[0] == 401
        status, record = await ask("t", "park_state", {"repository": "r"})
        assert status == 200 and record == park({"r": repo}, "r")
        assert (await ask("t", "compare_state", {"record": record}))[1]["same"] is True
        assert (await ask("t", "park_state", {"repository": "x"}))[1]["error"]["code"] == "repository_not_configured"
        stop.set()
        await life
    asyncio.run(go())
