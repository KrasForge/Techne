# praxis-harness

The agent harness for [Praxis](https://github.com/KrasForge/Praxis). It runs model-driven agent processes as Praxis RemoteExecutor workers.

It is a separate repository so that Praxis keeps zero runtime dependencies outside the Python 3.11–3.14 standard library. The parts that need more live here:

- containerization and Bubblewrap confinement profiles;
- MCP stdio/HTTP connection pools;
- streaming model-provider transports.

## Planned scope

- **HARNESS-01:** fenced RemoteExecutor worker daemon with hard cancel and Bubblewrap confinement.
- **HARNESS-02:** prompt-cache-invariant LLM driver loop with frozen prefix assertions.
- **HARNESS-03:** Authority-filtered 9-tool MCP meta-bridge with a workspace spill for large results.
- **HARNESS-04:** disposable subagent delegation through child ProcessSpec submission.
- **HARNESS-05:** checkpointable runs and live mid-flight steering.
- **HARNESS-06:** versioned playbook loader and model-routing telemetry.

The architecture is in the [wiki](docs/quickstart.md); see the [issues](https://github.com/KrasForge/praxis-harness/issues) for scope and acceptance criteria.

## Worker (HARNESS-01)

A worker hosts the `harness` executor behind Praxis's own worker node (`praxis.remote`): durable dispatch, event polling and cancel over `POST /v1/worker`, with the generation fence checked on every call.

- **Registration and lease:** the worker registers with the Praxis `RegistryRPC`. A restart re-registers with `replace_generation`, so Praxis bumps the generation and fences the old incarnation. Heartbeats advertise the executor's `cancel`, `streaming` and `isolation` features. A rejected heartbeat (403/409) or no renewal within `lease_seconds` revokes the local fence.
- **Port of the host:** `registry_url` is the host's `[server]`, or its `[worker_server]` if it has one. The old port then answers 421: the worker does not start, or ends with `worker_api_moved` once its lease is over. `registry_ca_file` and the client certificate must fit that listener. The host still calls the worker, so keep `harness` out of its `leased_executors`.
- **Fence:** once revoked, running attempts are cancelled, no tool call or workspace write proceeds, and new dispatches are refused (`worker_fenced`). The kernel separately refuses any result from a superseded generation.
- **Isolation:** `workspace_exec` runs under Praxis's `LinuxIsolation` (Bubblewrap): empty root, read-only runtime mounts, private `/tmp`, all namespaces unshared, the staging Workspace as the only writable bind.
- **Hard cancel:** `cancel` SIGKILLs every sandbox process group and cancels the run task, which aborts the in-flight model request. Tests assert both happen within 250 ms.

- **Drain:** on SIGTERM the worker advertises no capacity, keeps renewing its lease and stays up until the kernel has fetched every result, for at most `drain_seconds` (default 90). Attempts still running then are paused at their next turn boundary (`harness_paused`, checkpoint stored), with another 15 seconds for that. Give the supervisor a longer stop timeout, for example 120 seconds. A second signal ends the worker at once.
- **Exit code:** 0 after a drain. 1 when the fence is lost, because that generation never comes back: let a supervisor restart the worker, and keep `data_dir`, which holds the generation to replace.
- **Mutual TLS:** `registry_ca_file`, `registry_client_certfile` and `registry_client_keyfile` for the connection to the host, `[server]` `tls_*` for the listener. Renewed certificate files are used without a restart; a changed `tls_client_ca` needs one.
- **Traces:** the worker continues the W3C trace of a dispatch: a server span for it, and a client span for every MCP and model request of the run. MCP servers get the `traceparent` header, model providers do not. Spans are exported to `OTEL_EXPORTER_OTLP_ENDPOINT` (OTLP/HTTP) when it is set. Commands in the sandbox are not traced.
- **Identity:** `worker_id`, or `worker_id_env` to take it from a variable such as a pod's name.

```sh
uv sync
cp examples/worker.toml worker.toml   # edit, then export the two token variables
uv run praxis-harness check --config worker.toml
uv run techne serve --config worker.toml        # or: uv run praxis-harness serve --config worker.toml
```

### Ledger, ceilings and crash resume (TECHNE-208)

- **Ledger:** every model answer, tool start and tool result is appended to `worker.db`, chained by SHA-256. A new Praxis store layout upgrades the file at the first start and leaves the old one next to it as `worker.db.layout<N>-<time>.bak`; an older Techne can only open that copy, so delete it once you need no way back. The table refuses updates and deletes, so `worker.db` grows with every run; start over with a new `data_dir` between workers, not under a running one. `schemas/techne.session-v2.json` describes the document derived from it: turns, cost, phase, artifacts.
- **Resume after a crash:** `metadata.harness.resume = true` continues inside the turn that was cut off. A tool call with a result does not run again. A call that had started without leaving a result is reported to the model as `interrupted`, never repeated. The crashed attempt's own workspace is used when the dispatched one is older.
- **Ceilings:** `[limits]` in the config, a profile's `[limits]` and `metadata.harness.limits` combine to the strictest: `input_tokens`, `output_tokens`, `cost_usd`, `wall_seconds`, `unproductive_turns` (turns in a row whose calls all failed or repeated the last turn). They hold across resumes. A run that reaches one ends as `partial` / `harness_budget_exhausted`, with the ceiling's name in `stderr`. `wall_seconds` also cuts into a running command. `cost_usd` needs a price for the model, else the run is refused (`price_not_configured`).
- **Output limit:** a turn that the model's output limit ends without a tool call is not an answer. The model is told to go on; the second one in a row ends the run as `partial` / `harness_answer_cut_off`.

### Metrics (TECHNE-210)

`GET /metrics` on the worker's listener is Prometheus text: `techne_prompt_cache_hit_ratio`, `techne_spill_bytes_saved_total`, `techne_cost_usd_total`, `techne_verified_commits_total`, `techne_cost_usd_per_verified_commit`, `techne_runs_open`, `techne_draining` and token counters. With `OTEL_EXPORTER_OTLP_ENDPOINT` set they are also pushed to `/v1/metrics` every 30 seconds and once when the worker ends.

Praxis reports whether it approved a result once the run is settled; that feeds the two "verified commit" series. A worker that drains waits for the verdicts still to come, within its `drain_seconds` and at most 60 seconds after the result was fetched. Only a worker that crashes in between misses one; its counters start at zero again, cost included. Prefer OTLP where workers come and go: the last values are pushed when a worker ends, while a scrape can miss them. A Praxis without the worker feature `verdict` sends nothing. Then report it with `{"process_id", "generation", "action": "verdict", "approved": true}` to `/v1/worker/steer`; a process counts once, whoever reports it.

### Runs without a kernel

```sh
uv run techne run "find the failing test" --config worker.toml --workspace ./repo --limit wall_seconds=600
uv run techne resume PROCESS [--message "try the other branch"] [--phase prove]
uv run techne cost
uv run techne replay PROCESS            # the verified ledger; --session for the techne.session-v2 document
uv run techne eval ./repo/.praxis/telemetry                     # JSONL scores; --format krisis for krisis.eval-v1
uv run techne eval ./repo/.praxis/telemetry --format krisis --verdicts verdicts.json
uv run techne check --config worker.toml
uv run techne skeleton src/main.rs      # signatures, with bodies cut out
```

`techne run` uses the same executor and sandbox. `--grant` and `--profile` are the whole authority of the run. State is kept in `~/.local/state/techne` (`--state`), never inside the workspace. The first Ctrl-C pauses at the next turn boundary, the second ends the run at once; both can be resumed. Limits of this mode: a workspace that holds symbolic links is refused, and `[secrets]` and delegation need a worker.

## Model driver (HARNESS-02)

Providers are driven over raw streaming HTTP (httpx + SSE), so cancelling a run closes the connection immediately:

| Kind | Covers | Cache counters read |
| --- | --- | --- |
| `anthropic` | Messages API | `cache_read_input_tokens`, `cache_creation_input_tokens` |
| `openai_chat` | OpenAI, DeepSeek, vLLM, llama.cpp | `prompt_tokens_details.cached_tokens`, DeepSeek `prompt_cache_hit_tokens` |
| `gemini` | `streamGenerateContent` | `cachedContentTokenCount` |

The system constitution and the tool schemas form a frozen head, serialized canonically and hashed as `prefix_sha256` on turn 1. A head whose tools are not in canonical order, or that holds a timestamp close to the present, is refused before turn 1 (TECHNE-201). Before every later request, a `PrefixGuard` checks that the head is byte-identical and that the encoded transcript only grew at the tail. Moving Anthropic cache breakpoints doesn't count as a change. Anything else fails the run closed (`prompt_prefix_mutated`) before the request is sent. Dynamic state goes only into tail messages. Per-turn usage is normalized to `input_tokens` (uncached), `output_tokens`, `cache_read_input_tokens` and `cache_creation_input_tokens`.

A process picks its model with `metadata.harness.model = "<provider>/<model id>"`, falling back to `default_model`; providers are configured under `[providers.<name>]` (see `examples/worker.toml`).

`tests/test_live.py` checks the >85% cached-input ratio over 10+ turns against a real provider and is opt-in: `PRAXIS_HARNESS_LIVE=1 ANTHROPIC_API_KEY=… uv run pytest -m live -s`.

## Meta-bridge (HARNESS-03)

The model always sees the same 9 tools (768 tokens, cl100k): `workspace_exec`, `workspace_fs`, `read_artifact_slice`, `noesis_gateway`, `discover_capabilities`, `invoke_capability`, `attach_evidence`, `stage_effect`, `delegate_subprocess`. Their schemas are part of the frozen prefix, so connecting more servers never changes them.

- **Discovery and invocation:** downstream MCP servers are `[mcp.<name>]` connectors over streamable HTTP or stdio. `discover_capabilities` searches them: a Noesis catalog through `catalog_search` (NOESIS-03), other servers through their own `tools/list`. A server behind a private CA gets `ca_file`, `client_certfile` and `client_keyfile` (mutual TLS). It returns compact rows; with `server` and `tool` it returns one input schema. `invoke_capability` calls a tool by name.
- **Authority:** the kernel's grant view (Praxis `authority_json`) decides. A tool is reachable only through an `executor` grant with action `execute` and scope `mcp:<server>/<tool>`, `mcp:<server>` or `*`, or an `mcp` grant with action `call` and scope `<server>/<tool>`, `<server>/*` or `*`, as the nodes of a version 2 graph have it. Ungranted tools never appear in discovery, and invoking one fails with `capability_not_granted` before any connection opens.
- **Phases (TECHNE-203):** a profile can split its tools into phases. A tool outside the current phase is not discovered, and calling it fails with `capability_not_in_phase`. `metadata.harness.phase` sets the first phase and `{"action": "phase", "phase": "prove"}` on `/v1/worker/steer` moves on at the next turn boundary, as a tail message.
- **Dead servers:** servers are searched in parallel. One that does not answer within 20 seconds is listed under `unavailable` and hides nothing else.
- **Spill (TECHNE-202):** no tool result takes more than 2 KiB of the transcript, whichever tool it comes from. A larger one is written to `.praxis/artifacts/<sha256>.json` or `.txt` in the staging Workspace, and the model gets a `techne.spill-digest-v1` handle: `artifact://<sha256>`, size, a summary (keys, columns, or the lines with errors) and a preview, which for source code is its skeleton. `read_artifact_slice` reads any part of it (`artifact://<sha256>#lines=a..b` or `#bytes=a..b`). Before a workspace goes back to the kernel, the oldest artifacts over 4 MiB in total are dropped, because Praxis refuses bundles over 8 MiB. Commands may print up to 32 MiB.
- **Skeletons:** `workspace_fs` with `op = "skeleton"` returns Python, Rust, C, C++, Java or Solidity source with each function body replaced by its line count.
- **Records the kernel reads after verification:** `stage_effect` writes a `praxis.effect-proposal` v1 document to `.praxis/effects/`, validated with Praxis's own parser (ADR 0001). Praxis refuses it with `contract_required` when the contract of the process decides nothing: give it a required output, a required check or a quorum. `attach_evidence` writes a claim with its citation locators to `.praxis/evidence/`. Praxis keeps everything under `.praxis/` out of canonical publication.
- **Network:** `workspace_exec` gets the whole network only for a `network:connect` grant with scope `*`. For grants that name hosts (`api.example.org`, `*.example.org`) the sandbox keeps its empty network namespace and gets `HTTPS_PROXY`: a proxy in the worker, reached over a UNIX socket, that opens `CONNECT` tunnels to port 443 of exactly those hosts (`SSL_CERT_FILE` points at the public CAs) and answers `403 EgressForbidden` (`egress_not_granted`) for everything else. With `network = "public"` in the configuration, scope `*` means the public internet through that proxy, never the network of the worker's machine: a name must resolve to public addresses only, and none of them may belong to this machine (`address_not_public`). Clones and downloads belong in `repo/`, which does not go back to the kernel.
- **GitHub:** with `[github]` (`secret`, `owners`, optional `prefix` and `author`) a run that is granted this secret may write to public repositories of these owners, and the proxy checks each request that carries the token. git pushes only to `agent/...` branches. The REST API may be read, may open and change pull requests from these branches, comment, and run CI again. It may merge such a pull request into the default branch only when every workflow run and check of its commit has succeeded, which the proxy asks GitHub itself. Everything else is refused, GraphQL included. A secret in `secrets.optional` may be unset: runs then go without it.
- **Isolated tools:** a run gets the tools of a server in `isolated_tools` only if it has no network, no secret and no tool of another server. Otherwise it is refused before its first turn. What such a tool reads can then leave only through the model and the answer.
- **Length of a run:** at most `max_turns` model turns (32 unless the configuration says otherwise). In the last tenth of them, or when 85% of the tokens, cost or time of its limits is gone, the run is told once to finish and to say what is done and what is open. When a long run moves to another program, its record leaves out the oldest results beyond 400,000 characters.
- **Usage:** each turn reports `tokens`, `tool_calls`, `cache_read_input_tokens` and `cache_creation_input_tokens` to the kernel as `worker.usage` events, so they land in `ProcessResult.usage` and count against budgets. The executor advertises `resource_reporting`.

## Delegation (HARNESS-04)

`delegate_subprocess` asks the kernel for a child process, using Praxis worker requests and `ChildDelegation`. It never starts one locally. Capabilities are written as `<resource>:<action[,action]>:<scope>`, for example `network:connect:api.openalex.org`.

- **Authority:** the kernel grants a capability only if it fits inside one of the parent's valid grants. Otherwise the call fails closed (`delegation_widens_authority`) and no child is created. A child gets tools in the form its parent has them: `executor:execute:mcp:<server>` or `mcp:call:<server>/*`.
- **Budget:** the child gets `budget_fraction` (at most 0.5, default 0.25) of the parent's remaining budget per limited resource.
- **What comes back:** the parent's transcript receives only the verified result (`child_id`, `state`, `approved`, a summary of at most 400 words, artifact references). For an unverified child it gets only the state and reason.
- **Lifetime:** if the parent's attempt ends first, the kernel cancels the child.
- **Fan-out (TECHNE-204):** `lanes` runs up to 10 children in parallel, sharing `budget_fraction`. Every lane needs an `output_schema` (JSON Schema 2020-12, no external `$ref`), its own or one for all. An answer that is not JSON of that schema is rejected with a reason; its text never reaches the lead. All lanes together add at most 8 KiB, and larger outputs become artifacts. Praxis passes on the first 400 words of an answer, so ask for compact output.
- **Capacity:** the child is placed like any process, so give the worker a capacity of at least 2 for runs that delegate.

## Secrets (PRAXIS-04)

A process names secrets only by identifier; values stay on the worker. Configure `[secrets.bindings]` (the variable sandboxed commands see, mapped to a secret name), `[secrets.sources]` (the secret name, mapped to the worker environment variable that holds the value) and `[secrets.hosts]` (the secret name, mapped to the hosts it is for).

- **Granted only:** Praxis `WorkerSecrets` resolves a binding only when the kernel's grant view gives the process `secret:read` for that name. Ungranted bindings are never resolved.
- **Never in the sandbox (TECHNE-205):** a command gets a handle (`phantom_<hex>`) in the variable. The egress proxy ends TLS for the secret's hosts, with a certificate authority made for this attempt, and puts the value into `Authorization` (also Basic) or `x-api-key`. A handle in another header, for another host or behind a different `Host` gets `403 EgressForbidden`. The process also needs the `network:connect` grant for the host. All other hosts stay blind tunnels.
- **What this rules out:** secrets for anything but HTTPS on port 443 (SSH keys, database passwords, request signing), and clients that pin certificates or ignore `SSL_CERT_FILE`, `REQUESTS_CA_BUNDLE`, `CURL_CA_BUNDLE`, `GIT_SSL_CAINFO` and `NODE_EXTRA_CA_CERTS`. A binding without hosts is refused at startup.
- **Scrubbed everywhere (TECHNE-206):** answers from those hosts, every tool result, the model's own text, steering, the ledger and the final output. A finding becomes `[REDACTED:<kind>:<sha8>]`. Besides the values this worker holds, it finds common key formats, bearer tokens, private keys, RPC URLs with a key, BIP-39 mnemonics, and random values assigned to names such as `api_key`.

## Checkpoints and steering (HARNESS-05)

Every turn boundary (the point where each tool call of the last turn has its result) is checkpointed to the worker's Praxis store (`worker.db`). A checkpoint holds the frozen head digest, the provider-neutral transcript and its digest, the workspace tree digest and the steering cursor. The executor advertises `checkpoint` and `restore`.

- **Pause:** `POST /v1/worker/steer` with `{"process_id", "generation", "action": "pause"}`, or Praxis `checkpoint`, ends the attempt at the next boundary with `partial` / `harness_paused`. The workspace bundle goes back to the kernel as usual.
- **Resume:** dispatch the process again with `metadata.harness.resume = true` (or call Praxis `restore`). This works on a restarted worker that re-registered with `replace_generation`. The new model's `PrefixGuard` is primed with the restored transcript, so the next request extends exactly the bytes the provider already cached.
- **Fail closed:** if the reconstructed head or the workspace digest differs from the checkpoint, or the payload is not the canonical closed `techne.checkpoint` v1 document, the resume fails with `checkpoint_integrity_failed` before any model request.
- **Steering:** `{"process_id", "generation", "message"}` is journaled and joins the transcript as a tail `user` message at the next boundary, including on the attempt that resumes a paused process. Earlier transcript bytes never change. A wrong credential returns 403 and a superseded generation or revoked fence returns 409, both `worker_fenced`.

`tests/test_checkpoint.py` pauses a run in a child process, SIGKILLs it, restarts the worker with `replace_generation` and resumes from the exact turn N. It checks a cached-input ratio of at least 85% against a prefix-caching OpenAI-compatible server.

## Playbooks and routing (HARNESS-06)

- **Playbooks:** `[playbooks.<name>]` pins a file by SHA-256. The worker verifies each one at startup, and `check` reports a mismatch. A process asks for playbooks by hash with `metadata.harness.playbooks = ["sha256:<hex>"]`. They join the frozen system constitution on turn 1 in request order, so `prefix_sha256` is identical on every turn. `POST /v1/worker/steer` with `{"action": "playbook", "sha256": "sha256:<hex>"}` attaches one mid-run as an immutable tail message instead. An unknown or unpinned hash fails closed with `playbook_not_verified` before turn 1.
- **Routing:** with `metadata.harness.task_class` and no explicit `metadata.harness.model`, `[routing.<task_class>]` picks the first of `models` whose provider is configured and granted to the process, through an `executor` grant with action `execute` and scope `provider:<name>` or `*`. A delegated child process (one with a parent) uses `subagent_models`, so a subagent can step down to a cheaper model. Its budget is still the fraction of the parent's remaining budget that the kernel gives it. With no granted route, the run fails with `provider_not_granted`. It never falls back.
- **Subscription pools:** with a `[quota]` section, a run whose `metadata.harness.task_class` has a waterfall in the policy file is served by Claude Code, Antigravity or a local model, whichever has quota left. The last 20% of each window stay for the operator. A turn that meets a limit is repeated on the next pool, with the transcript. With no pool left, the run ends with `quota_parked` and its checkpoint, and Praxis starts it again after the reset. `metadata.harness.pool` asks for one pool. Grants for `provider:<pool>` narrow the pools.
  - **Custody:** `metadata.harness.enclave` names the enclave. Only `internal_eng` may use a cloud pool. All other work, and work with a restricted `custody_class`, gets the local model or `CUSTODY_EGRESS_DENIED`, before any program starts.
  - **Isolation:** the programs run without a network. A proxy lets each one reach only the hosts of its vendor. They get an environment of their own, so no API key of the worker reaches them, and a turn that would be billed on top of a subscription stops the program.
- **Profiles (TECHNE-209):** `profiles_dir` holds `<name>.toml` files: a pinned playbook, the exact MCP tools, phases and limits. `metadata.harness.profile` picks one. It narrows the kernel's grant and adds nothing to it. Shipped in [profiles/](profiles): `epistemic-researcher` (Noesis, Metron; read-only), `root-cause-debugger` (Laplace, Logos), `native-bug-fixer` (Laplace), `hardware-engineer` (Morphe, Chora), `security-auditor` (audit-core, Logos), and the simulation missions `sim-system` (Chora 2), `stress-test` (Logos, Chora 2), `capacity-tune` (Chora 2) and `co-design` (Morphe, Chora 2). A worker needs only the servers its runs use. `hardware-engineer` and `spatial-engineer` use Chora 1, the layout checker; `tests/test_sim_system.py` has an opt-in run against Chora 2; the example below covers Morphe only.
- **Playbook files (`playbook_api = "v1"`):** a profile can also declare its `inputs`, a `result` schema, a `critic`, `depths`, a `command` and the fixed `tools` it may use. [techne.playbook-v1.json](schemas/techne.playbook-v1.json) is the shape. `uv run techne playbook lint profiles [--json]` also checks digests, phases and defaults, with a stable code per problem; it needs no worker, server or model key. Profiles without `playbook_api` work as before.
- **Missions:** `metadata.harness.depth` = `recon`, `deep` or `campaign` runs a playbook as a mission. A missing or unknown input or an unknown depth is refused before the first model call (`missing_input`, `invalid_input`, `unknown_input`, `unknown_depth`). The limits of the depth hold for the mission with all its child processes: a child's share counts as spent when it starts. A run that reaches one ends with `harness_budget_exhausted` and the name of the limit, `subagents` included. If the contract of the process requires `result.json`, the harness writes the accepted result there, and `{"answer": ...}` for a run without a playbook. A playbook without depths, such as `note-summary`, is always a mission; one with depths runs as a plain profile when no depth is given.
- **Critic:** a child process with its own playbook and tools gets the request, the result and the records of `attach_evidence`, and nothing else. A result that breaks the schema or is rejected goes back to the author twice; then the run fails with `harness_result_rejected`. Without a verdict it ends with `harness_result_unreviewed`. Neither is a success. `techne run` has no kernel to start a critic, so it prints such a result as unreviewed and exits with 4.
- **Catalogue:** `GET /v1/playbooks` on the worker, or `techne playbook list profiles`, gives name, version, digest, inputs, depths, needed capabilities and what to `submit` to Praxis. The kernel's token opens it, and so does the one in `catalogue_token_env`, which opens nothing else. From a worker, each entry also has `missing`, the tool servers that it needs and this worker lacks, and `repositories`, what it may ask for as code.
- **Repositories:** `metadata.harness.repository = {"name": "Owner/project", "ref": "main"}` puts one commit of a public repository into `repo/` before the first turn. `[repositories]` with `allow = ["Owner/*"]` turns it on. The worker fetches it without a credential, because the sandbox has no network, and nothing is pushed: the result is a patch. The code never travels to the kernel (a workspace may hold 8 MB there). A paused run finds it again on the same worker, for up to 14 days. Restricted enclaves are refused with `repository_not_allowed`, and a fetch that fails ends the run with `harness_repository_unavailable`.
- **Versions:** a run records the digest of its playbook file and resumes only with that version. `metadata.harness.profile_sha256` asks for one from the start. Before you install a newer file, rename the old one to `<name>@<version>.toml`.
- **Commands:** `/research` (`epistemic-researcher`), `/implement` (`implementer`; the code must be in the workspace, or be named as a repository), `/audit` (`security-auditor`), `/autopsy` (`root-cause-debugger`), `/co-design` (`hardware-engineer`).
- **Native bugs (HARNESS-05):** the `native-bug-fixer` profile with the `laplace` connector in `examples/worker.toml` records a program in [Laplace](https://github.com/KrasForge/Laplace), runs it backward to the write that broke it, and repairs the source. The argument `{workspace}` of a stdio connector is the directory of the run, so the server sees only what the agent built. Give the contract a `laplace-replay` check (Praxis `docs/host.md`): the kernel then builds the repair itself and tries it under several thread schedules before publishing it. `LAPLACE_DIR=… uv run pytest -m laplace` runs the whole loop.
- **Hardware engineer:** `examples/playbooks/hardware-engineer.md` with the `morphe` connector in `examples/worker.toml` is the same setup without `profiles_dir`: it resolves collisions between enclosure and board by changing parameters in turns of build, check and render. `tests/test_hardware_engineer.py` has an opt-in run with a real model and a running `morphe-mcp`.
- **Spatial engineer:** `examples/playbooks/spatial-engineer.md` with the `chora` connector is the profile for building layouts: it moves obstacles until the clearance and evacuation checks pass. `tests/test_spatial_engineer.py` has an opt-in run with a real model and a running `chora serve`.
- **Telemetry:** each turn is a `worker.usage` event. Its values carry the budgeted `tokens`, `tool_calls` and `cost_microusd` (from `[prices."<provider/model>"]`, in USD per million tokens) plus the cache counters. Its `usage_id` carries `turn-<n>;task=<class>;model=<provider/model>;cache=<permille>`. The full record, including playbook hashes and the final turn's outputs, is appended to `.praxis/telemetry/<attempt>.jsonl`.
- **Offline replay & Krisis eval harness (TECHNE-210 / M4):** `praxis_harness.telemetry.replay` ranks models, or model+playbook pairs (`--by pair`), from logged records with no API calls. Approval comes from the kernel's verification (`--verdicts`) when known, else from a Praxis `Contract`'s required outputs (`--contract`). Ranking is by approval rate, then mean cost, then cache-hit ratio. `evaluation()` turns the ranking into a Praxis `Evaluation` for `evaluators/` (`techne eval --format praxis`), and `krisis_evaluation()` emits the closed, deterministic `krisis.eval-v1` envelope ([schemas/krisis.eval-v1.json](schemas/krisis.eval-v1.json), `techne eval --format krisis [--cache-target 0.85] [--out report.json]`) containing per-candidate `cost_usd_per_verified_commit`, prompt-cache target checks (`cache_target_met`), aggregate ROI summary, and the embedded Praxis evaluation fields.

## State of a working copy

`techne worktree` reports the state of a git working copy for parked work, and later what is different. It only reads.

```toml
[repositories]            # nothing else can be asked about
modulo = "/home/me/modulo"
```

- **Park:** `uv run techne worktree park modulo --config worktrees.toml --next "pytest -q" > parked.json` records the branch, the commit, and path, mode and SHA-256 of every file that differs from the commit, untracked files and symbolic links included, ignored files not. `changes_sha256` covers them all and is the same on every machine with the same changes.
- **Compare:** `uv run techne worktree compare parked.json --config worktrees.toml` names every difference and exits with 1 if there is one. If the commit is another one, it also names the files that the commits between changed.
- The record holds digests, paths and the text of `--next`, which is never run. File contents stay on the machine. The digest of a short secret can be guessed, so keep files with secrets ignored.
- Changes that git was told to overlook (`assume-unchanged`, `skip-worktree`, `core.fileMode = false`) count as well.
- **Serve:** `uv run techne worktree serve --config worktrees.toml --bearer-env TECHNE_WORKTREE_TOKEN` offers both as the MCP tools `park_state` and `compare_state` on `127.0.0.1:8730/mcp`. Another address needs mutual TLS: `--host`, `--certfile`, `--keyfile` and `--client-ca`.

## Techne package layout & planes

The `techne` package exposes both the v2.0 harness subsystem namespace (`techne.prefix_guard`, `techne.mcp_router`, `techne.skeleton`, `techne.spill`, `techne.egress_proxy`, `techne.subagents`, `techne.worker`, re-exporting from `praxis_harness`) and the four workbench planes around the worker (`techne.weights`, `techne.capture`, `techne.compose`, `techne.sim`). Each follows the HARNESS conventions: closed versioned contracts, fail-closed error codes and content addressing. The unified CLI is `uv run techne <command>` (including `techne serve` for the Praxis worker) and `uv run techne <plane> <command>`.

### Local weights (MODEL-01)

- **`model-manifest.v1`** (TOML or JSON, closed; see `examples/models/`): every weight file pinned by SHA-256 and byte size, plus tokenizer version, quantization spec and default context, KV-cache and slot settings. A URL, an absolute path or an escaping path is refused (`model_unavailable` / `invalid_model_manifest`). Nothing is downloaded at runtime.
- **`techne model check --registry DIR`** streams every weight through SHA-256 and exits 1 with the expected and actual digest of each mismatching file (`weight_hash_mismatch`), or `model_unavailable` for a missing file.
- **`techne model serve --registry DIR --model ID`** verifies the weights and serves an OpenAI-compatible `/v1/chat/completions` over SSE that Techne drives as an `openai_chat` provider (`base_url = "http://127.0.0.1:8000/v1"`). Each request holds one of `defaults.slots` decoding slots. A client disconnect, such as a Techne hard cancel, cancels generation and frees the slot at once. `GET /v1/slots` shows occupancy.
- **Backends:** `reference` is deterministic and dependency-free: its pinned weight file is a JSONL response script, and the server keeps a segment-level prefix KV cache that reports `cached_tokens`. Use it for fixtures and dry runs. `llama_cpp` and `vllm` proxy a loopback upstream that was started on the verified file, and closing the stream aborts the upstream slot. `onnx` needs `onnxruntime`, else `model_unavailable`.

### Embedding and classifier daemon (MODEL-02)

- **Heads:** a `model-manifest.v1` with `task = "embedding"` or `"classifier"` and a closed `[head]` table (`featurizer = "hashed-ngram-v1"`, `features`, then `dimensions`, or `labels`, `confidence_floor` and `temperature`). The weight file is a pinned little-endian float32 matrix. Inference is pure Python and bit-for-bit deterministic.
- **`techne model daemon --registry DIR --uds PATH`** serves `POST /v1/embed` and `POST /v1/classify` in batches, plus `GET /v1/models`. A TCP listener needs `--bearer-env` and stays on loopback. Every result carries `model_id`, `weight_sha256`, `prediction_mode`, `calibrated_confidence` and `abstained`. Heads are pooled by weight digest, so Modulo and Noesis on the same weights share one resident matrix.
- **Fail closed:** below `confidence_floor` a classifier returns `abstained: true` and no label. A model whose weights are missing or don't verify reports `status: "degraded"`, `reason: "classifier_unavailable"` (or `embedder_unavailable`) with abstained items. It never guesses.
- **Consumers** (`techne.weights.clients`): `ModuloSemanticSearch` stamps each vector with its weights and lists stale entries after an upgrade. `NoesisIngest` runs claim, stance and frame extraction with full extractor metadata. `extractor_diff` gives the deterministic per-record changes and rebuild set after a classifier upgrade.

### Reproducible fine-tuning (MODEL-03)

- **`goldset.v1`:** a directory with `goldset.json` and JSONL splits, exported from Modulo's Reviewer Inbox or Noesis's claim ledger. It pins each split by SHA-256 and row count and declares labels, the annotator pool (at least 2 per item), the agreement metric and value (`percent_agreement` or `fleiss_kappa`, recomputed and checked), and per-export provenance. It is signed with HMAC-SHA256 under a named key (`TECHNE_GOLDSET_KEYS`). Each row's label must be its annotators' majority.
- **Fail closed:** a synthetic-only set, or one without both `train` and `test` splits or whose splits share items or texts, is `invalid_goldset_provenance` unless it is flagged `experimental: true`. Experimental adapters carry the flag, and `check_promotable` refuses them a production alias (`experimental_not_promotable`). A bad signature is `goldset_signature_invalid` and an edited split is `goldset_hash_mismatch`.
- **`techne model train`** fits a classifier head (softmax regression with seeded SGD over `hashed-ngram-v1`, optionally warm-started from a base head). It writes a MODEL-02 `model-manifest.v1` that the daemon serves directly, plus a `training-receipt.v1` with the gold-set and split digests, training code digest, base weight digest, hyperparameters, seed, metrics and adapter digest.
- **`techne model reproduce`** retrains from a receipt. It reports `dataset_drift`, `code_drift` or `base_drift` and the metric deltas against the documented tolerance (`1e-9`). Pure-Python training is bit-for-bit reproducible on any conforming CPython.

### Promotion gate (MODEL-04)

- **`techne model gate`** runs a candidate and the alias's current target against a frozen `eval-suite.v1`. The suite is pinned by SHA-256 in a `promotion-gate.v1` config. The gate measures macro-F1, per-slice recall (`label:<name>` plus item tags), ECE, refusal precision, p95 latency and resident memory, and writes an HMAC-signed `promotion-verdict.v1`.
- **Fail closed:** a regression in macro-F1, any slice's recall or refusal precision beyond its tolerance, or ECE, latency or memory over its ceiling blocks promotion with `promotion_gate_failed`. The verdict lists each failing slice and metric with candidate, incumbent and limit. Experimental adapters are always rejected.
- **`techne model promote`** moves a named alias only with an approved, correctly signed verdict for that exact manifest and alias, gated against the alias's *current* target (a stale verdict is refused). `aliases.json` is replaced atomically, and every move is appended to `aliases.log` with its rollback target. `techne model rollback` restores it.

### Capture archive (CAPTURE-01)

- **Write-once blobs:** content-addressed at `blobs/<aa>/<sha256>`. Each is written to `blobs/tmp/`, fsynced, then hard-linked into place, which never replaces a file. An existing blob is re-verified, never rewritten.
- **Append-only journal** (SQLite, WAL, `synchronous=FULL`): triggers abort every `UPDATE` and `DELETE`. Each capture records `{capture_id, sha256, mime_type, bytes, captured_at_utc, source_uri_or_device, redaction_policy_version}`, and a capture is journaled only after its blob is durable.
- **`locator.v1`** (closed): `bytes` `{start, end}`, `pdf_bbox` `{page, bbox}` in PDF user units, or `media_span` `{start_ms, end_ms}`, always with the parent's `capture_id` and `capture_sha256`. A derived artifact without a locator into its parent is rejected with `missing_source_locator`. Impossible coordinates are rejected with `invalid_locator` at write time.
- **Recovery and verification:** `techne capture verify --archive DIR [--recover]` first removes crash leftovers (temporary files, blobs no capture references). Then it checks every blob digest and that every stored locator resolves to exact bytes, PCM frames (WAV) or a page box inside its parent.

### Collectors and privacy boundary (CAPTURE-02)

- **Collectors** (`techne.capture.collectors`): microphone and meeting audio (`AudioSegmenter` turns PCM chunks into fixed-length WAV segments), browser pages and highlights, watched PDF and paper directories (`DirectoryWatcher`, polling), clipboard text and screenshots. All of them go through one `Collector`: filter, then scrub, then stage, then commit to the CAPTURE-01 archive.
- **Privacy filter** (see `examples/privacy.toml`): pause toggle, app, domain and window-title denylists, and a PII and secret scrubber on text payloads. A dropped event never touches staging or the archive. Only a redacted counter (`dropped:<reason>:<channel>`) is kept.
- **Ring buffer:** hard RAM and disk caps, with producer working buffers reserved against the RAM cap. While the archive is unavailable, the oldest staged items are evicted and counted (`evicted:ring_buffer_full:<channel>`).
- **Fail closed:** a missing or malformed policy (unknown key, wrong type, invalid regex, `egress = true`) makes every commit fail with `privacy_policy_unavailable`. Collectors have no network code.

### Extraction (CAPTURE-03)

Every extracted item is a derived artifact in the archive with its `locator.v1`, its `extractor_version` and, when a stage couldn't do its job, an explicit `degraded_extraction` reason.

- **PDF** (`pdf-layout-v2`): pypdf text positions are grouped into chunks, columns (from the left edges of body-width lines) and blocks. Each block is a heading, paragraph, equation or table (cell by cell), with page and bbox locators, in reading order. A page without a text layer is still emitted, flagged `no_text_layer`, or `ocr_low_confidence` when a pluggable OCR backend is unsure. An optional `annotate` hook stores MODEL-02 daemon results, such as claim detection, on each paragraph.
- **Audio** (`audio-v1`): an energy VAD (5 ms frames) gives millisecond `media_span` locators. The diarizer and transcriber are pluggable. `SpectralDiarizer` is a reference clustering for fixtures, and `WhisperCppTranscriber` wraps a local `whisper.cpp` CLI on a pinned model file. A missing stage flags every segment (`diarization_model_missing`, `asr_unavailable`, `asr_low_confidence`), and no segment is dropped.
- **Video:** without a local `ffmpeg`, the capture is flagged `keyframe_extractor_unavailable`.

### Feed and MCP surface (CAPTURE-04)

- **Feed** (`techne.capture.feed`): `capture_poll(cursor, limit)` pages the journal in commit order with an opaque, HMAC-tagged cursor (forged or edited: `invalid_cursor`). Each item carries its route and its raw-snapshot lineage `{capture_id, sha256}`. Documents, papers and web captures route to Noesis ingest. Voice notes, meetings, highlights, clipboard text and screenshots route to Modulo's inbox.
- **Delivery:** `FeedConsumer` upserts by `capture_id` and persists the next cursor only after the batch is durable. That is at least once, and a killed consumer resumes with no gap and no duplicate. `FeedApplication` serves `GET /v1/captures/poll` and refuses to start without a bearer token. Requests without the token get 401.
- **MCP:** `python -m techne.capture.mcp --archive DIR` is read-only. `search_captures` finds spans. `get_span` returns bounded text with its `locator.v1`, re-verified against the raw blob on each call. `extract_clip` returns the exact WAV or byte clip, which Techne's meta-bridge spills to a workspace file. Grant it as `mcp:techne-capture/<tool>`.

### Composition graph (COMPOSE-01)

- **`composition.v1`** (`techne.compose.schema`): JSON in one canonical layout, with fixed key order, two-space indent and a trailing newline, so `serialize(parse(src)) == src` for every canonical file. `techne compose fmt [--check]` produces that form. Blocks are `section`, `paragraph`, `callout`, `quote`, `list` and `figure`. Each has a stable `id` and an explicit epistemic `role` (`cited_fact`, `derived_figure`, `author_thesis`, `open_question`, `quote`, `structural`) that must fit the block type. Citations are keyed to Noesis claim ids, and figure assets are pinned by SHA-256.
- **Fail closed:** an unknown or missing field, a wrong type, a role/type mismatch, a duplicate block id, or a dangling `refs` id, `cites` key or figure `asset` is `composition_schema_error`, with a JSON path.
- **`techne compose diff A B`:** a semantic diff by block id, covering added, removed, moved (parent or sibling order), modified fields, role changes, and citations added and removed, both per block and document-wide.

### Citation binding (COMPOSE-02)

- **`techne compose lock PROJECT --noesis DIR`** pins every citation to its Noesis evidence bundle (`noesis-evidence.v1`). The bundle is stored content-addressed under `.compose/bundles/`. `citations.lock.json` records the claim id, bundle SHA-256, source revision, claim status, as-of time, watermark and locator.
- **`techne compose audit`** re-resolves each citation against Noesis's current state and flags contradicted claims, retracted sources, silent edits (a new revision) and claims Noesis no longer has.
- **`techne compose build --release`** refuses to emit anything (`uncited_factual_block`, `contradicted_claim_unresolved`, `retracted_source`, `stale_source_revision`, `unverifiable_citation`) unless every finding is waived by an HMAC-signed override receipt (`citations.overrides.json`). The error names each block id and locator.
- **`techne compose verify-export`** checks a release export offline. Every proof must match its digest and lock entry, and every factual block must be supported or validly waived. It needs no network, Noesis or DuckDB.

### Multi-target build (COMPOSE-03)

- **`techne compose build PROJECT --out DIR [--targets pdf,html,deck,av] [--release --noesis DIR]`** builds four targets:
  - `pdf`: typeset with the deterministic writer in core fonts, not embedded;
  - `html`: inline figures plus a citation inspector (`citations.json` and script-free `<details>` panels);
  - `deck`: HTML slides, one per top-level section;
  - `av`: a narration script plus a timeline manifest with millisecond cues.

  `--release` runs the COMPOSE-02 gate first and writes the self-verifying export to `DIR/release`.
- **Deterministic:** every build is network-off and reads no clock, and every asset is checked against its pinned digest. Each target is built twice in separate staging directories, and the tree digests must match. The output is content-cached under `.compose/cache`, and `build-manifest.json` records every tree and file digest.
- **Fail closed:** a missing or edited asset is `missing_asset_digest`, a figure with external references or script is `unverified_figure`, and a target whose two builds differ is `non_reproducible_artifact`. Nothing reaches the canonical build directory until every target verifies. Targets are then moved in by atomic rename.

### Authoring bridge (COMPOSE-04)

`python -m techne.compose.mcp --project DIR --workspace DIR --noesis DIR` serves five tools to Techne over stdio. Grant them as `mcp:techne-compose/<tool>`.

- **`inspect_outline`** lists blocks with depth, role, citations and a preview.
- **`patch_block`** edits a block, optionally adding citation keys for claims pulled from Noesis. Removing a citation, or moving a `cited_fact`/`quote` to another role, needs an `audit_reason`. The change is then recorded as an audit delta in `.compose/audit-deltas.jsonl`. Without a reason it is refused (`audit_delta_required`).
- **`audit_citations`** locks newly cited claims, runs the COMPOSE-02 audit plus a layout check (`layout_overflow`), and records the result against the draft's exact bytes.
- **`render_preview`** typesets a page to an SVG under `.praxis/previews/`, outlining overflowing lines in red, for multimodal inspection.
- **`stage_publication`** refuses an un-audited or since-edited draft (`unaudited_draft`). Otherwise it builds the gated release (COMPOSE-02 export plus the PDF and HTML targets) under `publication/` and writes a `praxis.effect-proposal` v1 (`artifact_publish`), validated with Praxis's parser, for Reviewer Inbox approval.

### Experiment kernel (SIM-01)

- **`experiment.v1`** (closed): model code (path, entrypoint, optional aggregate, SHA-256), parameter grid plus fixed parameters, PRNG (`mt19937`) and root seed, dependency lockfile digest, and inputs by digest. `run_id` derives from all of it.
- **`techne sim run MANIFEST --store DIR`** re-checks every pin, then runs the model in a fresh `python -I` child. Every grid point is a DAG node with a seed derived from the root seed and its parameters. The run writes one immutable `run-bundle.v1` (parameters, seeds, outputs, per-node and summary checksums) to `runs/<run_id>/`, write-once: a rerun must reproduce it byte for byte. `process_graph` gives the same nodes as Praxis `LocalProcessExecutor` argv.
- **Fail closed:** in the child, an audit hook allows only the declared inputs and the read-only runtime. Clocks, module-global `random`, `os.urandom`, `uuid`, writes, sockets and subprocesses all raise. Any undeclared randomness, wall-clock read or unpinned or drifted file aborts with `nondeterministic_experiment_input`, and no bundle is written.

### Vintages, units and uncertainty (SIM-02)

- **Vintages** (`techne.sim.series`): a series is fetched by `(series_id, as_of)`, meaning the release current on that date, and frozen into a content-addressed `noesis-series.v1` snapshot that `experiment.v1` pins as an input. Re-running pinned to an earlier `as_of` reproduces identical inputs, and the same `run_id`, after Noesis ingests a revision. Inputs mixing `as_of` dates, or a vintage revised in place, fail with `vintage_drift_detected`.
- **Units:** each currency is its own dimension, `percent` and `ratio` are distinct, and SI units compose. Adding mismatched units is `unit_mismatch`. That applies at runtime and, through declared derivations in `build_inputs`, before any run.
- **Uncertainty:** values are `Uncertain(estimate, ci_low, ci_high, n, method, unit)`. Sums combine half-widths in quadrature and products combine relative half-widths. `float()` on an uncertain value, or an observation without bounds, is `uncertainty_dropped`.

### Interventions and sweeps (SIM-03)

- **`sweep.v1`:** a pinned model `simulate(params, do, rng)`, parameter distributions, a Latin-hypercube or Monte Carlo sampler, named interventions (`do(var = value)` or `do(var = policy:<name>)`), outcomes, a root seed, a budget (`max_samples`, `chunk_size`, `max_workers`, `max_memory_mb`, `chunk_timeout_s`) and a convergence rule.
- **`techne sim sweep SPEC --store DIR`** runs chunks in guarded child interpreters, with bounded parallelism and memory caps, and persists each chunk write-once. Every sample runs the baseline and each intervention with common random numbers. Convergence is checked at chunk boundaries, so stopping is deterministic and reruns are byte-identical. The result is a `run-bundle.v1` of kind `sweep`, with delta distributions (mean, CI of the mean, 5/50/95% quantiles) and first-order sensitivity rankings. `process_specs` emits the chunks as Praxis nodes with wall-clock budgets.
- **Fail closed:** a sweep that exhausts its budget first, or one finalized from the chunks of a killed run (`--finalize`), is `partial_convergence`, and `require_converged` refuses it for any release.

### Figure bundles and the workbench (SIM-04)

- **`figure-bundle.v1`** (`techne.sim.figures`) sits next to its SVG as `<figure>.svg.bundle.json`. It holds the data rows (each naming the exact run-bundle path of its value), a Vega-Lite spec, the declared pixel scales, the SVG digest, the embedded `sweep.v1` spec, the run id and summary checksum, the root seed, and the pinned Noesis input snapshots with their vintages and digests. The SVG is deterministic, and every mark carries `data-row`.
- **`trace_figure`** works offline. It reads each mark's pixels back through the scales and matches them to its data row, then to the value in the run bundle. It re-verifies the bundle's checksums and convergence, and ends at the seed and the Noesis vintage. Any break is `unverified_derived_figure`.
- **COMPOSE integration:** the COMPOSE-02 release gate and `verify-export` refuse any `derived_figure` that doesn't trace to a verified, converged run bundle. The release export carries each figure, its bundle and its run bundle.
- **`forecast-bundle.v1`** holds a target, horizon, quantiles, a resolution date, and proper scores (pinball, quantile CRPS, 90% coverage) computed once the outcome resolves.
- **MCP:** `python -m techne.sim.mcp --workspace DIR --noesis-series DIR` serves `define_experiment` (inputs snapshotted by vintage), `run_sweep`, `compare_interventions` and `export_figure`. The last renders the bundle into a COMPOSE project and embeds it as a `derived_figure` block.

## Related repositories

- [Praxis](https://github.com/KrasForge/Praxis): process kernel, authority, verification and host.
- [Noesis](https://github.com/KrasForge/Noesis): knowledge engine and MCP capability plane.
- [Modulo](https://github.com/KrasForge/Modulo): workspace app and Reviewer Inbox.
- [Laplace](https://github.com/KrasForge/Laplace): time-travel debugger with an MCP interface.
