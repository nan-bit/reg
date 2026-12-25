# reg — architectural invariants

> **Archived repository (`v0.1.0`).** Retained as a read-only reference. The
> rules below document the structural contracts that keep `reg`'s claims honest.

## Stack & dependencies

Python 3.11+ · `numpy` · `shapely` · `matplotlib` · `sqlite3` / `hmac` /
`hashlib` (stdlib) · `pytest` (dev).

The opt-in anchor adapters (`reg/anchor_tsa.py`, `reg/anchor_rekor.py`) are the
deliberate dependency exceptions taken in epic #313: `rfc3161-client==1.0.9`,
`sigstore==4.5.0`, plus direct imports `cryptography>=43` and
`sigstore-models==0.0.6`. Core artifact reading and verification stay
stdlib-only beyond `numpy`/`shapely`.

```bash
.venv/bin/pytest
```

## The three structural rules

### 1. Layer A / Layer B boundary is structural

Layer A (certifiable) is proprioception, actuation limits, declarations,
verdicts, and the hash chain. Layer B (uncertifiable) is everything involving
entities outside the robot.

- `ProprioState` has no field naming any entity (`tests/test_layer_boundary.py`).
- `Limits.source` is required with no default; `reg.envelope.envelope_layer`
  maps provenance (`Limits.source`, `BaseVelocity.source`, and whether a
  room-frame `BasePose` is stated) to `A` or `B` and persists inputs in
  `edge_layer_basis` and `meta['limits_source']`. Missing provenance is
  `COULD-NOT-EVALUATE`, never `A`.

### 2. Determinism within one platform

Seed everything; take the seed as an argument and record it. Same seed, same
bytes on a given architecture. Cross-architecture bit-identity is **not**
claimed (`sin`, `cos`, and GEOS differ between `x86_64/Linux` and
`arm64/Darwin`). Bit-identity tests record their capture platform and report
`COULD-NOT-EVALUATE` elsewhere, while negative divergence tests stay ungated.
Artifacts record build environment metadata via `reg.store.ENVIRONMENT_KEYS`,
and `reg.graph.envelope_at` refuses to recompute discarded polygons off the
recording environment.

### 3. Enforcement must not trust the policy

`reg/enforce.py` imports from `reg/declare.py` no further than the dataclass
and action classes (`tests/test_enforce.py`).

- **Fixed-base `Limits`** (the eleven priced fixtures, zero base bounds):
  `horizon_bound` is `min(outer_radius(outer_envelope(...)), computed_bound(limits))`.
- **Mobile `Limits`** (nonzero base bounds, e.g., `MOBILE_LIMITS` in
  `reg/scenarios.py`): `horizon_bound` uses `outer_envelope` alone;
  `computed_bound` refuses loudly because a driven base has no horizon-free
  workspace disc.

The check is radial-only (detects reaching too far, not turning the wrong way);
see [`docs/limitations.md`](docs/limitations.md) §3. `Enforcer.offer(declaration, state)`
requires `state` with no default.

## Engineering rules

- **Never invent a default** for parameters, thresholds, or limits. Fail loudly
  and name what is missing.
- **Three-valued checks:** *pass*, *fail*, or *could-not-evaluate* — the third
  never resolves to the first. Every check ships with a negative test.
- **Historical provenance:** `.wake/` holds 84 in-toto JSON statements from the
  unattended `wake-runner` build history (Aug–Oct 2026). Do not hand-edit.

## Portfolio mapping

`reg` is showcased on **ernan.dev** (`https://ernan.dev/projects/reg`), built
and deployed from [nan-bit/portfolio](https://github.com/nan-bit/portfolio).

- **Portfolio files:** `src/pages/projects/reg.astro` (article) and
  `src/pages/projects/index.astro` (listing).
- **Stack owner:** `nan-bit/portfolio` owns Astro, Cloudflare, and Firebase
  Hosting — see its `AGENTS.md` for build, cache, preview, and deploy rules.
- **Boundary:** `reg` has no web or deploy config. If any public claim, figure
  (`docs/retention.md`), or caveat (`docs/limitations.md`) changes here, update
  `src/pages/projects/reg.astro` in `nan-bit/portfolio`.
