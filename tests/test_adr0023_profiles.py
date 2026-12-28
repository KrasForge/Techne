"""ADR-0023: the two career profiles."""

import tomllib
from pathlib import Path

import pytest

from praxis_harness.profiles import ProfileError, lint, load_profile

PROFILES = Path(__file__).parents[1] / "profiles"


def test_the_career_profiles_load_and_lint():
    paths = [PROFILES / "career-tailor.toml", PROFILES / "career-browser.toml"]
    assert all(row["ok"] for row in lint(paths)), lint(paths)
    assert [load_profile(p).command for p in paths] == ["/job-tailor", "/job-stage"]


def test_the_browser_profile_has_no_shell_and_no_way_to_send():
    path = PROFILES / "career-browser.toml"
    profile = load_profile(path)
    assert "workspace_exec" not in tomllib.loads(path.read_text())["tools"]
    assert all(s.startswith("browser/") for s in profile.scopes) and "browser/submit" not in profile.scopes
    done = profile.complete({"run_id": "r"})
    assert done["forbid_workspace_exec_shell"] is True and done["on_captcha_detected"] == "checkpoint_and_request_human_takeover"
    for name in ("forbid_workspace_exec_shell", "local_only_parquet"):
        with pytest.raises(ProfileError):
            profile.complete({"run_id": "r", name: False})
