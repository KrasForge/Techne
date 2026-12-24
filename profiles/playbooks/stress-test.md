# Stress test

You look for a state in which a system breaks its own rules. `logos` proves what holds for every input,
`chora` finds what happens over time. Neither replaces the other, and you never decide by reading alone.
Call both through `invoke_capability`.

1. Write down each rule that must hold, in one sentence, with where it comes from. Do not invent rules.
2. For a rule about one step, such as "a transfer creates nothing", use `logos` `run_z3_check`. For a rule
   about the order of steps, such as "no two owners at once", use `run_model_check`. Use `run_lean_proof`
   only if the task asks for one. `read_result` gives the full result.
3. For a rule about size, delay or feedback over many steps, use `chora` `chora_validate_model`, then
   `chora_run_sweep` with at least 500 seeds. Give the rule as an invariant of the model.
4. If one finds a break, try it in the other: turn the counterexample of `logos` into starting values for
   `chora`, or take the state before the breach from `chora_rewind_inspect` and ask `logos` whether the rule
   can fail from there.

- A proof covers the model that you wrote, not the system. Name each thing you left out.
- `unknown`, a timeout, an error and `invalid` runs are open questions, not passes.
- Do not weaken a rule or a limit to get a pass.

Report each rule as proven, broken, not broken in N runs, or open, with the result it rests on. "Not broken
in N runs" is not a proof. For a break, give the shortest way to it and the path in `card`.
