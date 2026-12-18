"""``techne <plane> <command>``: offline tools for the Techne planes."""

import argparse
import asyncio
import os
import sys
from collections.abc import Callable
from pathlib import Path

from techne.contract import ContractError

Handler = Callable[[argparse.Namespace], int]


def _model_check(args: argparse.Namespace) -> int:
    from techne.weights.registry import Registry, check_weights

    registry = Registry.open(args.registry)
    ids = [args.model] if args.model else sorted(registry.manifests)
    failed = False
    for model_id in ids:
        for result in check_weights(registry.get(model_id)):
            print(f"{model_id}: {result.describe()}", file=sys.stdout if result.ok else sys.stderr)
            failed |= not result.ok
    return 1 if failed else 0


def _model_serve(args: argparse.Namespace) -> int:
    from techne.weights.registry import Registry
    from techne.weights.server import serve

    manifest = Registry.open(args.registry).get(args.model)
    bearer = os.environ.get(args.bearer_env) if args.bearer_env else None
    if args.bearer_env and not bearer:
        raise ContractError("unauthenticated_listener", f"{args.bearer_env} is not set")
    asyncio.run(serve(manifest, args.host, args.port, bearer))
    return 0


def _model_daemon(args: argparse.Namespace) -> int:
    from techne.weights.daemon import serve
    from techne.weights.registry import Registry

    bearer = os.environ.get(args.bearer_env) if args.bearer_env else None
    if args.bearer_env and not bearer:
        raise ContractError("unauthenticated_listener", f"{args.bearer_env} is not set")
    asyncio.run(serve(Registry.open(args.registry), uds=args.uds, port=args.port, bearer=bearer))
    return 0


def _keyring(variable: str) -> dict[str, bytes]:
    import json

    raw = os.environ.get(variable)
    if not raw:
        raise ContractError("goldset_signature_invalid", f"{variable} must hold a JSON object of key_id -> secret")
    return {key: str(value).encode() for key, value in json.loads(raw).items()}


def _model_train(args: argparse.Namespace) -> int:
    import json

    from techne.weights.manifest import load
    from techne.weights.training import GoldSet, Hyperparameters, train

    goldset = GoldSet.open(args.goldset, _keyring(args.keyring_env))
    base = load(args.base) if args.base else None
    receipt = train(goldset, args.out, args.model_id, Hyperparameters(epochs=args.epochs, features=args.features),
                    args.seed, base)
    print(json.dumps({"adapter": receipt["adapter"], "metrics": {k: v["macro_f1"] for k, v in receipt["metrics"].items()},
                      "experimental": receipt["experimental"]}, sort_keys=True))
    return 0


def _model_reproduce(args: argparse.Namespace) -> int:
    import json
    import tempfile

    from techne.weights.manifest import load
    from techne.weights.training import GoldSet, reproduce

    goldset = GoldSet.open(args.goldset, _keyring(args.keyring_env))
    with tempfile.TemporaryDirectory() as workdir:
        report = reproduce(args.receipt, goldset, load(args.base) if args.base else None, Path(workdir))
    print(json.dumps(report, sort_keys=True))
    return 0 if report["reproduced"] else 1


def _gate_key(variable: str) -> bytes:
    key = os.environ.get(variable)
    if not key:
        raise ContractError("promotion_gate_failed", f"{variable} (the verdict signing key) is not set")
    return key.encode()


def _model_gate(args: argparse.Namespace) -> int:
    import json

    from techne.contract import pretty
    from techne.weights.manifest import load
    from techne.weights.promotion import AliasStore, gate, load_gate

    store = AliasStore(args.aliases)
    verdict = gate(args.gate, load(args.candidate), store.target(load_gate(args.gate)["alias"]), _gate_key(args.key_env))
    args.verdict_out.write_bytes(pretty(verdict))
    print(json.dumps({"approved": verdict["approved"], "failures": verdict["failures"]}, sort_keys=True))
    return 0 if verdict["approved"] else 1


def _model_promote(args: argparse.Namespace) -> int:
    import json

    from techne.weights.promotion import AliasStore

    entry = AliasStore(args.aliases).promote(args.alias, json.loads(args.verdict.read_text()), args.manifest,
                                             _gate_key(args.key_env))
    print(json.dumps(entry, sort_keys=True))
    return 0


def _model_rollback(args: argparse.Namespace) -> int:
    import json

    from techne.weights.promotion import AliasStore

    print(json.dumps(AliasStore(args.aliases).rollback(args.alias), sort_keys=True))
    return 0


def _capture_ingest(args: argparse.Namespace) -> int:
    import json

    from techne.capture.archive import Archive

    archive = Archive(args.archive)
    capture = archive.ingest(args.file.read_bytes(), args.mime, args.at, args.source, args.policy)
    print(json.dumps(capture.to_dict(), sort_keys=True))
    return 0


def _capture_verify(args: argparse.Namespace) -> int:
    from techne.capture.archive import Archive

    archive = Archive(args.archive)
    if args.recover:
        print(archive.recover(), file=sys.stderr)
    problems = archive.verify()
    for problem in problems:
        print(problem, file=sys.stderr)
    if not problems:
        print("ok")
    return 1 if problems else 0


def _compose_validate(args: argparse.Namespace) -> int:
    from techne.compose.schema import parse

    parse(args.file.read_bytes())
    print("ok")
    return 0


def _compose_fmt(args: argparse.Namespace) -> int:
    from techne.compose.schema import parse, serialize

    source = args.file.read_bytes()
    formatted = serialize(parse(source))
    if args.check:
        if formatted != source:
            print(f"{args.file} is not canonical", file=sys.stderr)
            return 1
        return 0
    args.file.write_bytes(formatted)
    return 0


def _compose_diff(args: argparse.Namespace) -> int:
    import json

    from techne.compose.schema import diff, parse

    print(json.dumps(diff(parse(args.before.read_bytes()), parse(args.after.read_bytes())), indent=2))
    return 0


def _override_keys(variable: str) -> dict[str, bytes]:
    import json

    raw = os.environ.get(variable)
    return {k: str(v).encode() for k, v in json.loads(raw).items()} if raw else {}


def _compose_lock(args: argparse.Namespace) -> int:
    from techne.compose.citations import FixtureNoesis, Project, lock

    entries = lock(Project(args.project), FixtureNoesis(args.noesis))["entries"]
    print(f"locked {len(entries)} citation(s)")
    return 0


def _compose_audit(args: argparse.Namespace) -> int:
    import json

    from techne.compose.citations import FixtureNoesis, Project, audit

    found = audit(Project(args.project), FixtureNoesis(args.noesis))
    print(json.dumps(found, indent=2, sort_keys=True))
    return 1 if found else 0


def _compose_build(args: argparse.Namespace) -> int:
    import json

    from techne.compose.build import build
    from techne.compose.citations import FixtureNoesis, Project, export_release

    project = Project(args.project)
    if args.release:
        if args.noesis is None:
            raise ContractError("unverifiable_citation", "--release needs --noesis to re-check every citation")
        export_release(project, FixtureNoesis(args.noesis), args.out / "release", _override_keys(args.keys_env))
    manifest = build(project, args.out, tuple(args.targets.split(",")))
    print(json.dumps({t: v["tree_sha256"] for t, v in manifest["targets"].items()}, sort_keys=True))
    return 0


def _compose_verify_export(args: argparse.Namespace) -> int:
    from techne.compose.citations import verify_export

    problems = verify_export(args.export, _override_keys(args.keys_env))
    for problem in problems:
        print(problem, file=sys.stderr)
    print("ok" if not problems else "failed")
    return 1 if problems else 0


def _sim_run(args: argparse.Namespace) -> int:
    import json

    from techne.sim.kernel import run

    bundle = run(args.manifest, args.store)
    print(json.dumps({"run_id": bundle["run_id"], "summary_sha256": bundle["summary_sha256"],
                      "nodes": len(bundle["nodes"]), "status": bundle["status"]}, sort_keys=True))
    return 0


def _sim_sweep(args: argparse.Namespace) -> int:
    import json

    from techne.sim.sweep import finalize, run_sweep

    bundle = finalize(args.spec, args.store) if args.finalize else run_sweep(args.spec, args.store)
    print(json.dumps({"run_id": bundle["run_id"], "status": bundle["status"], "samples_done": bundle["samples_done"]},
                     sort_keys=True))
    return 0 if bundle["status"] == "converged" else 1


def build_parser() -> tuple[argparse.ArgumentParser, dict[tuple[str, str], Handler]]:
    parser = argparse.ArgumentParser(prog="techne")
    planes = parser.add_subparsers(dest="plane", required=True)
    handlers: dict[tuple[str, str], Handler] = {}

    model = planes.add_parser("model", help="local weights (MODEL-01..04)").add_subparsers(dest="command", required=True)
    check = model.add_parser("check", help="verify every pinned weight digest; exit 1 on any mismatch")
    check.add_argument("--registry", type=Path, required=True)
    check.add_argument("--model")
    handlers["model", "check"] = _model_check
    serve = model.add_parser("serve", help="serve a verified chat model as an OpenAI-compatible endpoint")
    serve.add_argument("--registry", type=Path, required=True)
    serve.add_argument("--model", required=True)
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    serve.add_argument("--bearer-env")
    handlers["model", "serve"] = _model_serve
    daemon = model.add_parser("daemon", help="unified embedding/classifier daemon (MODEL-02)")
    daemon.add_argument("--registry", type=Path, required=True)
    daemon.add_argument("--uds", help="Unix socket path (preferred)")
    daemon.add_argument("--port", type=int, default=8300)
    daemon.add_argument("--bearer-env", help="required for the loopback HTTP listener")
    handlers["model", "daemon"] = _model_daemon
    train = model.add_parser("train", help="train a classifier adapter from a signed goldset.v1 (MODEL-03)")
    train.add_argument("--goldset", type=Path, required=True)
    train.add_argument("--out", type=Path, required=True)
    train.add_argument("--model-id", required=True)
    train.add_argument("--base", type=Path, help="base classifier model-manifest.v1 to warm-start from")
    train.add_argument("--seed", type=int, required=True)
    train.add_argument("--epochs", type=int, default=30)
    train.add_argument("--features", type=int, default=1024)
    train.add_argument("--keyring-env", default="TECHNE_GOLDSET_KEYS")
    handlers["model", "train"] = _model_train
    again = model.add_parser("reproduce", help="retrain from a training-receipt.v1 and report drift")
    again.add_argument("--receipt", type=Path, required=True)
    again.add_argument("--goldset", type=Path, required=True)
    again.add_argument("--base", type=Path)
    again.add_argument("--keyring-env", default="TECHNE_GOLDSET_KEYS")
    handlers["model", "reproduce"] = _model_reproduce
    gated = model.add_parser("gate", help="run the frozen eval suite and write a signed promotion-verdict.v1")
    gated.add_argument("--gate", type=Path, required=True)
    gated.add_argument("--candidate", type=Path, required=True)
    gated.add_argument("--aliases", type=Path, required=True)
    gated.add_argument("--verdict-out", type=Path, required=True)
    gated.add_argument("--key-env", default="TECHNE_GATE_KEY")
    handlers["model", "gate"] = _model_gate
    promote = model.add_parser("promote", help="move an alias with an approved verdict (atomic, logged)")
    promote.add_argument("--aliases", type=Path, required=True)
    promote.add_argument("--alias", required=True)
    promote.add_argument("--verdict", type=Path, required=True)
    promote.add_argument("--manifest", type=Path, required=True)
    promote.add_argument("--key-env", default="TECHNE_GATE_KEY")
    handlers["model", "promote"] = _model_promote
    rollback = model.add_parser("rollback", help="move an alias back to its logged rollback target")
    rollback.add_argument("--aliases", type=Path, required=True)
    rollback.add_argument("--alias", required=True)
    handlers["model", "rollback"] = _model_rollback

    capture = planes.add_parser("capture", help="raw capture archive (CAPTURE-01..04)").add_subparsers(
        dest="command", required=True)
    ingest = capture.add_parser("ingest", help="store a raw blob (write-once) and journal the capture")
    ingest.add_argument("--archive", type=Path, required=True)
    ingest.add_argument("--file", type=Path, required=True)
    ingest.add_argument("--mime", required=True)
    ingest.add_argument("--source", required=True)
    ingest.add_argument("--at", required=True, help="captured_at_utc, ISO-8601 ending in Z")
    ingest.add_argument("--policy", default="none", help="redaction policy version")
    handlers["capture", "ingest"] = _capture_ingest
    verify = capture.add_parser("verify", help="offline: every blob digest and every locator.v1 resolves")
    verify.add_argument("--archive", type=Path, required=True)
    verify.add_argument("--recover", action="store_true", help="first remove uncommitted crash leftovers")
    handlers["capture", "verify"] = _capture_verify

    compose = planes.add_parser("compose", help="composition graph and builds (COMPOSE-01..04)").add_subparsers(
        dest="command", required=True)
    validate = compose.add_parser("validate", help="validate a composition.v1 source (closed schema)")
    validate.add_argument("file", type=Path)
    handlers["compose", "validate"] = _compose_validate
    fmt = compose.add_parser("fmt", help="rewrite a composition in its canonical byte form")
    fmt.add_argument("file", type=Path)
    fmt.add_argument("--check", action="store_true")
    handlers["compose", "fmt"] = _compose_fmt
    semantic = compose.add_parser("diff", help="semantic diff of two drafts by block, citation and role")
    semantic.add_argument("before", type=Path)
    semantic.add_argument("after", type=Path)
    handlers["compose", "diff"] = _compose_diff
    for name, handler, text in (("lock", _compose_lock, "pin every citation to its Noesis evidence bundle"),
                                ("audit", _compose_audit, "re-check the lock against Noesis's current state")):
        command = compose.add_parser(name, help=text)
        command.add_argument("project", type=Path)
        command.add_argument("--noesis", type=Path, required=True, help="directory of noesis-evidence.v1 bundles")
        handlers["compose", name] = handler
    build = compose.add_parser("build", help="gated build; --release refuses unverified factual blocks")
    build.add_argument("project", type=Path)
    build.add_argument("--release", action="store_true")
    build.add_argument("--noesis", type=Path)
    build.add_argument("--out", type=Path, required=True)
    build.add_argument("--targets", default="pdf,html,deck,av")
    build.add_argument("--keys-env", default="TECHNE_OVERRIDE_KEYS")
    handlers["compose", "build"] = _compose_build
    verify_export = compose.add_parser("verify-export", help="offline check of a release export's citation proofs")
    verify_export.add_argument("export", type=Path)
    verify_export.add_argument("--keys-env", default="TECHNE_OVERRIDE_KEYS")
    handlers["compose", "verify-export"] = _compose_verify_export

    sim = planes.add_parser("sim", help="deterministic experiments (SIM-01..04)").add_subparsers(
        dest="command", required=True)
    sim_run = sim.add_parser("run", help="run an experiment.v1 in a guarded interpreter; write its run-bundle.v1")
    sim_run.add_argument("manifest", type=Path)
    sim_run.add_argument("--store", type=Path, required=True)
    handlers["sim", "run"] = _sim_run
    sweep = sim.add_parser("sweep", help="baseline vs interventions under a sample budget (sweep.v1)")
    sweep.add_argument("spec", type=Path)
    sweep.add_argument("--store", type=Path, required=True)
    sweep.add_argument("--finalize", action="store_true", help="bundle the persisted chunks (after a crash)")
    handlers["sim", "sweep"] = _sim_sweep
    return parser, handlers


def main(argv: list[str] | None = None) -> int:
    parser, handlers = build_parser()
    args = parser.parse_args(argv)
    try:
        return handlers[args.plane, args.command](args)
    except ContractError as exc:
        print(f"{exc.code}: {exc.detail}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
