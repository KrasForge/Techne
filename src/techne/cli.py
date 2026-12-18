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
    return parser, handlers


def main(argv: list[str] | None = None) -> int:
    parser, handlers = build_parser()
    args = parser.parse_args(argv)
    try:
        return handlers[args.plane, args.command](args)
    except ContractError as exc:
        print(f"{exc.code}: {exc.detail}", file=sys.stderr)
        return 2
