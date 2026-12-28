"""The server ``techne.browser_cell.tailor`` with a dossier from a file and without Praxis, as a program: WORKSPACE."""

import json
import sys
from pathlib import Path

from techne.browser_cell.tailor import Tailoring, build, vacancy_of
from test_adr0023_tailor import ask, typeset

workspace = Path(sys.argv[1])
given = json.loads((workspace / "vacancy.json").read_text())
build(Tailoring(vacancy_of(given["vacancy"]), given["run_id"], workspace, ask, typeset)).run()
