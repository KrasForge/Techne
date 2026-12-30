"""``techne``: fenced worker server (``serve``), agent runs on this machine (``run``, ``resume``,
``cost``, ``replay``, ``check``, ``eval``, ``skeleton``) and, as ``techne <plane> <command>``,
offline tools for the Techne planes."""

import argparse
import asyncio
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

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


def _noesis_source(args: argparse.Namespace) -> Any:
    from techne.compose.citations import FixtureNoesis
    from techne.compose.noesis import DEFAULT_NOESIS_TOKEN_ENV, LiveNoesis, NoesisTLSConfig

    tls_given = any((args.noesis_cert, args.noesis_key, args.noesis_ca))
    if args.noesis is not None:
        if tls_given:
            raise ContractError("invalid_tls_config", "--noesis-cert/--noesis-key/--noesis-ca require --noesis-url")
        return FixtureNoesis(args.noesis)
    if args.noesis_url is not None:
        token_env = str(args.noesis_token_env or DEFAULT_NOESIS_TOKEN_ENV)
        raw_token = os.environ.get(token_env)
        token = raw_token.strip() if raw_token and raw_token.strip() else None
        if token is None and token_env != DEFAULT_NOESIS_TOKEN_ENV:
            raise ContractError("noesis_auth_failed", f"{token_env} is not set")
        tls = NoesisTLSConfig(cert=args.noesis_cert, key=args.noesis_key, ca=args.noesis_ca) if tls_given else None
        return LiveNoesis(args.noesis_url, token=token, tls=tls)
    return None


def _add_noesis_options(parser: argparse.ArgumentParser, *, required: bool) -> None:
    from techne.compose.noesis import DEFAULT_NOESIS_TOKEN_ENV

    source = parser.add_mutually_exclusive_group(required=required)
    source.add_argument("--noesis", type=Path, help="directory of noesis-evidence.v1 bundles")
    source.add_argument("--noesis-url", help="live Noesis v2.1 HTTP/MCP endpoint URL (e.g. https://127.0.0.1:8100/mcp)")
    parser.add_argument("--noesis-token-env", default=DEFAULT_NOESIS_TOKEN_ENV,
                        help=f"environment variable holding the Noesis Bearer token (default: {DEFAULT_NOESIS_TOKEN_ENV})")
    parser.add_argument("--noesis-cert", type=Path, help="client TLS certificate for mTLS with --noesis-url")
    parser.add_argument("--noesis-key", type=Path, help="client TLS private key for mTLS with --noesis-url")
    parser.add_argument("--noesis-ca", type=Path, help="CA certificate bundle for verifying --noesis-url")


def _compose_lock(args: argparse.Namespace) -> int:
    from techne.compose.citations import Project, lock

    noesis = _noesis_source(args)
    assert noesis is not None
    entries = lock(Project(args.project), noesis)["entries"]
    print(f"locked {len(entries)} citation(s)")
    return 0


def _compose_audit(args: argparse.Namespace) -> int:
    import json

    from techne.compose.citations import Project, audit

    noesis = _noesis_source(args)
    assert noesis is not None
    found = audit(Project(args.project), noesis)
    print(json.dumps(found, indent=2, sort_keys=True))
    return 1 if found else 0


def _compose_build(args: argparse.Namespace) -> int:
    import json

    from techne.compose.build import build
    from techne.compose.citations import Project, export_release

    project = Project(args.project)
    if args.release:
        noesis = _noesis_source(args)
        if noesis is None:
            raise ContractError("unverifiable_citation", "--release needs --noesis or --noesis-url to re-check every citation")
        export_release(project, noesis, args.out / "release", _override_keys(args.keys_env))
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


def _harness_config(path: Path) -> Any:
    import tomllib

    from praxis_harness.cli import load_config

    try:
        return load_config(path, standalone=True)
    except (OSError, ValueError, KeyError, TypeError, tomllib.TOMLDecodeError) as exc:
        raise ContractError("invalid_config", str(exc)) from None


def _pairs(items: list[str]) -> dict[str, Any]:
    import json

    found: dict[str, Any] = {}
    for item in items:
        key, separator, value = item.partition("=")
        if not separator:
            raise ContractError("invalid_argument", f"{item!r} is not <name>=<value>")
        try:
            found[key] = json.loads(value)
        except ValueError:
            found[key] = value
    return found


def _report(run: Any, outcome: Any, state: Path) -> int:
    print(f"{run.process_id}: {outcome.reason}" + (f" ({outcome.stderr})" if outcome.stderr else ""), file=sys.stderr)
    if outcome.reason == "harness_completed":
        print(outcome.stdout)
        return 0
    if outcome.reason == "harness_result_unreviewed":
        print("No critic has checked this result: that needs a run through Praxis.", file=sys.stderr)
        print(outcome.stdout)
        return 4
    print(f"continue with: techne resume {run.process_id} --state {state}", file=sys.stderr)
    return 3


def _run(args: argparse.Namespace) -> int:
    from praxis_harness.local import drive, parse_grant, plan

    config = _harness_config(args.config)
    harness: dict[str, Any] = {k: v for k, v in (("profile", args.profile), ("phase", args.phase), ("model", args.model),
                                               ("depth", args.depth))
                               if v is not None}
    if args.limit:
        harness["limits"] = _pairs(args.limit)
    run = plan(config, args.config, args.state, args.workspace, args.objective, process_id=args.id, harness=harness,
               inputs=_pairs(args.input), grants=[parse_grant(g) for g in args.grant])
    run.save(args.state)
    return _report(run, asyncio.run(drive(config, args.state, run)), args.state)


def _resume(args: argparse.Namespace) -> int:
    from praxis_harness.local import LocalRun, drive

    run = LocalRun.load(args.state, args.process)
    config = _harness_config(args.config or Path(run.config))
    return _report(run, asyncio.run(drive(config, args.state, run, resume=True, phase=args.phase, message=args.message)),
                   args.state)


def _cost(args: argparse.Namespace) -> int:
    import json

    from praxis_harness.local import open_ledger

    ledger = open_ledger(args.state)
    rows = [ledger.session(p) for p in ([args.process] if args.process else ledger.processes())]
    if args.json:
        print(json.dumps([{k: r[k] for k in ("process_id", "status", "budget")} | {"turns": len(r["turns"])} for r in rows],
                         sort_keys=True))
        return 0
    print(f"{'process':<34}{'turns':>6}{'input':>12}{'cached':>8}{'output':>9}{'USD':>11}  status")
    for row in rows:
        spent, usages = row["budget"]["spent"], [t["usage"] for t in row["turns"]]
        cached = sum(u.get("cache_read_input_tokens", 0) for u in usages) / (spent["input_tokens"] or 1)
        print(f"{row['process_id']:<34}{len(row['turns']):>6}{spent['input_tokens']:>12}{cached:>8.0%}"
              f"{spent['output_tokens']:>9}{spent['cost_usd']:>11.4f}  {row['status']}")
    return 0


def _replay(args: argparse.Namespace) -> int:
    """Read a run back from its ledger; a changed entry breaks the hash chain and is an error."""
    import json

    from praxis_harness.local import open_ledger

    ledger = open_ledger(args.state)
    if args.session:
        print(json.dumps(ledger.session(args.process), indent=1, sort_keys=True))
        return 0
    rows = ledger.rows(args.process)
    if not rows:
        raise ContractError("process_not_found", args.process)
    for turn, kind, body in rows:
        print(json.dumps({"turn": turn, "kind": kind, **body}, ensure_ascii=False, sort_keys=True))
    return 0


def _check(args: argparse.Namespace) -> int:
    from praxis_harness.cli import check

    problems = check(_harness_config(args.config))
    for problem in problems:
        print(problem, file=sys.stderr)
    if not problems:
        print("ok")
    return 1 if problems else 0


def _serve(args: argparse.Namespace) -> int:
    """Run the fenced Praxis RemoteExecutor worker server (delegates to ``praxis_harness.cli``)."""
    from praxis_harness.cli import main as worker_main

    return worker_main(["serve", "--config", str(args.config)])


def _eval(args: argparse.Namespace) -> int:
    """Rank models by approval, cost and cache use, from the telemetry the runs left in their workspaces."""
    import json
    from dataclasses import asdict

    from praxis.kernel.contracts import Contract

    from praxis_harness.telemetry import TurnTelemetry, evaluation, krisis_evaluation, krisis_to_json, replay

    records = []
    for path in args.telemetry:
        for file in sorted(path.rglob("*.jsonl")) if path.is_dir() else [path]:
            try:
                records += [TurnTelemetry.from_json(line) for line in file.read_text().splitlines() if line.strip()]
            except (OSError, ValueError, KeyError, TypeError) as exc:
                raise ContractError("not_turn_telemetry", f"{file}: {exc}") from None
    verdicts: dict[str, bool] | None = None
    if args.verdicts:
        try:
            loaded = json.loads(args.verdicts.read_text())
        except (OSError, ValueError) as exc:
            raise ContractError("invalid_verdicts", f"{args.verdicts}: {exc}") from None
        if not isinstance(loaded, dict) or not all(isinstance(k, str) and isinstance(v, bool) for k, v in loaded.items()):
            raise ContractError("invalid_verdicts", f"{args.verdicts}: expected JSON object of process_id -> boolean")
        verdicts = loaded
    contract: Contract | None = None
    if args.contract:
        try:
            contract = Contract.from_json(args.contract.read_text())
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise ContractError("invalid_contract", f"{args.contract}: {exc}") from None
    scores = replay(records, contract=contract, verdicts=verdicts, by=args.by)
    if args.format == "krisis":
        try:
            rendered = krisis_to_json(krisis_evaluation(
                scores, evaluator_id=args.evaluator_id, by=args.by, cache_hit_target=args.cache_target))
        except ValueError as exc:
            raise ContractError("invalid_argument", str(exc)) from None
    elif args.format == "praxis":
        try:
            rendered = evaluation(scores, evaluator_id=args.evaluator_id).to_json()
        except ValueError as exc:
            raise ContractError("invalid_argument", str(exc)) from None
    else:
        rendered = "\n".join(json.dumps(asdict(score), sort_keys=True) for score in scores)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered + ("\n" if rendered else ""))
    elif rendered:
        print(rendered)
    return 0


def _playbook_lint(args: argparse.Namespace) -> int:
    import json

    from praxis_harness.profiles import lint

    found = lint(args.paths)
    if args.json:
        print(json.dumps(found, indent=1, sort_keys=True))
    else:
        for row in found:
            print(f"{row['file']}: " + (f"ok {row['digest']}" if row["ok"] else f"{row['code']}: {row['detail']}"),
                  file=sys.stdout if row["ok"] else sys.stderr)
    return 0 if all(row["ok"] for row in found) else 1


def _playbook_list(args: argparse.Namespace) -> int:
    import json

    from praxis_harness.profiles import ProfileLibrary

    print(json.dumps(ProfileLibrary.load(args.directory).catalogue(), indent=1, sort_keys=True))
    return 0


def _worktree_park(args: argparse.Namespace) -> int:
    import json

    from techne.worktree import load_repositories, park

    print(json.dumps(park(load_repositories(args.config), args.repository, args.next), indent=1, sort_keys=True))
    return 0


def _worktree_compare(args: argparse.Namespace) -> int:
    import json

    from techne.worktree import compare, load_repositories

    try:
        record = json.loads(args.record.read_text())
    except (OSError, ValueError) as exc:
        raise ContractError("invalid_record", str(exc)) from None
    found = compare(load_repositories(args.config), record)
    print(json.dumps(found, indent=1, sort_keys=True))
    return 0 if found["same"] else 1


def _worktree_serve(args: argparse.Namespace) -> int:
    from techne.worktree import load_repositories, serve

    bearer = os.environ.get(args.bearer_env)
    if not bearer:
        raise ContractError("unauthenticated_listener", f"{args.bearer_env} is not set")
    serve(load_repositories(args.config), bearer, args.host, args.port, args.certfile, args.keyfile, args.client_ca)
    return 0


def _skeleton(args: argparse.Namespace) -> int:
    from praxis_harness.skeleton import language_of, skeletonize

    language = args.language or language_of(str(args.file))
    if language is None:
        raise ContractError("unsupported_language", str(args.file))
    print(skeletonize(args.file.read_text(errors="replace"), language), end="")
    return 0


def _add_harness(commands: Any, handlers: dict[tuple[str, str], Handler]) -> None:
    from praxis_harness.local import default_state

    def add(name: str, handler: Handler, text: str) -> argparse.ArgumentParser:
        parser: argparse.ArgumentParser = commands.add_parser(name, help=text)
        parser.set_defaults(command="")
        handlers[name, ""] = handler
        return parser

    def state(parser: argparse.ArgumentParser) -> None:
        parser.add_argument("--state", type=Path, default=default_state(),
                            help="directory of the ledger; a worker's data_dir works too (default: %(default)s)")

    run = add("run", _run, "run an agent in a directory, sandboxed, with a ledger (TECHNE-208)")
    run.add_argument("objective")
    run.add_argument("--config", type=Path, required=True, help="worker.toml; registry and kernel settings are not needed")
    run.add_argument("--workspace", type=Path, default=Path("."))
    run.add_argument("--id", help="process id (default: random)")
    run.add_argument("--profile", help="a profile of the config's profiles_dir; its tools are granted to the run")
    run.add_argument("--phase", help="phase of the profile to start in")
    run.add_argument("--depth", choices=("recon", "deep", "campaign"), help="run the playbook as a mission with these limits")
    run.add_argument("--model", help="<provider>/<model id>")
    run.add_argument("--grant", action="append", default=[], metavar="RESOURCE:ACTION:SCOPE",
                     help="e.g. executor:execute:mcp:noesis/search or network:connect:api.example.org")
    run.add_argument("--limit", action="append", default=[], metavar="NAME=VALUE",
                     help="input_tokens, output_tokens, cost_usd, wall_seconds or unproductive_turns")
    run.add_argument("--input", action="append", default=[], metavar="NAME=VALUE")
    state(run)
    resume = add("resume", _resume, "continue a run where it stopped; no finished tool call runs again")
    resume.add_argument("process")
    resume.add_argument("--config", type=Path, help="default: the one the run was started with")
    resume.add_argument("--phase", help="go on in another phase of the profile")
    resume.add_argument("--message", help="guidance to add")
    state(resume)
    cost = add("cost", _cost, "tokens, cache use and USD per run")
    cost.add_argument("process", nargs="?")
    cost.add_argument("--json", action="store_true")
    state(cost)
    replay = add("replay", _replay, "print a run's verified ledger, step by step")
    replay.add_argument("process")
    replay.add_argument("--session", action="store_true", help="print its techne.session-v2 document instead")
    state(replay)
    add("check", _check, "check a config: sandbox, TLS files, playbooks, profiles").add_argument(
        "--config", type=Path, required=True)
    add("serve", _serve, "run the fenced Praxis worker server (TECHNE-207)").add_argument(
        "--config", type=Path, required=True)
    evaluate = add("eval", _eval, "rank models from the runs' telemetry files, offline (Krisis / Praxis)")
    evaluate.add_argument("telemetry", type=Path, nargs="+", help=".jsonl files, or directories to search")
    evaluate.add_argument("--verdicts", type=Path, help="JSON object of process id -> approved")
    evaluate.add_argument("--contract", type=Path, help="Praxis Contract JSON to check required_outputs offline")
    evaluate.add_argument("--by", choices=("model", "pair"), default="model")
    evaluate.add_argument("--format", choices=("jsonl", "krisis", "praxis"), default="jsonl",
                          help="jsonl (one Score per line), krisis (krisis.eval-v1 envelope) or praxis (Evaluation)")
    evaluate.add_argument("--evaluator-id", default="techne-routing-replay",
                          help="evaluator id recorded in krisis/praxis output")
    evaluate.add_argument("--cache-target", type=float, default=0.85,
                          help="minimum prompt-cache hit ratio for Krisis cache_target_met (default: 0.85)")
    evaluate.add_argument("--out", type=Path, help="write output to a file instead of stdout")
    skeleton = add("skeleton", _skeleton, "print source code with its function bodies cut out (TECHNE-202)")
    skeleton.add_argument("file", type=Path)
    skeleton.add_argument("--language", choices=("python", "rust", "c", "cpp", "java", "solidity"))


def build_parser() -> tuple[argparse.ArgumentParser, dict[tuple[str, str], Handler]]:
    parser = argparse.ArgumentParser(prog="techne")
    planes = parser.add_subparsers(dest="plane", required=True)
    handlers: dict[tuple[str, str], Handler] = {}
    _add_harness(planes, handlers)

    playbook = planes.add_parser("playbook", help="playbook files, offline").add_subparsers(dest="command", required=True)
    linted = playbook.add_parser("lint", help="check playbook files or directories; exit 1 on any problem")
    linted.add_argument("paths", type=Path, nargs="+")
    linted.add_argument("--json", action="store_true")
    handlers["playbook", "lint"] = _playbook_lint
    listed = playbook.add_parser("list", help="print the catalogue of a directory as JSON")
    listed.add_argument("directory", type=Path)
    handlers["playbook", "list"] = _playbook_list

    worktree = planes.add_parser("worktree", help="state of a working copy for parked work, read only").add_subparsers(
        dest="command", required=True)
    parked = worktree.add_parser("park", help="print branch, commit and digests of all changes as JSON")
    parked.add_argument("repository", help="a name from [repositories]")
    parked.add_argument("--next", default="", help="the next verification command; kept as text, never run")
    handlers["worktree", "park"] = _worktree_park
    compared = worktree.add_parser("compare", help="name what differs from a parked record; exit 1 if anything does")
    compared.add_argument("record", type=Path)
    handlers["worktree", "compare"] = _worktree_compare
    served = worktree.add_parser("serve", help="offer both as MCP tools")
    served.add_argument("--host", default="127.0.0.1")
    served.add_argument("--port", type=int, default=8730)
    served.add_argument("--bearer-env", default="TECHNE_WORKTREE_TOKEN")
    for option in ("--certfile", "--keyfile", "--client-ca"):
        served.add_argument(option)
    handlers["worktree", "serve"] = _worktree_serve
    for command in (parked, compared, served):
        command.add_argument("--config", type=Path, required=True, help="TOML file with [repositories]")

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
        _add_noesis_options(command, required=True)
        handlers["compose", name] = handler
    build = compose.add_parser("build", help="gated build; --release refuses unverified factual blocks")
    build.add_argument("project", type=Path)
    build.add_argument("--release", action="store_true")
    _add_noesis_options(build, required=False)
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
    except ValueError as exc:
        if not hasattr(exc, "code"):  # our own errors carry one; anything else is a bug
            raise
        print(exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
