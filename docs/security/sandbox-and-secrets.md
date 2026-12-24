---
type: Security
title: "Sandbox, egress and secrets"
description: "Bubblewrap confinement, the CONNECT proxy for granted hosts, phantom secret handles and scrubbing."
tags: [sandbox, egress, secrets, scrubbing]
verified:
  - by: openwiki/0.11.0
    at: 2026-12-23T21:35:58.704Z
sources:
  - id: openwiki-source-85232e5acf8563e75a16a8b5
    resource: repo://src/praxis_harness/egress.py
  - id: openwiki-source-379959e77393312f0c0f061d
    resource: repo://src/praxis_harness/sandbox.py
  - id: openwiki-source-c604909336d004fc48c9a698
    resource: repo://src/praxis_harness/scrub.py
generated: { by: "claude-code", at: "2026-12-23T21:35:58.704Z" }
---

# Sandbox, egress and secrets

Commands chosen by a model are untrusted code. `workspace_exec` runs them where they can change only the workspace, reach only granted hosts, and see no secret.

## The sandbox

`Sandbox` wraps Praxis's `LinuxIsolation`, which uses Bubblewrap: an empty root, read-only runtime mounts, a private `/tmp`, separate namespaces, and the workspace as the only writable bind. The environment is a fixed set of four variables plus granted secret bindings. The worker's own environment, with its tokens and API keys, is never passed on.

Each command starts in its own session, so the whole process group can be killed. A command that runs into its timeout is killed, and its output up to then is returned. If Bubblewrap does not work, runs are refused with `isolation_unavailable`; there is no fallback without a sandbox.

## Network

| Grant | What a command gets |
| --- | --- |
| None | No network |
| `network:connect:*` | The host's network |
| `network:connect:<host>` | Only that host, over HTTPS, through the proxy |

Bubblewrap can share all of the network or nothing. For single hosts the network namespace therefore stays empty, and the only way out is a UNIX socket on which the worker runs `EgressProxy`. A small relay inside the sandbox connects ordinary tools to it through `HTTPS_PROXY`.

The proxy accepts only `CONNECT` to port 443 of a granted host. Anything else gets `403 EgressForbidden`, or 405 for other methods. For most hosts it is a blind tunnel that sees nothing of the contents.

## Secrets

A secret is configured in three parts: the variable that commands see, the worker variable that holds the value, and the hosts it is for. A process needs `secret:read` for the name, as well as the network grant for the host.

The sandbox receives a *handle*, `phantom_<hex>`, never the value. For the hosts of a secret, the proxy ends TLS itself with a certificate authority that exists only for this attempt and that only this sandbox trusts. It replaces the handle in `Authorization` (also inside Basic credentials) or `x-api-key`, and sends the request on over verified TLS.

These cases are refused:

- a handle in another header, or for another host: `secret_not_for_this_destination`;
- a `Host` header that differs from the connection's host: `host_header_mismatch`. Otherwise one server could be used to reach another.

Values that come back in an answer are removed. The proxy asks for uncompressed answers, because a compressed echo could not be recognised.

This design excludes SSH keys, database passwords, request signing and clients that pin certificates or bring their own trust store.

## Scrubbing

`Scrubber` is the second line of defence. It works on tool results, model text, steering, the ledger and the final output, and replaces findings by `[REDACTED:<kind>:<sha8>]`. The short hash makes it possible to see that two places held the same secret. It finds:

- the values the worker itself holds, if they have at least six characters;
- known formats such as API keys, tokens, private keys, JWTs and RPC URLs with a key;
- BIP-39 mnemonics;
- random-looking values assigned to names such as `api_key`.

Pattern matching cannot be complete. A secret in an unknown format that the agent finds in the workspace can still reach the model provider.

Tests: `tests/test_sandbox.py`, `tests/test_egress.py` and `tests/test_phantom_secrets.py`.
