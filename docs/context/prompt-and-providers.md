---
type: Architecture
title: "Prompt prefix and model providers"
description: "The frozen prompt head, the guard that enforces an append-only transcript, and the streaming provider drivers."
tags: [prompt-cache, prefix, providers, streaming]
verified:
  - by: openwiki/0.11.0
    at: 2026-12-24T00:07:11.879Z
sources:
  - id: openwiki-source-5d3eb2022bb994e6df714457
    resource: repo://src/praxis_harness/executor.py
  - id: openwiki-source-0c8b777355b5ad73c3f92ea6
    resource: repo://src/praxis_harness/prefix.py
  - id: openwiki-source-32d0ce36401645aabb4b81f0
    resource: repo://src/praxis_harness/providers/base.py
  - id: openwiki-source-3a02cecdde9eefd4c50c6e2f
    resource: repo://src/praxis_harness/providers/gemini.py
generated: { by: "claude-code", at: "2026-12-24T00:07:11.879Z" }
---

# Prompt prefix and model providers

Providers charge much less for input tokens they have cached, and a cache hit needs a byte-identical prefix. An agent run sends the same growing conversation again and again, so one changed byte near the start multiplies its cost. Techne therefore treats the prefix as an invariant and fails when it breaks.

## The frozen head

The head is the system prompt, including the [playbooks](../capabilities/profiles-and-playbooks.md), plus the nine tool schemas. `freeze_head` checks it once and returns its digest, `prefix_sha256`:

- Tools must be in canonical order, with sorted keys in every object. Otherwise the reason is `tools_not_canonical`.
- The text may not contain a timestamp, ISO or epoch, within 36 hours of now. Such a value is nearly always a rendered clock, which would change the head on every run. Older dates that an author wrote into a playbook are allowed.

Both refuse the run as `prompt_prefix_mutated` before the first request.

## The guard

Each provider object owns a `PrefixGuard`. Before each request it compares the encoded messages with those of the last request. The head must have the same digest, and every earlier message must be unchanged; only additions at the end are allowed. Anthropic's `cache_control` markers move to the newest messages on every turn, so they are ignored in the comparison.

A violation ends the run as failed. It always means a bug in the harness, never a mistake of the model.

After a [resume](../state/checkpoints-and-ledger.md), `prime` feeds the restored transcript to the guard without sending it. The next request must then extend exactly the bytes that the provider may still have in its cache.

## Providers

`[providers.<name>]` sets a `kind`:

| Kind | For |
| --- | --- |
| `anthropic` | The Messages API |
| `openai_chat` | OpenAI, DeepSeek, vLLM, llama.cpp and other compatible servers |
| `gemini` | `streamGenerateContent` |

All of them stream server-sent events over plain `httpx`, without a vendor SDK. This matters for cancelling: leaving the iterator closes the connection at once, and the provider stops generating. Streams are limited to 32 MiB and 200,000 events. A status other than 200 raises `ProviderError` with the first 200 bytes of the answer. The run then ends as a retryable `harness_model_error`; the harness does not retry by itself.

Usage is normalised to four counters: input, output, cache read and cache creation tokens. [Cost](../operations/metrics-and-cost.md) and cache statistics are computed from these.

Gemini attaches a signature to tool calls and, from Gemini 3 on, refuses a call that comes back without it. The transcript therefore stores the signature unchanged next to the call. Gemini's thinking is billed as output and counts towards `max_tokens`, so set a higher `max_tokens` for it than the default of 4096.

When the output limit ends a turn inside a tool call, the incomplete call is dropped and the complete ones are kept. Invalid JSON in a turn that was not cut off is an error.

## Adding a provider

Derive from `StreamingModel`, implement `encode` (system, tools and messages to head and message list) and `send` (stream to `ModelTurn`), and register the kind in `providers/registry.py`. `complete` and `prime` are inherited, so a new provider cannot skip the guard. `encode` has to be deterministic, and may not rewrite older messages.

Tests: `tests/test_prefix.py`, `tests/test_providers.py` and `tests/test_driver.py`. `tests/prefix_cache_server.py` is a small server that caches prefixes like a real provider. `tests/test_live.py` measures the cache-hit ratio against a real one and is opt-in.
