# `reg` documentation index

Archived snapshot (`v0.1.0`, Oct 2026). Precedence: where historical plans
disagree with prior art or code, prior art and code win.

| Document | Standing | What it covers |
|---|---|---|
| [`limitations.md`](limitations.md) | **Normative** | §§1–12: what the artifact cannot prove, threat model, cold-read matrix, personal data |
| [`sufficiency.md`](sufficiency.md) | **Normative** | Layer A / Layer B boundary and which audit claims survive an uncertifiable perceiver |
| [`lossiness.md`](lossiness.md) | **Normative** | Supported 9-query set, Retained/Discarded/Unanswerable, tolerances, 100 Hz ceiling |
| [`retention.md`](retention.md) | Measured | Claim 1 retention costs (50 Hz–1 kHz), sourced sensor-log range, measured `ros2 bag record` comparison |
| [`mobile-base.md`](mobile-base.md) | Design summary | What changes when the base drives (`computed_bound` refusal, body-frame vs. room-frame layers, disc looseness) |
| [`adopting.md`](adopting.md) | Guide | Abstract pattern, module reuse boundary, non-robot worked example (`tests/test_adopting_example.py`) |
| [`archive/plan.md`](archive/plan.md) | Frozen history | Original 10-phase prototype plan (2026-08-18) |
| [`archive/prior-art.md`](archive/prior-art.md) | Frozen history | 6-pass prior-art survey (27k words; 2026-08-18 to 2026-09-05) |

## Reading order

1. [`../README.md`](../README.md) — overview and runnable incident/tamper/witness demo
2. [`limitations.md`](limitations.md) and [`sufficiency.md`](sufficiency.md) — what the project may and may not claim
3. [`lossiness.md`](lossiness.md) and [`retention.md`](retention.md) — retention contract and measured byte costs
4. [`adopting.md`](adopting.md) — reusing the declaration/verdict/chain pattern outside robotics
