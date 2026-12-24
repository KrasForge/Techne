---
type: Operations
title: "Configuration and deployment"
description: "worker.toml, the preflight check, TLS, the container image, supervision and shutdown."
tags: [configuration, deployment, tls, container]
verified:
  - by: openwiki/0.11.0
    at: 2026-12-23T21:35:58.704Z
sources:
  - id: openwiki-source-bb1ebe868e35e9e500714501
    resource: repo://Dockerfile
  - id: openwiki-source-9a93b153079bea32c329777f
    resource: repo://src/praxis_harness/cli.py
  - id: openwiki-source-8d6e182bf7f22cdc1ef1dfaa
    resource: repo://src/praxis_harness/tls.py
generated: { by: "claude-code", at: "2026-12-23T21:35:58.704Z" }
---

# Configuration and deployment

A worker is one process with one TOML file and one data directory. `examples/worker.toml` is the commented reference for every setting.

## Configuration

`load_config` refuses unknown settings, so a typing error is not silently ignored. Tokens and API keys are never in the file. It names environment variables (`registry_token_env`, `kernel_token_env`, `api_key_env`, `bearer_env`), and the values are read from there.

| Section | Contents |
| --- | --- |
| top level | Identity, `data_dir`, registry URL, tokens, capacity, lease, `drain_seconds`, `default_model`, `profiles_dir` |
| `[server]` | Listener and its TLS files |
| `[providers.*]`, `[prices.*]`, `[routing.*]` | [Models](../context/prompt-and-providers.md), cost and model choice |
| `[mcp.*]` | [Connected servers](../capabilities/mcp-bridge.md) |
| `[playbooks.*]` | [Pinned playbooks](../capabilities/profiles-and-playbooks.md) |
| `[limits]` | Ceilings for every run |
| `[secrets.*]` | Bindings, sources and hosts of [secrets](../security/sandbox-and-secrets.md) |

In Kubernetes, `worker_id_env = "POD_NAME"` takes the identity from the environment.

## Preflight

`praxis-harness check --config worker.toml` checks without contacting anyone whether:

- Bubblewrap works on this machine;
- certificate settings come in complete pairs and the files exist;
- a listener outside loopback requires client certificates;
- every playbook and profile loads and matches its digest.

Run it in the same environment as the worker. Bubblewrap needs user namespaces, and containers often forbid them.

## Connections and TLS

Traffic goes both ways: the worker calls the registry, and the kernel calls the worker's listener on port 8710.

- `registry_url` is the Praxis host's `[server]`, or its `[worker_server]` when it has one. In that case the old port answers 421 and the worker reports `worker_api_moved`.
- `registry_ca_file` and the `registry_client_*` files set up mutual TLS to the host.
- `[server] tls_*` protects the listener.

Renewed certificates are picked up without a restart. A changed `tls_client_ca` needs one.

## The image

The `Dockerfile` builds from a Python image pinned by digest and runs as user 1000. The packages are installed into the image's own Python, because Bubblewrap mounts `/usr` and commands in the sandbox import the package too. The image expects the configuration at `/etc/techne/config/worker.toml`, and has the shipped profiles at `/usr/share/techne/profiles`.

In Kubernetes the pod needs `hostUsers: false` and a seccomp profile that allows user namespaces. Mount a persistent volume at `/var/lib/praxis-harness`. It holds the ledger, the checkpoints and the generation that a restart replaces.

## Supervision and shutdown

| Exit status | Meaning | Supervisor |
| --- | --- | --- |
| 0 | Ended after a drain | Nothing to do |
| 1 | The fence was lost | Restart with the same `data_dir` |

The first SIGTERM starts a [drain](../architecture/worker-lifecycle.md), the second ends the worker at once. Set the stop timeout to more than `drain_seconds` plus 15 seconds, for example 120 seconds with the default of 90.

`worker.db` grows with every run, because the [ledger](../state/checkpoints-and-ledger.md) is append-only. When a new Praxis version changes the store's layout, the old file is kept next to it as a backup.
