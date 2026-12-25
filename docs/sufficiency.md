# Sufficiency boundary — Layer A vs. Layer B

**Status:** normative for what this project may claim (`v0.1.0` archive).

Every edge and occurrence carries a `layer` tag (`A` or `B`) derived from
`reg.store.EDGE_SPECS` / `OCCURRENCE_SPECS` and runtime provenance inputs stored
per edge in `edge_layer_basis`.

## 1. The finding

**A volume derived from perception inherits perception's failure modes. You
cannot ground a certifiable envelope in an uncertifiable perceiver.**

Any claim about the world (*"no contact occurred"*, *"closest approach was
7 cm"*) is a conjunction of (1) where the robot could reach (proprioception +
limits) and (2) where the entity was (perception in a real robot; simulator
ground truth here). A conjunction is no stronger than its weaker conjunct.
Tagging every edge makes that dependence explicit in the artifact itself.

## 2. The asymmetry: attestation is Layer A

Every attestation query — declaration, enforcement verdict, hash chain,
passivation acknowledgment, and epoch anchors — is **Layer A**. None references
any entity, so no perceptual error can forge compliance or mask a violation.
This applies the IEC 61784-3 black-channel pattern twice: once around the
policy and once around perception.

## 3. Question classification by layer and resolution

| Query | Layer | Needs | Note |
|---|---|---|---|
| `declared_bound`, `violations`, `verdicts`, `verify_chain`, `acknowledgments` | **A** | Record tables | Survive at every resolution, including occurrence (±1 s) |
| `did_contact_occur`, `min_separation`, `time_of_closest_approach` | **B** | Occurrences | Survive at occurrence resolution |
| `separation_timeline`, `first_envelope_intersection`, `frames_at_risk`, `reachable_entities` | **B** | Edge intervals | Require transition or per-frame resolution |
| `incident_report` | **A + B** | Both | Populates GSN `assumption` whenever a Layer B fact is cited |

*(Control-rate scaling is measured in [`retention.md`](retention.md); time-base
limits above 100 Hz are in [`limitations.md`](limitations.md) §5.)*

## 4. What moves an edge from Layer A to Layer B

`reg.envelope.envelope_layer` returns the **weakest** of:

1. `Limits.source` (`PROPRIOCEPTIVE` → `A`; `DERIVED`, e.g., ISO/TS 15066 SSM
   speed bounds → `B`).
2. `BaseVelocity.source` (`PROPRIOCEPTIVE` → `A`; `DERIVED`, e.g., visual
   odometry → `B`).
3. Whether `robot_config` states a room-frame `BasePose` (fixed-base mounting
   fact → `A`; posed/localized configuration → `B`).

All inputs are required with no defaults and persisted in `edge_layer_basis`.
For the priced fixed-base fixtures, the base is fixed at the origin so
world-frame reachability is Layer A; for the four mobile fixtures in
`reg/scenarios.py` (`MOBILE_SCENARIOS`), room-frame reachability is Layer B
([`mobile-base.md`](mobile-base.md)).

## 5. What this boundary does not solve

- **Graded integrity:** a binary `A`/`B` tag puts an IEC 61496 PLd safety
  scanner and an unrated camera in the same `DERIVED` bucket. Modeling that
  requires an integrity attribute alongside the layer tag.
- **Joint-rate provenance:** `ProprioState.q`/`qd` assume encoders and carry no
  source tag ([`limitations.md`](limitations.md) §11).
- **Personal data:** the identity block (`unit_id`, `operator_id`,
  `run_start_utc`) is Layer A — the Layer A/B boundary is not a privacy
  boundary ([`limitations.md`](limitations.md) §8).
