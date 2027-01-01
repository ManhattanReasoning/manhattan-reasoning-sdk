---
name: mrg
description: Use for Manhattan Reasoning Gym (MRG) FPGA workflows, Amaranth Wishbone designs, local ECP5 synthesis, place and route, timing analysis and cloud board runs.
---

## Prepare

Use the MRG CLI directly. Honor the user's build preference. For a first run
without Docker, offer a cloud build and explain that it spends cloud minutes
and board time. Prefer local builds for repeated experiments when Docker
is ready. Cloud runs only require the SDK and an authenticated account.
If quota runs out, offer local compilation, the monthly reset, or the
[Membership page](https://app.manhattanreasoning.com/#/membership)
for available packs. Board time is separate. Leave purchases to the user.

For a requested hardware demo, use the SDK multiply-accumulate
[example](https://github.com/ManhattanReasoning/manhattan-reasoning-sdk/tree/v0.9.0/examples)
with app.py and design.py together. Inspect both files. Verify the hardware returns
27 for 3 × 4 + 3 × 5. Report the actual readback and confirm release with `mrg status`.

Check `mrg --help` and `docker info --format '{{.ServerVersion}}'` for local builds.
If missing, use a project virtual environment and install
`python -m pip install manhattan-reasoning-gym amaranth`. Docker must be running.
The first build may download a large pinned image. Keep the SDK default.
For setup checks alone, report readiness without launching builds.

## Build and measure

1. Inspect the project's instructions, design and tests. For a new design, start
   from the SDK example above. Preserve the `wb_*` interface.
   Hardware addresses are word indices. Host byte offsets are four times those indices.
2. Simulate writes, readback and acknowledgement before optimizing. Run
   `mrg synth design.py` with the project's actual design path. Capture JSON stdout
   separately from diagnostics. Stop on failure and identify the first actionable error.
3. For timing, run `mrg pnr design.py`. Report available utilization, fmax_mhz,
   timing_met and the target clock. Distinguish missing metrics from zero.
   If timing fails, inspect the critical path before suggesting a pipeline stage.
   Record latency changes and rerun tests and the same build to compare.
   Synthesis alone establishes neither timing closure nor functional correctness.

## Cloud

Only use board time or cloud build minutes when requested. Never fall back
to cloud automatically. Use an existing authenticated session or run
`mrg login --no-browser`. Share the approval link and wait for approval, then
record existing sessions with `mrg status --json`. Never print credentials.
Inspect the host application before
`mrg run app.py` because it programs real hardware even with local compilation.
Use `mrg run --cloud app.py` only for requested remote compilation. Verify known register outputs.
Release a board acquired for this task with `mrg reset --session ID` even after test failure,
unless the user wants it retained. Leave pre-existing sessions alone.
