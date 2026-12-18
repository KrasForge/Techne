"""SIM-01: deterministic experiment manifest and seeded kernel."""

import json
import shutil

import pytest

from techne.contract import ContractError
from techne.sim.kernel import load_bundle, process_graph, run, verify_bundle

from sim_fixtures import SIR, write_experiment


def test_a_stochastic_simulation_rerun_is_byte_identical(tmp_path):
    manifest = write_experiment(tmp_path / "exp")
    first = run(manifest, tmp_path / "store-a")
    second = run(manifest, tmp_path / "store-b")
    path = "runs/{}/run-bundle.json".format(first["run_id"])
    assert (tmp_path / "store-a" / path).read_bytes() == (tmp_path / "store-b" / path).read_bytes()
    assert first["summary_sha256"] == second["summary_sha256"] and len(first["nodes"]) == 2
    infected = [first["outputs"][n["node_id"]]["tensors"]["infected"] for n in first["nodes"]]
    assert infected[0] != infected[1] and max(infected[1]) > 5          # genuinely stochastic, seeded per node
    assert run(manifest, tmp_path / "store-a")["run_id"] == first["run_id"]   # idempotent rerun into the same store
    verify_bundle(load_bundle(tmp_path / "store-a", first["run_id"]))
    graph = process_graph(manifest)
    assert [g["node_id"] for g in graph] == [n["node_id"] for n in first["nodes"]]
    assert all(g["executor"] == "local" and g["metadata"]["run_id"] == first["run_id"] for g in graph)


def test_a_changed_parameter_or_code_line_is_a_new_run_that_overwrites_nothing(tmp_path):
    store = tmp_path / "store"
    base = run(write_experiment(tmp_path / "a"), store)
    param = run(write_experiment(tmp_path / "b", grid={"beta": [0.3, 0.6], "gamma": [0.1]}), store)
    code = run(write_experiment(tmp_path / "c", model=SIR.replace("max(infected)", "max(infected) + 0")), store)
    assert len({base["run_id"], param["run_id"], code["run_id"]}) == 3
    assert sorted(p.name for p in (store / "runs").iterdir()) == sorted([base["run_id"], param["run_id"], code["run_id"]])
    assert load_bundle(store, base["run_id"]) == json.loads(json.dumps(base))     # untouched


@pytest.mark.parametrize("line", [
    "import random\n_x = random.random()",
    "import time\n_x = time.time()",
    "from datetime import datetime\n_x = datetime.now()",
    "import os\n_x = os.urandom(4)",
    "import uuid\n_x = uuid.uuid4()",
    "_x = open('/etc/hostname').read()",
    "_x = open('notes.txt', 'w')",
    "import socket\nsocket.create_connection(('127.0.0.1', 9))",
    "import subprocess\nsubprocess.run(['true'])",
])
def test_undeclared_randomness_clocks_files_and_side_channels_abort(tmp_path, line):
    bad = SIR.replace("def run(params, rng, inputs):\n", "def run(params, rng, inputs):\n    " +
                      line.replace("\n", "\n    ") + "\n")
    with pytest.raises(ContractError) as caught:
        run(write_experiment(tmp_path / "exp", model=bad), tmp_path / "store")
    assert caught.value.code == "nondeterministic_experiment_input"
    assert not (tmp_path / "store" / "runs").exists()


def test_unpinned_or_drifted_inputs_abort_before_the_model_runs(tmp_path):
    manifest = write_experiment(tmp_path / "exp")
    (tmp_path / "exp" / "initial.txt").write_text("50\n")
    with pytest.raises(ContractError) as caught:
        run(manifest, tmp_path / "store")
    assert caught.value.code == "nondeterministic_experiment_input" and "input initial" in caught.value.detail
    manifest = write_experiment(tmp_path / "exp2")
    (tmp_path / "exp2" / "uv.lock").write_text("# drifted\n")
    with pytest.raises(ContractError):
        run(manifest, tmp_path / "store")
    manifest = write_experiment(tmp_path / "exp3")
    (tmp_path / "exp3" / "model.py").write_text(SIR + "\n# edited after pinning\n")
    with pytest.raises(ContractError) as caught:
        run(manifest, tmp_path / "store")
    assert "model" in caught.value.detail
    shutil.rmtree(tmp_path / "store", ignore_errors=True)
