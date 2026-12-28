"""An agent has the browser: ``stage`` and ``submit`` of this package, done by a model instead of a script.

``TECHNE_CAREER_AGENT`` names a worker.toml with a model provider; the name of the variable with its key has to start with
``TECHNE_CAREER_`` too, as Praxis passes no other. The agent runs with the profile ``career-browser`` (fill in, cannot send)
or ``career-sender`` (send what was signed, cannot change it). The rules are not in the agent but in the browser: the lock,
the signature and the comparison with what was signed are the same as for the script.

The model gets the labels and questions of the form. Contact data, answers, the CV and the keys stay with the browser.
"""

import json
import os
import sys
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

from techne.browser_cell.cell import NEEDS_HUMAN, Store
from techne.browser_cell.submit_lock import CellError

#: What the browser needs to know, and the agent does not. The key of the model is not among it.
PASSED = ("PYTHONPATH", "PYTHONSAFEPATH", "FONTCONFIG_FILE", "SSL_CERT_FILE", "TZDIR", "LOCALE_ARCHIVE", "TECHNE_CHROMIUM",
          *(f"TECHNE_CAREER_{name}" for name in ("PII_FILE", "STATE_KEY_FILE", "SIGNER", "LEDGER", "MODULO_URL", "MODULO_TOKEN_FILE",
                                                 "OTP_SOCKET")))
TASKS = {"stage": ("career-browser", "Fill in this application form and stage it for a signature."),
         "submit": ("career-sender", "Send this signed application.")}
#: A captcha waits for a person, who may be away for two hours (takeover.LASTS_S).
WALL_SECONDS = 9000


def server_command(action: str, store: Store, env: Mapping[str, str]) -> tuple[str, ...]:
    given = [f"{name}={env[name]}" for name in PASSED if env.get(name)]
    return ("/usr/bin/env", *given, f"TECHNE_CAREER_STORE={store.directory.resolve()}", sys.executable, "-m",
            "techne.browser_cell.mcp", "--workspace", "{workspace}", *(["--send"] if action == "submit" else []))


async def run(action: str, job: Path, store: Store, given: Any = None, env: Mapping[str, str] = os.environ, *,
              command: tuple[str, ...] | None = None, models: Any = None) -> tuple[int, dict[str, Any]]:
    from praxis_harness.bridge import Connector
    from praxis_harness.cli import load_config
    from praxis_harness.local import LocalError, default_state, drive, plan

    job = job.resolve()
    state = Path(env.get("TECHNE_CAREER_AGENT_STATE") or default_state())
    result = job / {"stage": "staged_application.json", "submit": "submission.json"}[action]
    result.unlink(missing_ok=True)  # only what this run makes counts
    if action == "submit":
        (job / "signed_application.json").write_text(json.dumps(given))
    profile, objective = TASKS[action]
    path = Path(env["TECHNE_CAREER_AGENT"])
    try:
        run_id = str(json.loads((job / "run.json").read_text())["run_id"])
        config = load_config(path, dict(env), standalone=True)
        config = replace(config, connectors=(Connector("browser", "stdio", command=command or server_command(action, store, env)),))
        planned = plan(config, path, state, job, objective, inputs={"run_id": run_id},
                       harness={"profile": profile, "limits": {"wall_seconds": WALL_SECONDS}})
        planned.save(state)
        outcome = await drive(config, state, planned, models=models)
    except (LocalError, OSError, ValueError, KeyError) as error:
        raise CellError("agent_unavailable", type(error).__name__) from None
    # What counts is what the browser has written, not what the agent says.
    if not result.is_file():
        return 3, {"error": NEEDS_HUMAN, "detail": f"the agent did not finish ({outcome.reason})"}
    made = json.loads(result.read_text())
    if action == "stage":
        return 0, {"staged": True, "unresolved": len(made["unresolved_human_questions"])}
    return 0 if made["outcome"] == "submitted" else 3, {"outcome": made["outcome"]}
