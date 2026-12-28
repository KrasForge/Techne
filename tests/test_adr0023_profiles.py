"""ADR-0023: the two career profiles."""

import tomllib
from pathlib import Path

import pytest

from praxis_harness.profiles import ProfileError, lint, load_profile

PROFILES = Path(__file__).parents[1] / "profiles"


def test_the_career_profiles_load_and_lint():
    paths = [PROFILES / f"career-{name}.toml" for name in ("tailor", "browser", "sender")]
    assert all(row["ok"] for row in lint(paths)), lint(paths)
    assert [load_profile(p).command for p in paths] == ["/job-tailor", "/job-stage", "/job-submit"]


def test_the_browser_profile_has_no_shell_and_no_way_to_send():
    path = PROFILES / "career-browser.toml"
    profile = load_profile(path)
    assert "workspace_exec" not in tomllib.loads(path.read_text())["tools"]
    assert all(s.startswith("browser/") for s in profile.scopes) and not any("send" in s for s in profile.scopes)
    sender = load_profile(PROFILES / "career-sender.toml")
    assert set(sender.scopes) == {"browser/observe_form", "browser/send_signed"}  # it sends, so it can change nothing
    assert "workspace_exec" not in sender.tools
    done = profile.complete({"run_id": "r"})
    assert done["forbid_workspace_exec_shell"] is True and done["on_captcha_detected"] == "checkpoint_and_request_human_takeover"
    for name in ("forbid_workspace_exec_shell", "local_only_parquet"):
        with pytest.raises(ProfileError):
            profile.complete({"run_id": "r", name: False})
