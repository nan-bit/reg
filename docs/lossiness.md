# Lossiness contract

**Status:** normative (`v0.1.0` archive).

The evidence graph is not a general compressor of the raw stream; it is a
deliberate discard of everything irrelevant to a fixed, enumerated query set.

## Supported question set

| # | Query | Layer |
|---|---|---|
| 1 | `separation_timeline(entity_id)` | B |
| 2 | `first_envelope_intersection(entity_id)` | B |
| 3 | `frames_at_risk(entity_id, threshold)` | B |
| 4 | `reachable_entities(t_start, t_end)` | B |
| 5 | `declared_bound(t)` | A |
| 6 | `violations(window)` | A |
| 7 | `verdicts(declaration_id)` | A |
| 8 | `verify_chain()` | A |
| 9 | `incident_report(t_incident)` | A + B |

`acknowledgments()` is supported as an extra Layer A query outside the priced
coverage denominator.

## Quantization tolerances

| Constant | Value | Governs |
|---|---|---|
| `DISTANCE_TOL_M` | `0.01` (1 cm) | `min_distance` and transition splitting |
| `AREA_QUANT_SIGFIGS` | `2` | `overlap_area` and envelope `area` |
| `TIME_TOL_S` | `0.01` (10 ms) | Interval endpoints |
| `GEOM_SIMPLIFY_TOL_M` | `0.005` (5 mm) | Polygon simplification (`simplify + d/2 <= d`) |

### The rate range these hold in

Endpoints quantize to `1 / TIME_TOL_S` = **100 Hz** (`TIME_BASE_MAX_RATE_HZ`).
At or below 100 Hz every frame maps to a distinct instant. Above 100 Hz
multiple frames share an instant; Layer B per-frame queries can miss
`DISTANCE_TOL_M` by more than one quantum (up to 0.0140 m on `near_miss` at
1 kHz). Layer A timestamps are unquantized ([`limitations.md`](limitations.md) §5).

## Three resolution levels

| Level | Keeps | Loses |
|---|---|---|
| **occurrence** (±1 s) | Record tables + entities + DSSAD-aligned occurrences (`envelope_entered/left`, `contact_began/ended`, `closest_approach`) | Continuous edge intervals and envelope rows |
| **transition** (10 ms) | Above + quantized relationship intervals (`INTERSECTS`, `SEPARATION`, `CONTACT`) and deduplicated envelopes | Identical adjacent frames |
| **per-frame** (10 ms) | Above expanded to one row per frame | Raw sensor streams and sub-tolerance motion |

## Retained, discarded, unanswerable

- **Retained:** topological/metric relationship intervals (`INTERSECTS`,
  `SEPARATION`, `CONTACT`, `min_distance`, `overlap_area`), transition
  timestamps to `TIME_TOL_S`, **verbatim** signed `Declaration`, `Verdict`, and
  `Acknowledgment` rows (plus `epoch_heads` and `anchor_receipts`),
  `edge_layer_basis`, build environment keys, and `outer_wkb` on rows retaining
  inner geometry.
- **Discarded:** raw sensor streams/frames, full joint-state trajectories,
  sub-tolerance motion, exact un-simplified polygons on non-retained frames
  (recomputable in the same environment), and unimplemented DSSAD `R157SWIN`
  (explicitly declared absent in `meta[occurrence_retention]`).
- **Unanswerable:** exact positions of uninvolved entities between transitions,
  absence of an entity from the room (only absence from the graph is known),
  sub-10 ms timing on Layer B intervals, exact overshoot distance outside a
  vetoed bound, and any Layer B claim on a mobile robot without trusted
  localization.
