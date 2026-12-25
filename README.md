# reg — a reachability evidence graph

> **Archived research prototype** (`v0.1.0`, built Aug–Oct 2026). Read-only
> reference artifact; the write-up is at [ernan.dev/projects/reg](https://ernan.dev/projects/reg).

A retainable, queryable, tamper-evident SQLite audit artifact for robot autonomy.

Safety work tries to keep a robot inside a bound while it moves. `reg` addresses
post-hoc reconstruction: months later, with the robot stopped, answering what the
policy *declared* it would do, what an independent check *concluded*, what
happened in the scene, and whether either side rewrote the record.

It is a narrower instance of Winfield & Jirotka's Ethical Black Box proposal
([`docs/archive/prior-art.md`](docs/archive/prior-art.md) §11) with three
changes:

1. **The record is not the robot's self-report.** Declarations and enforcement
   verdicts are separate records signed by different parties.
2. **Integrity is a keyed hash chain** with per-epoch forward security, not an
   unkeyed per-record checksum.
3. **Retention is built for the six-month window after an incident**, measured at
   **267 GB** per robot at 50 Hz (occurrence resolution) — roughly **684x** below
   an assumed 1 TB/day raw sensor log ([`docs/retention.md`](docs/retention.md)).
   The artifact side is measured (at 50 Hz, with manual measurements up to 1 kHz);
   the sensor side is a sourced projection, never measured here. Note that
   against measured 24-column `ros2 bag record` MCAP bags, the SQLite artifact is
   **larger** under every profile (**2.01x** uncompressed, **9.12x** `zstd_fast`,
   **13.06x** `zstd_small`).

Everything serves one sentence:

> The model declared it would stay inside this bound. Here is where it tried to
> exceed it. Here is what the enforcement layer did. Here is the signature chain
> proving neither side rewrote the record.

## What this is not

No perception, vision, or SLAM; no 3D or dynamics model; no physics engine; no
real-time path; no learned policy; no PKI beyond keys in a JSON keyring file. It
is not an HJ reachability solver (`compute_envelope` is a sampled **inner**
approximation; `reg.envelope.outer_envelope` is a horizon-limited **outer**
approximation). It is not a proposed standard or a novel reachability method —
precedents are catalogued in [`docs/archive/prior-art.md`](docs/archive/prior-art.md).

## The four claims

| | Claim | Status |
|---|---|---|
| **4** | **Attestation** — declaration, independent verification, verdict, hash chain, acknowledgments | `landed` — `reg/declare.py`, `reg/enforce.py`, `reg/chain.py`, `reg/ed25519.py`, opt-in RFC 3161 (`reg/anchor_tsa.py`) & Rekor v2 (`reg/anchor_rekor.py`) anchoring |
| **3** | **Sufficiency boundary** — Layer A (proprioceptive) vs. Layer B (perception-dependent) claims | `landed` — structural `ProprioState` boundary, required `Limits.source` / `BaseVelocity.source` / `BasePose.source`, per-edge `edge_layer_basis`, [`docs/sufficiency.md`](docs/sufficiency.md) |
| **2** | **Query** — audit questions answered from the graph alone | `landed` — `reg/query.py` answers all nine questions incl. `incident_report()`, with deferred chain/anchor imports and no stream imports |
| **1** | **Retention** — cost to keep the artifact for six months | `landed, reframed` — **267 GB** / **~684x** at 50 Hz (98.5% attestation records, vs. assumed 182.5 TB sensor log); **4.72 TB** / **~39x** at 1 kHz; larger than measured `ros2 bag record` MCAP bags ([`docs/retention.md`](docs/retention.md)) |

## Key caveats (read before citing)

- **Structure of non-repudiation, not hardware non-repudiation.** Both chain
  keys live in the same process in this prototype, stored in a plaintext JSON
  keyring with no rotation or revocation.
- **Per-epoch forward security, verifier still holds keys.** `reg/chain.py`
  implements Schneier–Kelsey's MAC ratchet (`k_{i+1} = SHA-256(k_i)` every 1,024
  records, predecessors erased) with Merkle roots and Ed25519 checkpoints. A
  stolen key cannot rewrite earlier epochs, and opt-in external anchors
  (`rfc3161-sha256-v1`, `rekor-v2-inclusion-v1`) deter re-issuance and tail
  truncation. Without anchoring or a witness, `meta[commitment]` records `none`.
- **On-site witness ≠ third-party timestamp.** `--witness` proves a second
  on-site keyholder saw the chain heads; only RFC 3161 timestamps or Rekor v2
  proofs attest existence/publication to an outside party.
- **Personal data.** Proximity/contact rows for `kind='human'` plus
  `operator_id` and `run_start_utc` identify a shift. No column names a person,
  and GDPR/BetrVG obligations are stated — not discharged — in
  [`docs/limitations.md`](docs/limitations.md) §8.
- **Fixed-base published figures.** Every priced figure is on the fixed-base
  planar arm (`ORIGIN_FRAME`). Four mobile fixtures exist in `reg/scenarios.py`
  but are unpriced ([`docs/mobile-base.md`](docs/mobile-base.md)).
- **Platform-scoped determinism.** `same seed, same bytes` holds within one
  architecture (`x86_64/Linux` CI vs. `arm64/Darwin`), not across architectures.
  Full limits are in [`docs/limitations.md`](docs/limitations.md).

## How to run

Python 3.11+. Core graph math uses `numpy` and `shapely` (`matplotlib` for
`reg.viz`); `sqlite3`, `hmac`, and `hashlib` are stdlib so unanchored artifacts
open without a crypto runtime. The opt-in anchor adapters depend on pinned
`rfc3161-client==1.0.9` and `sigstore==4.5.0` (plus direct imports
`cryptography>=43` and `sigstore-models==0.0.6`).

```bash
python3.11 -m venv .venv
.venv/bin/pip install -e ".[dev]"
.venv/bin/pytest
```

CLI entry points: `python -m reg.sim`, `python -m reg.graph`,
`python -m reg.query`, and `python -m reg.bench` (each supports `--help`).

## Reading an incident

```bash
python -c "from reg.chain import generate_keyring, write_keyring; write_keyring(generate_keyring(), 'keyring.json')"
python -m reg.sim   --scenario declared_violation --seed 0 --out dv.csv
python -m reg.graph build dv.csv --out dv.sqlite --keyring keyring.json \
    --replan-interval 0.5 --declaration-horizon 0.5 --watchdog-period 1.0 \
    --run-start 2026-08-21T09:00:00Z --unit-id arm-07 --operator-id op-day-shift \
    --worker-notice not-given --dpia-reference none --operator-id-kind pseudonym
python -m reg.query dv.sqlite --incident 3.5 --keyring keyring.json
```

Output (abridged):

```
incident report: t=3.5000 s
verdict:    ANSWERED
integrity:  VERIFIED
incident:   yes
note:       2 declaration(s) in force at t=3.5; 51 of 51 adjudication(s) in [3.0, 4.0] were not permitted …

[declared] ANSWERED (evidence layer A)
At t=3.0000s the policy declared envelope env_95506a4e3d27bc96 (area 0.83 m²)
  action_class: reach, horizon 500ms, seq 6, declaration declared_violation-decl-00006
  in force from t=3.0000s to t=3.5000s
…

[violation] ANSWERED (evidence layer A)
At t=3.0000s a commanded action was not permitted as issued
  fault: DECLARATION_ACTION_MISMATCH
…

[enforcement] ANSWERED (evidence layer A)
Enforcement adjudicated verdict declared_violation-verdict-00150 at t=3.0000s
  outcome: CLAMP to envelope env_55ad010616fe70b3 (area 0.83 m²)

[integrity] VERIFIED (evidence layer A)
Chain verified: 262 records, 0 breaks
```

Tamper with a copy and verify both commands exit 3:

```bash
python -m reg.query dv.sqlite --verify-chain --keyring keyring.json \
    --tamper declaration:first:horizon=9.5 --tamper-out tampered.sqlite  # exit 3
python -m reg.query tampered.sqlite --incident 3.5 --keyring keyring.json  # exit 3
```

### Committing the chain heads

```bash
python -c "from reg.commit import generate_witness, write_witness; write_witness(generate_witness('witness-safety-officer'), 'witness.json')"
python -m reg.graph build dv.csv --out dv.sqlite --keyring keyring.json \
    --witness witness.json \
    --replan-interval 0.5 --declaration-horizon 0.5 --watchdog-period 1.0 \
    --run-start 2026-08-21T09:00:00Z --unit-id arm-07 --operator-id op-day-shift \
    --worker-notice not-given --dpia-reference none --operator-id-kind pseudonym
python -m reg.query dv.sqlite --verify-chain --keyring keyring.json --witness witness.json
```

Reports `commitment: VALID`. Recomputed chain heads are also checked against the
recorded heads without any key at all.

## Documentation

See [`docs/README.md`](docs/README.md). Build provenance from the unattended
runner (`nan-bit/wake-runner`, superseding `nan-bit/issue-runner`) is preserved
in `.wake/` (84 in-toto JSON statements).

## License

MIT — see [`LICENSE`](LICENSE).
