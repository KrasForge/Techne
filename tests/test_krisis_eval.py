"""TECHNE-210 / M4: Krisis eval harness envelope (`krisis.eval-v1`) and `techne eval` formats."""

import json
from pathlib import Path

import httpx
import pytest
from jsonschema import Draft202012Validator
from praxis.kernel.contracts import Contract

from praxis_harness.telemetry import (
    KRISIS_SCHEMA,
    KRISIS_SCHEMA_VERSION,
    TurnTelemetry,
    krisis_evaluation,
    krisis_to_json,
    parse_krisis_evaluation,
    replay,
)
from techne.cli import main

ROOT = Path(__file__).parents[1]
KRISIS_VALIDATOR = Draft202012Validator(json.loads((ROOT / "schemas" / "krisis.eval-v1.json").read_text()))
ROUTING_CONTRACT = ROOT / "tests" / "fixtures" / "routing_contract.json"


def _sample_records() -> list[TurnTelemetry]:
    high_cache = {"input_tokens": 200, "output_tokens": 40, "cache_read_input_tokens": 1800}
    low_cache = {"input_tokens": 1200, "output_tokens": 40, "cache_read_input_tokens": 800}
    return [
        TurnTelemetry("p1", "a1", 1, "research", "premium/big", 0.9, 0.015, high_cache,
                      playbooks=("sha256:aaa",), final=False),
        TurnTelemetry("p1", "a1", 2, "research", "premium/big", 0.9, 0.015, high_cache,
                      playbooks=("sha256:aaa",), final=True, outputs=("report.md",)),
        TurnTelemetry("p2", "a1", 1, "research", "budget/small", 0.4, 0.002, low_cache,
                      playbooks=("sha256:bbb",), final=True, outputs=("report.md",)),
        TurnTelemetry("p3", "a1", 1, "research", "budget/small", 0.4, 0.002, low_cache,
                      playbooks=("sha256:bbb",), final=True, outputs=("notes.md",)),
    ]


def test_krisis_evaluation_matches_closed_schema_and_computes_roi():
    contract = Contract.from_json(ROUTING_CONTRACT.read_text())
    scores = replay(_sample_records(), contract=contract)
    report = krisis_evaluation(scores, evaluator_id="krisis-ci", by="model", cache_hit_target=0.85)
    KRISIS_VALIDATOR.validate(report)
    assert (report["schema"], report["schema_version"]) == (KRISIS_SCHEMA, KRISIS_SCHEMA_VERSION)
    assert report["evaluator_id"] == "krisis-ci"
    assert [e["key"] for e in report["entries"]] == ["premium/big", "budget/small"]
    assert [e["rank"] for e in report["entries"]] == [1, 2]
    assert report["entries"][0]["cost_usd_per_verified_commit"] == pytest.approx(0.03)
    assert report["entries"][0]["cache_target_met"] is True
    assert report["entries"][1]["cost_usd_per_verified_commit"] == pytest.approx(0.004)
    assert report["entries"][1]["cache_target_met"] is False
    assert report["summary"]["total_runs"] == 3
    assert report["summary"]["approved_runs"] == 2
    assert report["summary"]["cost_usd_per_verified_commit"] == pytest.approx(0.017)
    assert report["praxis_evaluation"]["status"] == "ok"
    assert report["praxis_evaluation"]["comparisons"] == [["premium/big", "budget/small", 1]]

    # Byte-deterministic serialization and header-checked round-trip.
    first = krisis_to_json(report)
    second = krisis_to_json(krisis_evaluation(scores, evaluator_id="krisis-ci", by="model", cache_hit_target=0.85))
    assert first == second
    assert parse_krisis_evaluation(first) == report


def test_krisis_evaluation_handles_empty_and_zero_approved_fail_closed():
    empty = krisis_evaluation([])
    KRISIS_VALIDATOR.validate(empty)
    assert empty["summary"]["candidates"] == 0
    assert empty["summary"]["cost_usd_per_verified_commit"] is None
    assert empty["summary"]["cache_target_met"] is False
    assert empty["entries"] == []

    unapproved = krisis_evaluation(replay(_sample_records()))  # no verdicts/contract -> 0 approved
    KRISIS_VALIDATOR.validate(unapproved)
    assert unapproved["summary"]["approved_runs"] == 0
    assert unapproved["summary"]["cost_usd_per_verified_commit"] is None
    assert all(entry["cost_usd_per_verified_commit"] is None for entry in unapproved["entries"])

    with pytest.raises(ValueError, match="not_krisis_evaluation"):
        parse_krisis_evaluation(json.dumps({"schema": "other", "schema_version": 1}))
    with pytest.raises(ValueError, match="invalid_cache_hit_target"):
        krisis_evaluation([], cache_hit_target=1.5)
    with pytest.raises(ValueError, match="invalid_group_by"):
        krisis_evaluation([], by="provider")
    with pytest.raises(ValueError, match="invalid_evaluator_id"):
        krisis_evaluation([], evaluator_id="   ")


def test_techne_eval_cli_supports_krisis_praxis_and_jsonl_offline(tmp_path, capsys, monkeypatch):
    async def no_network(*args, **kwargs):
        raise AssertionError("techne eval must stay offline")
    monkeypatch.setattr(httpx.AsyncClient, "send", no_network)

    telemetry_dir = tmp_path / "telemetry"
    telemetry_dir.mkdir()
    (telemetry_dir / "run.jsonl").write_text("\n".join(r.to_json() for r in _sample_records()) + "\n")
    verdicts_file = tmp_path / "verdicts.json"
    verdicts_file.write_text(json.dumps({"p1": False, "p2": True, "p3": True}))
    out_file = tmp_path / "krisis-report.json"

    # Krisis format with --verdicts, --by pair, --cache-target, and --out
    assert main(["eval", str(telemetry_dir), "--verdicts", str(verdicts_file), "--by", "pair",
                 "--format", "krisis", "--evaluator-id", "krisis-pair", "--cache-target", "0.35",
                 "--out", str(out_file)]) == 0
    report = parse_krisis_evaluation(out_file.read_text())
    KRISIS_VALIDATOR.validate(report)
    assert report["group_by"] == "pair"
    assert report["entries"][0]["key"] == "budget/small+sha256:bbb"
    assert report["entries"][0]["approval_rate"] == 1.0
    assert report["summary"]["cache_target_met"] is True

    # Krisis format with --contract to stdout
    assert main(["eval", str(telemetry_dir), "--contract", str(ROUTING_CONTRACT), "--format", "krisis"]) == 0
    stdout_report = parse_krisis_evaluation(capsys.readouterr().out)
    KRISIS_VALIDATOR.validate(stdout_report)
    assert stdout_report["entries"][0]["key"] == "premium/big"

    # Praxis Evaluation format
    assert main(["eval", str(telemetry_dir), "--contract", str(ROUTING_CONTRACT), "--format", "praxis",
                 "--evaluator-id", "praxis-ci"]) == 0
    praxis_eval = json.loads(capsys.readouterr().out)
    assert praxis_eval["evaluator_id"] == "praxis-ci"
    assert praxis_eval["status"] == "ok"
    assert praxis_eval["scores"][0] == ["premium/big", 1.0]

    # Default jsonl format remains backward compatible
    assert main(["eval", str(telemetry_dir), "--contract", str(ROUTING_CONTRACT)]) == 0
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert [row["key"] for row in lines] == ["premium/big", "budget/small"]


def test_techne_eval_cli_rejects_bad_arguments_fail_closed(tmp_path, capsys):
    telemetry_file = tmp_path / "run.jsonl"
    telemetry_file.write_text(_sample_records()[0].to_json() + "\n")

    assert main(["eval", str(telemetry_file), "--format", "krisis", "--cache-target", "2.0"]) == 2
    assert "invalid_argument" in capsys.readouterr().err

    bad_verdicts = tmp_path / "bad_verdicts.json"
    bad_verdicts.write_text(json.dumps({"p1": "yes"}))
    assert main(["eval", str(telemetry_file), "--verdicts", str(bad_verdicts)]) == 2
    assert "invalid_verdicts" in capsys.readouterr().err

    bad_contract = tmp_path / "bad_contract.json"
    bad_contract.write_text("{not json")
    assert main(["eval", str(telemetry_file), "--contract", str(bad_contract)]) == 2
    assert "invalid_contract" in capsys.readouterr().err
