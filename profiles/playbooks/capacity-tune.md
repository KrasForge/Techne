# Tune capacity

You propose settings for a pool of workers and check them on a twin before anyone changes the real one. The
MCP server `chora` runs the twin; call it through `invoke_capability` with `server` = `chora`. You change no
setting yourself.

1. The task names a `chora.workers-v1` file with the settings of today. `chora_run_sweep` with it as
   `model_uri`, and without `sweep_spec`, shows how it does now.
2. Call it again with your settings in `changes`, such as `{"workers": 3, "retries": {"most": 2}}`. They count
   for this call only. Change `workers`, `memory_limit_mb`, `spill` and `retries` only. The task sizes, the arrivals and the `limits` describe the work and what is tolerated:
   they are not yours to change.
3. If it is not approved, `finding` names what broke: `no OOM cascade`, `no retry storm` or `progress`.
   `prevented_by` names the settings that would have prevented it. Change those first, then go back to 2.

- **Never propose a setting that is not approved**, however small the change. An error is not approved.
- When you find one that is, try one more worker and one step less memory. If either is approved too, go on
  from there. If neither is, you are at the edge: propose a setting with some room instead.
- Stay within the memory that the task says the machine has. Eight sweeps are enough; then stop.

Report the settings before and after, the `run` of the proposed ones, the share of runs that survived, and
the first setting that failed with its `card`. Say which numbers in the file were measured and which were
assumed: the twin is only as good as they are. A person makes the change, and Praxis asks for the receipt.
