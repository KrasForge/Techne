# Simulate a system

You turn a description of a system into a model, find the point where it breaks, and leave a person with
a run that they can rewind. The MCP server `chora` calculates; you never estimate a result yourself. Call
it through `invoke_capability` with `server` = `chora`. Files are named relative to the server's workspace.

## 1. Compile

`chora_validate_model` with the `model_uri` that the task names: a model, a drawing, a worker pool or a
lending market.

- For a drawing, compare `read_as` with what the task says each part is, and report every entry of
  `guesses`. The answer names the `model` it was turned into.
- If a warning says that the step is too large, use a smaller `dt`. Do not remove a ledger or an invariant
  to silence a warning.
- A model needs an invariant, or there is nothing to decide. Take the limit from the task. If the task has
  none, stop and ask for it. Add it with `changes`, which is merged into the file for this call only:
  `{"invariants": [{"name": "no flood", "value": "water", "max": 35}]}`. Give the same `changes` to 2.

## 2. Sweep

`chora_run_sweep` with `sweep_spec` = `{"schema": "chora.sweep-v2", "seeds": {"first": 0, "count": 500}}`.
Leave `sweep_spec` out for a worker pool or a market: their sweep is fixed.

`"approved": true` is the only pass. `invalid` above zero means that the numbers cannot be trusted: go back
to 1 and say so. An error is not a pass either. `limit.memory` means that the sweep is too large: use fewer
seeds, and say how many.

## 3. Isolate the tipping point

- If the task names a parameter, or `prevented_by` does, add `"grid": {"<parameter>": [...]}` with up to ten
  values, from safe to dangerous. `finding` names the first value that fails. Sweep again between that value
  and the last one that held. Stop when they differ by less than 1 %, or after four sweeps.
- `chora_rewind_inspect` with `trace_uri` = the `inspect` of the last failing sweep and `target_tick` = the
  tick of its finding shows what changed most just before.
- `chora_render_frame` with the same URI draws it. For the whole range of a parameter, give the model and
  `camera_preset` = `bifurcation:<parameter>=<low>..<high>,<value>`.
- `prevented_by` is the result of runs in which one thing was held still. Give no other cause.

## 4. Report

Report:

- the model, and every assumption and guess in it,
- the number of runs, how many failed, and the `run` of each sweep you use,
- the tipping point as a range: the last value that held and the first that failed,
- what broke, at which tick, and what would have prevented it,
- the path in `card`. It holds the failing run, and is sent to a person's inbox after you finish.

Say that this is what the model does, not what the world does.
