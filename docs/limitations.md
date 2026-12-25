# Limitations

**Status:** normative for what this project may claim (`v0.1.0` archive).

Each entry states what the limitation is, what it costs, and what a stronger
claim would require.

---

## 1. Recomputed envelope geometry assumes the same code, shapely, and platform

Most `envelope` rows store `geometry_wkb = NULL` and recompute polygons on
demand via `reg.graph.envelope_at(conn, t)`. GEOS operations and libm `sin`/`cos`
are deterministic **within one architecture and library build**, not across
architectures (`x86_64/Linux` vs. `arm64/Darwin` differ in last bits).

- `meta` records six buildinfo keys (`reg.store.ENVIRONMENT_KEYS`): Python
  version, numpy, shapely, GEOS, OS, and machine.
- `envelope_at` compares five (`RECOMPUTE_ENVIRONMENT_KEYS`; Python patch
  version is recorded-only) and **refuses** to recompute off the recording
  environment. This detects mismatch; it does not attribute which library moved
  (and C library / libm is not recorded portably).
- `envelope_hash` quantizes coordinates to `HASH_COORD_PRECISION` (9 decimal
  places), so matching hashes do not prove bit-identical polygons across
  platforms.
- Layer A attestation records and `verify_chain()` do not depend on geometry
  libraries.

## 2. The retained envelope is an under-approximation

`reg.envelope.compute_envelope` samples finitely many constant-acceleration
control sequences and unions their swept bodies — an **inner** approximation.
`reg.envelope.outer_envelope` pushes the horizon-limited joint/base box through
forward kinematics — an **outer** approximation.

- *"Could have reached (x, y)"* — supported inside the sampled polygon.
- *"Could not have reached (x, y)"* — supported outside the outer set (exact
  boundary on rows that retain `outer_wkb`; radial disc `outer_radius`
  elsewhere).
- Between the two lies an undecided gap. Both are kinematic (no dynamics/torque
  model) and looser than zonotope methods (ARMTD/ARMOUR).

## 3. The overclaim check is radial: how far, not which way

`reg.enforce.horizon_bound(state, limits, window, substep_dt)` tests declared
polygons against a disc radius:

- **Fixed-base `Limits`** (all 11 priced fixtures, zero base bounds):
  `min(outer_radius(outer_envelope(...)), computed_bound(limits))`.
- **Mobile `Limits`** (nonzero base bounds, e.g. `MOBILE_LIMITS`):
  `outer_radius(outer_envelope(...))` alone; `computed_bound` refuses.

The check is **sound** (no truthful declaration is vetoed) and **incomplete**:
it catches radial overclaims (reaching too far) but not angular ones (pointing
where the arm cannot turn in time). Adopting polygon containment against
`outer_envelope` would re-label three of five fault fixtures, so it remains
unadopted. Enforcement independence from `reg.declare` is structural
(`tests/test_enforce.py`).

## 4. A Layer A envelope is Layer A only if its `Limits` are

Field-name checks catch entity references on `ProprioState`, not perceptual
taint arriving inside numeric bounds (e.g., ISO/TS 15066 SSM speed limits derived
from measured separation). `Limits.source` is therefore required with no
default: `PROPRIOCEPTIVE` → `A`, `DERIVED` → `B`, persisted in
`meta['limits_source']`. Missing provenance is `COULD-NOT-EVALUATE`. The binary
tag does not yet carry a graded integrity attribute (e.g., PLd safety scanner vs.
unrated camera).

## 5. Above 100 Hz the artifact cannot address every frame

Interval endpoints quantize to `TIME_TOL_S` = 10 ms (`TIME_BASE_MAX_RATE_HZ` =
100 Hz). Above 100 Hz multiple frames share one addressable instant (e.g., 11 per
instant at 1 kHz). On `near_miss` at 1 kHz, `separation_timeline` misses its
0.01 m predicate by up to 0.0140 m — a **quantization limit**, not sampling
loss (269 intervals at both 100 Hz and 1 kHz). Builds record
`time_base_resolves_frames` in `meta` and warn on stderr. Layer A timestamps
are **not** quantized and remain exact at any rate.

## 6. Commitment default is `none`; anchors are opt-in and trust-root gated

At artifact close, `reg.graph.build` defaults `commitment` to `None` (writing
`meta[commitment] = "none"`). Available options behind the
`(ChainHeads) -> Commitment` seam:

- **On-site witness** (`witness-hmac-sha256-v1`, `--witness`): HMAC over both
  chain heads under a third independent key. Proves a second on-site party saw
  the heads — **not** a third-party timestamp. Does not compose with the anchor
  adapters.
- **RFC 3161 TSA** (`rfc3161-sha256-v1`, `reg/anchor_tsa.py`): timestamps each
  closed epoch head. Offline verification requires caller-supplied trust roots;
  without them the check reports `COULD-NOT-EVALUATE`.
- **Rekor v2** (`rekor-v2-inclusion-v1`, `reg/anchor_rekor.py`): publishes each
  epoch head inside an in-toto/DSSE statement and pins the TUF log key inside
  the receipt for offline verification. Note `reg/anchor_rekor.py` currently
  depends on private `sigstore._internal.*` APIs.

Only 32-byte heads leave the operator boundary. Re-issuance detection by
recomputing heads from stored records needs no key at all. No anchor attests to
the *truth* of the records folded into a head.

### Tamper-evidence threat model

| Attacker | Mitigation |
|---|---|
| Key compromise (steals MAC key, rewrites earlier verdicts) | Per-epoch MAC ratchet (`k_{i+1} = SHA-256(k_i)` every 1,024 records, predecessors erased) |
| Re-issuer (re-runs history offline under fresh keys, backdates) | Opt-in RFC 3161 timestamps and/or Rekor v2 inclusion proofs per epoch head |
| Tail trimmer (deletes newest records) | Anchored epoch head commits to history the trimmer cannot reproduce |

## 7. Forward security is per epoch, and the verifier still holds the keys

`reg/chain.py` implements Schneier–Kelsey (1998) per **epoch** (1,024 records,
format `chain-sha256-v2`; `v1` still verifies): each epoch closes with a Merkle
root and an Ed25519 checkpoint signature (`reg/ed25519.py`).

- A stolen key still forges the remainder of its own epoch (not prior epochs).
- The checkpoint key is derived from the epoch-0 key (independent in role, not
  custody). External `key_id` values are permitted by the verifier unless
  bound by an anchor.
- Offline verification hands the keyring to the auditor, so **anyone who can
  verify can also forge** (absent external anchors).
- `reg/ed25519.py` is pure-Python, non-constant-time (acceptable for build-time
  epoch signing); as of `v0.1.0` `_decode_point` rejects `y >= p`, negative zero,
  and 8-torsion low-order points.

## 8. The artifact contains personal data (obligations stated, not discharged)

Nothing here is legal advice or a claim of compliance. Per shift, the artifact
records proximity/contact rows naming `kind='human'`, `unit_id`, `operator_id`,
and `run_start_utc` — together identifying a shift/person. Under EU law this
triggers GDPR employment-data obligations (and in Germany §87(1)(6) BetrVG
co-determination), plus AI Act Art. 26(7) worker notice and likely a Art. 35
DPIA. The six-month retention floor (Art. 19 / 26(6)) is expressly subordinate
to data-protection law.

The deployer must declare three no-default keys at build time
(`reg.identity.Disclosures`): `worker_notice`, `dpia_reference`, and
`operator_id_kind`. Recording is not discharging, and the legal **retention
basis** remains an explicit gap with no key. Schema minimisation omits names,
images, biometrics, and raw frames (`entity` has 4 columns).

## 9. Published retention figures are fixed-base results

All figures in [`retention.md`](retention.md) are measured on the fixed-base
planar arm. Mobile-base `computed_bound` refusal and Layer B pose tagging are
implemented ([`mobile-base.md`](mobile-base.md)), and four mobile fixtures
exist in `reg/scenarios.py`, but none is priced.

## 10. Mobile base outer set uses a disc, not a nonholonomic model

See [`mobile-base.md`](mobile-base.md) §3. Sound over-approximation; heading
and lateral constraints are loose by `d_trans` in every direction.

## 11. `qd` carries no provenance; column rules stay static

`envelope_layer` now takes the weakest of `Limits.source`, `BaseVelocity.source`,
and posed-configuration status and records inputs in `edge_layer_basis`. Two
gaps remain:

1. `ProprioState.q` / `qd` carry no provenance tag (encoder vs. visual
   estimator is indistinguishable).
2. `reg.bench.COLUMN_RULES` classifies `base_vel_source` statically as Layer A
   rather than by cell value (only affects mobile headers, not the priced
   24-column fixed-base header).

## 12. Self-description: one question still needs prose on unretained rows

`python -m reg.query FILE --cold-read` inspects what the file proves alone:

| Claim | Cold-read row(s) |
|---|---|
| 1 (Retention / recomputation) | `recompute-discarded-polygon`, `recording-environment` |
| 2 (Query) | `reached-point` |
| 3 (Sufficiency boundary) | `layer-tag-basis` |
| 4 (Attestation) | `chain-intact`, `passivation-acknowledged`, `anchor-witnessed` |
| Disclosure (not compliance) | `disclosures-stated` |

The layer-tag basis and recording-environment gaps are closed inside the
artifact. For *pointwise reachability*, rows that keep `outer_wkb` answer by
polygon; rows that discard geometry answer radially (`outer_radius`) and
require same-environment recomputation (§1).
