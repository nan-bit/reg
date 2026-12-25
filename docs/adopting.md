# Adopting the pattern

The reusable pattern behind `reg`, without the robotics domain. A runnable
non-robot example lives in `tests/test_adopting_example.py`.

## The pattern

1. **Declaration.** The acting side states a bound on what it is about to do —
   expressed as a 2D region — and signs it.
2. **Verdict.** An independent side recomputes what happened from its own
   observations (never trusting the declaration) and signs whether the bound
   held.
3. **Commit.** Each side's records are hash-chained and signed under a separate
   key, with per-epoch forward security and optional external anchoring.
4. **Query.** Chained records land in SQLite and answer cold-read queries long
   after the originating process is gone.

## Reuse boundary

- **Reuse:** `reg.declare`, `reg.enforce`, `reg.chain`, `reg.commit`,
  `reg.anchor_tsa`, `reg.anchor_rekor`, `reg.store`, and `reg.query`.
- **Replace:** the domain's observation step (`Enforcer`, `reg.envelope`,
  `reg.kinematics`, `reg.scenarios`, `reg.sim`).

## Worked example: an agent's tool budget

`tests/test_adopting_example.py` expresses an agent's `(calls, kilotokens)`
budget as a rectangle, checks cumulative usage with
`reg.enforce.escape_region`, chains signed `Declaration` and `Verdict` records
into SQLite, and queries the offending action cold.

## What this does not give you

It proves whether the acting side honored the bound it declared — not whether
the bound itself was well-chosen.
