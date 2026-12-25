# The mobile base — what moving the robot does to the argument

> **A fixed base is not a simplification of the mobile case. It is the special
> case in which the certifiable and uncertifiable layers coincide.**

Every published retention figure in [`retention.md`](retention.md) is measured
on the fixed-base planar arm (`ORIGIN_FRAME`). `reg` also includes mobile-base
support and four unpriced fixtures (`MOBILE_LIMITS` / `MOBILE_SCENARIOS` in
`reg/scenarios.py`). Allowing the base to drive changes three things:

## 1. `computed_bound` stops existing

For a bolted arm, `reg.enforce.computed_bound(limits)` returns the workspace
disc `sum(link_lengths) + link_radius`. A driven base has an unbounded workspace
and no horizon-free radius exists. `computed_bound` therefore **refuses** any
`Limits` with nonzero base bounds, naming the field.

- `horizon_bound(state, limits, window, substep_dt)` rests on
  `outer_radius(outer_envelope(...))` alone for a mobile robot, making
  `tests/test_envelope.py::test_no_bang_bang_trajectory_escapes_the_outer_envelope`
  load-bearing for every mobile VETO.
- Inside `outer_envelope`, the workspace disc radius adds the base's
  translation bound so the final intersection never silently clips away valid
  reachable states.
- Unlike planner-coupled reachability frameworks (RTD/REFINE), `reg` cannot
  assume a verified fail-safe manoeuvre: enforcement is independent of the
  planner and records passivation without commanding a stop.

## 2. World-frame reachability drops from Layer A to Layer B

For a fixed arm, "base at the origin" is a mounting fact. For a mobile robot,
room-frame pose comes from localization (perception or drifting wheel odometry):

- `BasePose` carries an explicit, no-default `PoseSource`; edges resting on a
  room-frame pose are tagged **Layer B** (`reg.store.open_edge` refuses Layer A).
- `BaseVelocity` carries an explicit, no-default `VelocitySource`;
  `reg.envelope.envelope_layer` takes the **weakest** of `Limits.source`,
  `BaseVelocity.source`, and posed-configuration status, storing every input in
  `edge_layer_basis`.
- Body-frame reachability (*"1.2 m ahead-left of the base"*) remains Layer A
  when limits and base velocity are proprioceptive.

## 3. Outer-set geometry is a disc (sound, loose)

`outer_envelope` integrates base translation and yaw bounds (`d_trans`, `d_yaw`)
from `base_motion_bounds`: yaw folds into joint 1 (exact), while translation is
Minkowski-summed via a `shapely` `buffer` (a disc). A nonholonomic
differential-drive base cannot move sideways, so the disc over-approximates its
curved Dubins-like reachable set. Combined with the radial overclaim check
([`limitations.md`](limitations.md) §3, §10), VETOs remain sound (never false
positives) at the cost of reduced detection power on heading/lateral claims.
`reg.envelope.outer_envelope_looseness(limits)` reports this qualifier with
the scalar result.

## Fixtures (unpriced)

Four driving fixtures live in `reg/scenarios.py` (`mobile_transit`,
`mobile_frozen_arm`, `mobile_overclaim`, `mobile_derived_velocity`) and are
exercised by `tests/test_scenarios.py`, `tests/test_graph.py`, and
`tests/test_enforce.py`. Claim 1 retention pricing remains fixed-base only.
