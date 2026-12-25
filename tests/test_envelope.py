"""The proprioception-only envelope: the boundary, the invariants, the refusals."""

from __future__ import annotations

import ast
import dataclasses
import inspect
import math
import pathlib
import platform
import subprocess
import sys
import textwrap
import warnings

import numpy as np
import pytest
from shapely.geometry import Point, Polygon
from shapely.ops import unary_union

import reg.envelope
from reg.envelope import (
    HASH_COORD_PRECISION,
    MAX_OUTER_GRID_CONFIGS,
    SUBSTEP_DT,
    base_motion_bounds,
    compute_envelope,
    envelope_area,
    envelope_hash,
    outer_envelope,
    outer_envelope_looseness,
    outer_radius,
    reachable_joint_box,
)
from reg.kinematics import ORIGIN_FRAME, BaseFrame, link_polygons
from reg.types import (
    BaseVelocity,
    Limits,
    LimitSource,
    Obstacle,
    ProprioState,
    StateFrame,
    VelocitySource,
)

LIMITS = Limits(
    q_min=np.array([-np.pi, -2.6]),
    q_max=np.array([np.pi, 2.6]),
    qd_max=np.array([2.0, 2.5]),
    qdd_max=np.array([8.0, 10.0]),
    link_lengths=np.array([0.5, 0.4]),
    source=LimitSource.PROPRIOCEPTIVE,
    link_radius=0.05,
    base_v_max=0.0,
    base_a_max=0.0,
    base_omega_max=0.0,
    base_alpha_max=0.0,
)
N_CORNERS = 2 ** len(LIMITS.link_lengths)

MOVING = ProprioState(t=0.0, q=np.array([0.2, 0.4]), qd=np.array([0.5, -0.3]), base_vel=None)
STATIONARY = ProprioState(t=0.0, q=np.array([0.2, 0.4]), qd=np.array([0.0, 0.0]), base_vel=None)

# Small enough to keep the suite quick; the invariants below do not depend on it.
N = 16


def body(q: ProprioState | np.ndarray) -> Polygon:
    """The robot's body in one configuration, as a single geometry."""
    return unary_union(link_polygons(q, LIMITS, ORIGIN_FRAME))


def test_envelope_module_imports_nothing_from_layer_b() -> None:
    """The signature is the enforcement; this is the test that keeps it one."""
    source = pathlib.Path(reg.envelope.__file__).read_text()
    forbidden_modules = {"reg.world", "reg.scenarios"}
    forbidden_names = {"World", "Room", "Obstacle", "StateFrame"}

    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom):
            assert node.module not in forbidden_modules, (
                f"reg.envelope imports from {node.module} at line {node.lineno}. "
                "The envelope is Layer A: if it can see the world, the "
                "sufficiency argument in Claim 3 does not hold and what is left "
                "is a visualisation."
            )
            for alias in node.names:
                assert alias.name not in forbidden_names, (
                    f"reg.envelope imports {alias.name} at line {node.lineno}. "
                    "Layer B may not enter the envelope by any door."
                )
        elif isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name not in forbidden_modules, (
                    f"reg.envelope imports {alias.name} at line {node.lineno}."
                )


def test_envelope_namespace_holds_no_layer_b_type() -> None:
    """Belt to the source scan's braces: nothing Layer B ended up bound here."""
    leaked = [
        name
        for name, value in vars(reg.envelope).items()
        if isinstance(value, type) and value.__name__ in {"World", "Room", "Obstacle", "StateFrame"}
    ]
    assert not leaked, f"Layer B types bound in reg.envelope: {leaked}"


def test_compute_envelope_refuses_a_stateframe() -> None:
    """The negative test for the boundary: a mixed-layer frame is not narrowed."""
    frame = StateFrame(
        t=0.0,
        q=np.array([0.2, 0.4]),
        qd=np.array([0.0, 0.0]),
        human_pos=np.array([1.0, 0.5]),
        human_vel=np.array([0.0, 0.0]),
        base_vel=None,
        base_pose=None,
        objects=(Obstacle("obs_0", "box", 1.0, 1.0, 0.2),),
    )
    with pytest.raises(TypeError, match="ProprioState"):
        compute_envelope(frame, LIMITS, n_samples=N)  # type: ignore[arg-type]


def test_returns_a_single_polygon() -> None:
    poly = compute_envelope(MOVING, LIMITS, n_samples=N)
    assert isinstance(poly, Polygon)
    assert poly.is_valid and not poly.is_empty


def test_stationary_envelope_contains_the_current_body() -> None:
    """A robot at rest can always be where it already is."""
    poly = compute_envelope(STATIONARY, LIMITS, n_samples=N)
    now = body(STATIONARY)
    assert now.difference(poly).area == pytest.approx(0.0, abs=1e-12)
    # And it is more than the current pose: a robot at rest can still accelerate.
    assert envelope_area(poly) > now.area


def test_moving_envelope_contains_the_current_body_too() -> None:
    """Not only at rest — t=0 is on every sampled trajectory."""
    poly = compute_envelope(MOVING, LIMITS, n_samples=N)
    assert body(MOVING).difference(poly).area == pytest.approx(0.0, abs=1e-12)


def test_corner_controls_are_included() -> None:
    """Every combination of ±qdd_max must actually be in the sample."""
    horizon = 4 * SUBSTEP_DT
    poly = compute_envelope(MOVING, LIMITS, horizon=horizon, n_samples=N_CORNERS)

    qdd_max = np.asarray(LIMITS.qdd_max, dtype=float)
    for sx in (-1.0, 1.0):
        for sy in (-1.0, 1.0):
            u = np.array([sx, sy]) * qdd_max
            q_end = MOVING.q + MOVING.qd * horizon + 0.5 * u * horizon**2
            assert np.all(np.abs(MOVING.qd + u * horizon) <= LIMITS.qd_max)
            assert np.all(q_end >= LIMITS.q_min) and np.all(q_end <= LIMITS.q_max)
            outside = body(q_end).difference(poly).area
            assert outside == pytest.approx(0.0, abs=1e-12), (
                f"the body reached by the corner control {u.tolist()} is not in "
                "the envelope, so that corner was never sampled"
            )


def test_area_is_monotone_in_the_horizon() -> None:
    """More time cannot mean less reachable region."""
    areas = [
        envelope_area(compute_envelope(MOVING, LIMITS, horizon=h, n_samples=N))
        for h in (0.05, 0.1, 0.13, 0.2, 0.4)
    ]
    for shorter, longer in zip(areas, areas[1:]):
        assert longer >= shorter - 1e-12, (
            f"a longer horizon gave a smaller envelope ({longer} < {shorter}). "
            "The reachable set of a superset of trajectories cannot be smaller."
        )
    assert areas[-1] > areas[0], "the envelope did not grow with the horizon at all"


def test_more_samples_never_shrinks_the_envelope() -> None:
    """The negative test for the union: an inner approximation must not shrink."""
    counts = [N_CORNERS, 8, 16, 32, 64]
    areas = [envelope_area(compute_envelope(MOVING, LIMITS, n_samples=c)) for c in counts]
    for (c_lo, a_lo), (c_hi, a_hi) in zip(zip(counts, areas), zip(counts[1:], areas[1:])):
        assert a_hi >= a_lo - 1e-12, (
            f"n_samples={c_hi} gave a smaller envelope than n_samples={c_lo} "
            f"({a_hi} < {a_lo})"
        )
    assert areas[-1] > areas[0], "more samples covered nothing new at all"


def test_same_seed_same_bytes() -> None:
    a = compute_envelope(MOVING, LIMITS, n_samples=N, seed=7)
    b = compute_envelope(MOVING, LIMITS, n_samples=N, seed=7)
    assert envelope_hash(a) == envelope_hash(b)
    assert envelope_area(a) == envelope_area(b)


def test_a_different_seed_draws_different_interior_controls() -> None:
    """Determinism is not constancy: the seed has to actually do something."""
    a = compute_envelope(MOVING, LIMITS, n_samples=64, seed=0)
    b = compute_envelope(MOVING, LIMITS, n_samples=64, seed=1)
    assert envelope_hash(a) != envelope_hash(b)


def test_hash_is_stable_in_a_fresh_process() -> None:
    """Same seed, same bytes — across runs, which is the claim that matters."""
    script = textwrap.dedent(
        """
        import numpy as np
        from reg.envelope import compute_envelope, envelope_hash
        from reg.types import Limits, LimitSource, ProprioState

        limits = Limits(
            q_min=np.array([-np.pi, -2.6]),
            q_max=np.array([np.pi, 2.6]),
            qd_max=np.array([2.0, 2.5]),
            qdd_max=np.array([8.0, 10.0]),
            link_lengths=np.array([0.5, 0.4]),
            source=LimitSource.PROPRIOCEPTIVE,
            link_radius=0.05,
            base_v_max=0.0,
            base_a_max=0.0,
            base_omega_max=0.0,
            base_alpha_max=0.0,
        )
        state = ProprioState(
            t=0.0, q=np.array([0.2, 0.4]), qd=np.array([0.5, -0.3]), base_vel=None
        )
        print(envelope_hash(compute_envelope(state, limits, n_samples=16, seed=7)))
        """
    )
    out = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=True
    )
    here = envelope_hash(compute_envelope(MOVING, LIMITS, n_samples=16, seed=7))
    assert out.stdout.strip() == here


def test_hash_ignores_representation_but_not_geometry() -> None:
    """What the digest is for: material change, and only material change."""
    square = Polygon([(0, 0), (1, 0), (1, 1), (0, 1)])
    # Same region, different ring start vertex and winding order.
    same = Polygon([(1, 1), (1, 0), (0, 0), (0, 1)])
    assert envelope_hash(square) == envelope_hash(same)

    moved = Polygon([(0, 0), (1.5, 0), (1.5, 1), (0, 1)])
    assert envelope_hash(square) != envelope_hash(moved)

    jitter = 10.0 ** -(HASH_COORD_PRECISION + 3)
    nudged = Polygon([(0, 0), (1 + jitter, 0), (1 + jitter, 1), (0, 1)])
    assert envelope_hash(square) == envelope_hash(nudged)


def test_horizon_changes_the_hash() -> None:
    a = compute_envelope(MOVING, LIMITS, horizon=0.1, n_samples=N)
    b = compute_envelope(MOVING, LIMITS, horizon=0.2, n_samples=N)
    assert envelope_hash(a) != envelope_hash(b)


def test_seed_none_is_refused() -> None:
    """`None` is not a seed. It is OS entropy wearing the word 'default'."""
    with pytest.raises(TypeError, match="seed"):
        compute_envelope(MOVING, LIMITS, n_samples=N, seed=None)  # type: ignore[arg-type]


@pytest.mark.parametrize("horizon", [0.0, -0.1, float("nan"), float("inf")])
def test_a_horizon_that_is_not_a_duration_is_refused(horizon: float) -> None:
    with pytest.raises(ValueError, match="horizon"):
        compute_envelope(MOVING, LIMITS, horizon=horizon, n_samples=N)


@pytest.mark.parametrize("substep_dt", [0.0, -0.02, float("nan")])
def test_a_substep_that_is_not_a_duration_is_refused(substep_dt: float) -> None:
    with pytest.raises(ValueError, match="substep_dt"):
        compute_envelope(MOVING, LIMITS, n_samples=N, substep_dt=substep_dt)


def test_too_few_samples_to_hold_the_corners_is_refused() -> None:
    """Silently dropping corner controls would shrink the envelope invisibly."""
    with pytest.raises(ValueError, match="corner"):
        compute_envelope(MOVING, LIMITS, n_samples=N_CORNERS - 1)


def test_a_state_outside_its_own_limits_is_refused() -> None:
    """Clamping the current pose would produce an envelope missing the robot."""
    beyond_q = ProprioState(t=0.0, q=np.array([0.2, 3.0]), qd=np.array([0.0, 0.0]), base_vel=None)
    with pytest.raises(ValueError, match="state.q is outside limits"):
        compute_envelope(beyond_q, LIMITS, n_samples=N)

    beyond_qd = ProprioState(t=0.0, q=np.array([0.2, 0.4]), qd=np.array([9.0, 0.0]), base_vel=None)
    with pytest.raises(ValueError, match="state.qd exceeds"):
        compute_envelope(beyond_qd, LIMITS, n_samples=N)


@pytest.mark.parametrize(
    "qdd_max", [np.array([-1.0, 10.0]), np.array([np.nan, 10.0])]
)
def test_an_unusable_acceleration_bound_is_refused(qdd_max: np.ndarray) -> None:
    """The whole envelope derives from this bound; a bad one is not absorbable."""
    limits = Limits(
        q_min=LIMITS.q_min,
        q_max=LIMITS.q_max,
        qd_max=LIMITS.qd_max,
        qdd_max=qdd_max,
        link_lengths=LIMITS.link_lengths,
        source=LimitSource.PROPRIOCEPTIVE,
        link_radius=LIMITS.link_radius,
        base_v_max=0.0,
        base_a_max=0.0,
        base_omega_max=0.0,
        base_alpha_max=0.0,
    )
    with pytest.raises(ValueError, match="qdd_max"):
        compute_envelope(MOVING, limits, n_samples=N)


def test_area_and_hash_refuse_an_empty_geometry() -> None:
    """could-not-evaluate must not resolve to 'zero area' or 'nothing changed'."""
    empty = Polygon()
    with pytest.raises(ValueError, match="empty"):
        envelope_area(empty)
    with pytest.raises(ValueError, match="empty"):
        envelope_hash(empty)


def test_area_and_hash_refuse_an_invalid_geometry() -> None:
    bowtie = Polygon([(0, 0), (1, 1), (1, 0), (0, 1)])
    assert not bowtie.is_valid
    with pytest.raises(ValueError, match="invalid"):
        envelope_area(bowtie)
    with pytest.raises(ValueError, match="invalid"):
        envelope_hash(bowtie)


def test_area_and_hash_refuse_something_that_is_not_a_geometry() -> None:
    with pytest.raises(TypeError):
        envelope_area(0.25)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        envelope_hash("a polygon, honest")  # type: ignore[arg-type]


def test_area_of_a_known_region_is_its_area() -> None:
    """One anchor against the unit, so a metres/millimetres slip would show."""
    assert envelope_area(Polygon([(0, 0), (2, 0), (2, 3), (0, 3)])) == pytest.approx(6.0)


QD_MAX = np.asarray(LIMITS.qd_max, dtype=float)
QDD_MAX = np.asarray(LIMITS.qdd_max, dtype=float)

SOUNDNESS_STATES = (
    ProprioState(t=0.0, q=np.array([0.0, 0.0]), qd=np.array([0.0, 0.0]), base_vel=None),
    ProprioState(t=0.0, q=np.array([0.0, 2.6]), qd=np.array([0.0, 0.0]), base_vel=None),
    ProprioState(t=0.0, q=np.array([0.2, 0.4]), qd=np.array([2.0, -2.5]), base_vel=None),
    ProprioState(t=0.0, q=np.array([-2.5, 1.0]), qd=np.array([-2.0, 2.5]), base_vel=None),
    ProprioState(t=0.0, q=np.array([1.5, -1.5]), qd=np.array([1.0, 1.2]), base_vel=None),
)


MOBILE_LIMITS = dataclasses.replace(
    LIMITS,
    base_v_max=0.8,
    base_a_max=1.5,
    base_omega_max=1.2,
    base_alpha_max=2.5,
)


def _mobile(state: ProprioState, vx: float, vy: float, omega: float) -> ProprioState:
    """The same joint state on a base that is moving. Body frame, m/s and rad/s."""
    return dataclasses.replace(
        state,
        base_vel=BaseVelocity(
            vx=vx, vy=vy, omega=omega, source=VelocitySource.PROPRIOCEPTIVE
        ),
    )


def _swept_body(
    state: ProprioState,
    control,
    horizon: float,
    limits: Limits = LIMITS,
    base_control=None,
) -> Polygon:
    """The body swept by one control law, integrated exactly as the model is."""
    qd_max = np.asarray(limits.qd_max, dtype=float)
    q = np.asarray(state.q, dtype=float).copy()
    qd = np.asarray(state.qd, dtype=float).copy()

    x, y, theta = 0.0, 0.0, 0.0
    if base_control is None:
        vx = vy = omega = 0.0
    else:
        assert state.base_vel is not None, (
            "driving the base in a test whose state records no base velocity "
            "would assert containment for a trajectory the bound is not "
            "computed over"
        )
        vx, vy, omega = (
            state.base_vel.vx,
            state.base_vel.vy,
            state.base_vel.omega,
        )

    def frame() -> BaseFrame:
        return BaseFrame(x=x, y=y, theta=theta)

    polygons = list(link_polygons(q, limits, frame()))
    t = 0.0
    dt = SUBSTEP_DT
    while t < horizon - 1e-12:
        step = min(dt, horizon - t)
        u = control(t)
        q = q + np.clip(qd + 0.5 * u * step, -qd_max, qd_max) * step
        qd = np.clip(qd + u * step, -qd_max, qd_max)
        q = np.clip(q, limits.q_min, limits.q_max)

        if base_control is not None:
            ax, ay, alpha = base_control(t)
            omega_mid = float(
                np.clip(omega + 0.5 * alpha * step, -limits.base_omega_max, limits.base_omega_max)
            )
            theta += omega_mid * step
            omega = float(
                np.clip(omega + alpha * step, -limits.base_omega_max, limits.base_omega_max)
            )
            mid_x, mid_y = vx + 0.5 * ax * step, vy + 0.5 * ay * step
            mid_x, mid_y = _clip_norm(mid_x, mid_y, limits.base_v_max)
            x += (mid_x * math.cos(theta) - mid_y * math.sin(theta)) * step
            y += (mid_x * math.sin(theta) + mid_y * math.cos(theta)) * step
            vx, vy = _clip_norm(vx + ax * step, vy + ay * step, limits.base_v_max)

        polygons.extend(link_polygons(q, limits, frame()))
        t += step
    return unary_union(polygons)


def _clip_norm(x: float, y: float, cap: float) -> tuple[float, float]:
    """`(x, y)` scaled down to length `cap` if it is longer. Direction preserved."""
    norm = math.hypot(x, y)
    if norm <= cap or norm == 0.0:
        return float(x), float(y)
    return float(x) * cap / norm, float(y) * cap / norm


def _bang_bang_base_controls(seed: int, n: int, limits: Limits = MOBILE_LIMITS):
    """Saturated base accelerations with a fixed direction and a yaw sign."""
    rng = np.random.default_rng(seed)
    for _ in range(n):
        heading = float(rng.uniform(0.0, 2.0 * math.pi))
        sign = float(rng.choice((-1.0, 1.0)))
        ax = limits.base_a_max * math.cos(heading)
        ay = limits.base_a_max * math.sin(heading)
        alpha = sign * limits.base_alpha_max

        def base_control(t: float, ax=ax, ay=ay, alpha=alpha):
            return ax, ay, alpha

        yield base_control


def _bang_bang_controls(horizon: float, seed: int, n: int):
    """Controls saturated at `±qdd_max` throughout, with switching times drawn."""
    rng = np.random.default_rng(seed)
    for _ in range(n):
        n_switch = int(rng.integers(0, 4))
        times = np.sort(rng.uniform(0.0, horizon, size=n_switch))
        signs = rng.choice((-1.0, 1.0), size=(n_switch + 1, QDD_MAX.shape[0]))

        def control(t: float, times=times, signs=signs) -> np.ndarray:
            return signs[int(np.searchsorted(times, t, side="right"))] * QDD_MAX

        yield control


@pytest.mark.parametrize("horizon", (0.05, 0.2, 0.5))
def test_no_bang_bang_trajectory_escapes_the_outer_envelope(horizon: float) -> None:
    """**The criterion that matters.** Everything else in this section is plumbing."""
    for seed, state in enumerate(SOUNDNESS_STATES):
        outer = outer_envelope(state, LIMITS, horizon, ORIGIN_FRAME)
        for control in _bang_bang_controls(horizon, seed=seed, n=12):
            escape = _swept_body(state, control, horizon).difference(outer)
            assert escape.is_empty, (
                f"q={state.q}, qd={state.qd}, horizon={horizon}: a bang-bang "
                f"trajectory left {escape.area:.3e} m^2 of body outside the "
                "outer envelope. The bound is not conservative, so every "
                "overclaim verdict built on it is an accusation about a "
                "declaration the robot could have kept."
            )


@pytest.mark.parametrize("horizon", (0.05, 0.2, 0.5))
def test_no_bang_bang_trajectory_escapes_the_outer_envelope_with_a_driven_base(
    horizon: float,
) -> None:
    """The same criterion for a robot that drives (issue #163)."""
    starts = ((0.0, 0.0, 0.0), (0.8, 0.0, 1.2), (-0.4, 0.3, -0.5), (0.0, 0.0, 1.2))
    for seed, state in enumerate(SOUNDNESS_STATES):
        for vx, vy, omega in starts:
            mobile = _mobile(state, vx, vy, omega)
            outer = outer_envelope(mobile, MOBILE_LIMITS, horizon, ORIGIN_FRAME)
            joint_controls = list(_bang_bang_controls(horizon, seed=seed, n=6))
            base_controls = list(_bang_bang_base_controls(seed=seed, n=6))
            for control, base_control in zip(joint_controls, base_controls):
                swept = _swept_body(
                    mobile, control, horizon, MOBILE_LIMITS, base_control
                )
                escape = swept.difference(outer)
                assert escape.is_empty, (
                    f"q={state.q}, qd={state.qd}, base_vel=({vx}, {vy}, "
                    f"{omega}), horizon={horizon}: a bang-bang trajectory left "
                    f"{escape.area:.3e} m^2 of body outside the outer envelope "
                    "of a driven base. The Minkowski sum does not cover the "
                    "vehicle, so the bound is not an outer bound at all."
                )


def test_a_shrunk_outer_bound_does_not_survive_the_soundness_test() -> None:
    """The negative. A test that only ever passes proves nothing about the bound."""
    horizon = 0.2
    state = SOUNDNESS_STATES[2]
    shrunk = outer_envelope(state, LIMITS, horizon, ORIGIN_FRAME).buffer(-0.001)
    escaped = any(
        not _swept_body(state, control, horizon).difference(shrunk).is_empty
        for control in _bang_bang_controls(horizon, seed=0, n=12)
    )
    assert escaped, (
        "no trajectory escaped a bound that had been eroded by a millimetre, so "
        "the soundness test above cannot distinguish an outer bound from a "
        "region that merely looks like one."
    )


def test_an_outer_bound_that_forgot_the_base_does_not_survive_the_mobile_test() -> None:
    """The negative for the mobile half, and it is the one that would have shipped."""
    horizon = 0.2
    state = _mobile(SOUNDNESS_STATES[2], 0.8, 0.0, 0.0)
    arm_only = outer_envelope(SOUNDNESS_STATES[2], LIMITS, horizon, ORIGIN_FRAME)
    escaped = any(
        not _swept_body(state, control, horizon, MOBILE_LIMITS, base_control)
        .difference(arm_only)
        .is_empty
        for control, base_control in zip(
            _bang_bang_controls(horizon, seed=0, n=6),
            _bang_bang_base_controls(seed=0, n=6),
        )
    )
    assert escaped, (
        "a driven base escaped no part of the arm-only outer bound, so the "
        "mobile soundness test cannot tell a construction that reads the base "
        "bounds from one that ignores them."
    )


def test_the_sampled_envelope_is_inside_the_outer_one() -> None:
    """The two-sided bracket: inner ⊆ true reachable set ⊆ outer."""
    for state in SOUNDNESS_STATES:
        inner = compute_envelope(state, LIMITS, horizon=0.2, n_samples=N, seed=0)
        outer = outer_envelope(state, LIMITS, 0.2, ORIGIN_FRAME)
        assert inner.difference(outer).is_empty, (
            f"q={state.q}: the sampled envelope reaches outside the outer bound, "
            "so one of the two is wrong about the same robot."
        )
        assert envelope_area(inner) <= envelope_area(outer)


def test_the_outer_envelope_never_exceeds_the_workspace_disc() -> None:
    """It is floored by the bound it tightens, so it can never be the worse one."""
    disc = float(np.sum(LIMITS.link_lengths) + LIMITS.link_radius)
    for state in SOUNDNESS_STATES:
        for horizon in (0.05, 0.5, 5.0):
            radius = outer_radius(
                outer_envelope(state, LIMITS, horizon, ORIGIN_FRAME), ORIGIN_FRAME
            )
            assert radius <= disc * 1.001, (
                f"q={state.q}, horizon={horizon}: the outer envelope reaches "
                f"{radius} m, past the {disc} m workspace disc. Tightening a "
                "bound must not be able to loosen it."
            )


def test_a_folded_arm_is_bounded_well_inside_the_workspace_disc() -> None:
    """The whole point: the bound has the state and the horizon in it."""
    disc = float(np.sum(LIMITS.link_lengths) + LIMITS.link_radius)
    folded = ProprioState(t=0.0, q=np.array([0.0, 2.6]), qd=np.array([0.0, 0.0]), base_vel=None)
    radius = outer_radius(outer_envelope(folded, LIMITS, 0.5, ORIGIN_FRAME), ORIGIN_FRAME)
    assert radius < 0.8 * disc, (
        f"a folded arm at rest is bounded at {radius} m against a {disc} m "
        "workspace disc; if these are close the tightening buys nothing."
    )


def test_the_outer_envelope_is_monotone_in_the_horizon() -> None:
    """More time cannot mean less reach. A shrinking bound is losing geometry."""
    for state in SOUNDNESS_STATES:
        regions = [
            outer_envelope(state, LIMITS, h, ORIGIN_FRAME)
            for h in (0.05, 0.1, 0.2, 0.4, 0.5)
        ]
        areas = [envelope_area(region) for region in regions]
        radii = [outer_radius(region, ORIGIN_FRAME) for region in regions]
        assert areas == sorted(areas), f"q={state.q}: areas {areas} are not monotone"
        assert radii == sorted(radii), f"q={state.q}: radii {radii} are not monotone"


def test_the_outer_envelope_is_deterministic_and_unseeded() -> None:
    """No sampling, so nothing to seed — and the same inputs give the same bytes."""
    state = SOUNDNESS_STATES[0]
    first = outer_envelope(state, LIMITS, 0.2, ORIGIN_FRAME)
    second = outer_envelope(state, LIMITS, 0.2, ORIGIN_FRAME)
    assert envelope_hash(first) == envelope_hash(second)


def test_the_reachable_joint_box_contains_every_trajectory_it_bounds() -> None:
    """Step 1 of the construction, checked on its own."""
    horizon = 0.2
    for state in SOUNDNESS_STATES:
        lo, hi = reachable_joint_box(state, LIMITS, horizon)
        for control in _bang_bang_controls(horizon, seed=0, n=8):
            q = np.asarray(state.q, dtype=float).copy()
            qd = np.asarray(state.qd, dtype=float).copy()
            t = 0.0
            while t < horizon - 1e-12:
                step = min(SUBSTEP_DT, horizon - t)
                u = control(t)
                q = q + np.clip(qd + 0.5 * u * step, -QD_MAX, QD_MAX) * step
                qd = np.clip(qd + u * step, -QD_MAX, QD_MAX)
                q = np.clip(q, LIMITS.q_min, LIMITS.q_max)
                assert np.all(q >= lo - 1e-12) and np.all(q <= hi + 1e-12), (
                    f"q={q} left the reachable joint box [{lo}, {hi}] at t={t}."
                )
                t += step


def test_outer_envelope_refuses_a_stateframe() -> None:
    """The Layer A boundary holds for the outer set exactly as for the inner one."""
    frame = StateFrame(
        t=0.0,
        q=np.array([0.2, 0.4]),
        qd=np.array([0.0, 0.0]),
        human_pos=np.array([1.0, 1.0]),
        human_vel=np.array([0.0, 0.0]),
        base_vel=None,
        base_pose=None,
        objects=(Obstacle(entity_id="e", kind="crate", cx=1.0, cy=1.0, radius=0.2),),
    )
    with pytest.raises(TypeError, match="ProprioState"):
        outer_envelope(frame, LIMITS, 0.2, ORIGIN_FRAME)  # type: ignore[arg-type]


@pytest.mark.parametrize("horizon", (0.0, -0.1, float("nan"), float("inf")))
def test_an_outer_horizon_that_is_not_a_duration_is_refused(horizon: float) -> None:
    with pytest.raises(ValueError):
        outer_envelope(STATIONARY, LIMITS, horizon, ORIGIN_FRAME)


def test_an_outer_horizon_that_is_none_is_refused() -> None:
    """No default, and `None` is not one either: the bound is a function of it."""
    with pytest.raises(TypeError):
        outer_envelope(STATIONARY, LIMITS, None, ORIGIN_FRAME)  # type: ignore[arg-type]


def test_a_state_outside_its_own_limits_is_refused_by_the_outer_set() -> None:
    """The displacement bound assumes `|qd| <= qd_max`; without it, it is too small."""
    too_fast = ProprioState(t=0.0, q=np.array([0.2, 0.4]), qd=np.array([9.0, 0.0]), base_vel=None)
    with pytest.raises(ValueError, match="qd_max"):
        outer_envelope(too_fast, LIMITS, 0.2, ORIGIN_FRAME)
    with pytest.raises(ValueError, match="qd_max"):
        reachable_joint_box(too_fast, LIMITS, 0.2)


def test_an_ancestor_grid_too_large_to_evaluate_is_refused() -> None:
    """A resource guard that refuses rather than silently sampling coarser."""
    many = 8
    long_arm = Limits(
        q_min=np.full(many, -np.pi),
        q_max=np.full(many, np.pi),
        qd_max=np.full(many, 3.0),
        qdd_max=np.full(many, 10.0),
        link_lengths=np.full(many, 0.5),
        source=LimitSource.PROPRIOCEPTIVE,
        link_radius=0.05,
        base_v_max=0.0,
        base_a_max=0.0,
        base_omega_max=0.0,
        base_alpha_max=0.0,
    )
    state = ProprioState(t=0.0, q=np.zeros(many), qd=np.zeros(many), base_vel=None)
    with pytest.raises(ValueError, match=str(reg.envelope.MAX_OUTER_GRID_CONFIGS)):
        outer_envelope(state, long_arm, 0.5, ORIGIN_FRAME)


def test_outer_radius_refuses_what_it_cannot_measure() -> None:
    with pytest.raises(ValueError, match="empty"):
        outer_radius(Polygon(), ORIGIN_FRAME)
    with pytest.raises(TypeError):
        outer_radius(0.95, ORIGIN_FRAME)  # type: ignore[arg-type]


def test_outer_radius_is_the_furthest_vertex() -> None:
    """Exact for a polygon: the maximum of a convex function is at a vertex."""
    square = Polygon([(0, 0), (3, 0), (3, 4), (0, 4)])
    assert outer_radius(square, ORIGIN_FRAME) == pytest.approx(5.0)


from reg.world import LIMITS as DEMO_LIMITS  # noqa: E402


BIT_IDENTITY_CAPTURE_PLATFORM = ("x86_64", "Linux")


class BitIdentityNotEvaluated(UserWarning):
    """A could-not-evaluate that has to be heard."""


def bit_identity_could_not_evaluate(
    here: tuple[str, str],
    capture: tuple[str, str] = BIT_IDENTITY_CAPTURE_PLATFORM,
) -> str | None:
    """`None` if `here` may evaluate the table; the reason it cannot otherwise."""
    if here == capture:
        return None
    return (
        "COULD-NOT-EVALUATE: the outer-envelope bit-identity table was "
        f"captured on {capture[0]}/{capture[1]} and this is {here[0]}/"
        f"{here[1]}. The last bits of a GEOS area and of `sin`/`cos` are the "
        "platform's, not IEEE-754's, so bit-identity is claimed on the capture "
        "platform and is not claimed across architectures. The table is "
        "neither confirmed nor contradicted here — this is not a pass. Run it "
        f"on {capture[0]}/{capture[1]}, as CI does, to evaluate it. See "
        "docs/limitations.md §1."
    )


def require_the_capture_platform() -> None:
    """Guard for the table's tests only. **Never for their negatives.**"""
    reason = bit_identity_could_not_evaluate(
        (platform.machine(), platform.system())
    )
    if reason is None:
        return
    warnings.warn(BitIdentityNotEvaluated(reason), stacklevel=2)
    pytest.skip(reason)


DEMO_WORLD_OUTER_BEFORE = (
    (
        ("0x0.0p+0", "0x0.0p+0"),
        ("0x0.0p+0", "0x0.0p+0"),
        "0x1.999999999999ap-3",
        "0x1.e66fc6d6a26bcp-1",
        "0x1.4ba3994a903fbp-2",
    ),
    (
        ("0x1.999999999999ap-3", "0x1.999999999999ap-2"),
        ("0x1.0000000000000p-1", "-0x1.3333333333333p-2"),
        "0x1.999999999999ap-3",
        "0x1.e66fc6d6a26bcp-1",
        "0x1.b8725f7bff37fp-2",
    ),
    (
        ("0x1.999999999999ap-3", "0x1.999999999999ap-2"),
        ("0x0.0p+0", "0x0.0p+0"),
        "0x1.0000000000000p-1",
        "0x1.e66fc6d6a26bcp-1",
        "0x1.05d1db54c7681p+0",
    ),
    (
        ("-0x1.3333333333333p+1", "0x1.4cccccccccccdp+1"),
        ("-0x1.0000000000000p+0", "0x1.999999999999ap-1"),
        "0x1.3333333333333p-2",
        "0x1.277305423816ep-1",
        "0x1.866ba2e8e9b6bp-2",
    ),
    (
        ("0x1.921fb54442d18p+0", "-0x1.3333333333333p+0"),
        ("0x1.0000000000000p+1", "0x1.4000000000000p+1"),
        "0x1.999999999999ap-2",
        "0x1.e66fc6d6a26bcp-1",
        "0x1.10413935edf3fp+0",
    ),
)


def _state_from_hex(q_hex: tuple[str, str], qd_hex: tuple[str, str]) -> ProprioState:
    return ProprioState(
        t=0.0,
        q=np.array([float.fromhex(v) for v in q_hex]),
        qd=np.array([float.fromhex(v) for v in qd_hex]),
        base_vel=None,
    )


@pytest.mark.parametrize(
    "q_hex,qd_hex,horizon_hex,radius_hex,area_hex", DEMO_WORLD_OUTER_BEFORE
)
def test_the_outer_set_at_the_origin_is_bit_identical_to_before_the_base_moved(
    q_hex: tuple[str, str],
    qd_hex: tuple[str, str],
    horizon_hex: str,
    radius_hex: str,
    area_hex: str,
) -> None:
    """No published figure moves, checked at the source of the ones that could."""
    require_the_capture_platform()

    state = _state_from_hex(q_hex, qd_hex)
    region = outer_envelope(
        state, DEMO_LIMITS, float.fromhex(horizon_hex), ORIGIN_FRAME
    )

    for got, expected_hex, name in (
        (outer_radius(region, ORIGIN_FRAME), radius_hex, "outer_radius"),
        (region.area, area_hex, "area"),
    ):
        expected = float.fromhex(expected_hex)
        assert got.hex() == expected.hex(), (
            f"{name} moved: got {got!r} ({got.hex()}), the commit before the "
            f"base became an argument gave {expected!r} ({expected_hex}). This "
            f"ran on {BIT_IDENTITY_CAPTURE_PLATFORM[0]}/"
            f"{BIT_IDENTITY_CAPTURE_PLATFORM[1]}, the platform the table was "
            "captured on, so this is the geometry moving and not a difference "
            "between architectures."
        )


def test_a_base_a_millimetre_away_moves_the_outer_set_by_exactly_that_much() -> None:
    """**THE NEGATIVE for the table above**, and the point of issue #162."""
    from shapely.affinity import translate

    state = _state_from_hex(*DEMO_WORLD_OUTER_BEFORE[1][:2])
    at_origin = outer_envelope(state, DEMO_LIMITS, 0.2, ORIGIN_FRAME)
    moved = outer_envelope(
        state, DEMO_LIMITS, 0.2, BaseFrame(x=0.001, y=0.0, theta=0.0)
    )

    assert at_origin.symmetric_difference(moved).area > 1e-6, (
        "a base a millimetre away returned the same region, so `base` is "
        "accepted and ignored and this change is a rename."
    )
    assert at_origin.symmetric_difference(
        translate(moved, xoff=-0.001)
    ).area < 1e-12, (
        "the region moved, but not by the millimetre it was given — so some "
        "term of the construction is still measured from the origin."
    )


def test_the_radius_is_measured_from_the_base_it_is_given() -> None:
    """The same negative for `outer_radius`, which has its own origin to lose."""
    square = Polygon([(0, 0), (3, 0), (3, 4), (0, 4)])
    # (-0.0006, -0.0008) is 1 mm from the origin, directly away from (3, 4).
    assert outer_radius(
        square, BaseFrame(x=-0.0006, y=-0.0008, theta=0.0)
    ) == pytest.approx(5.001, abs=1e-12)

    state = _state_from_hex(*DEMO_WORLD_OUTER_BEFORE[1][:2])
    base = BaseFrame(x=0.001, y=0.0, theta=0.0)
    at_origin = outer_envelope(state, DEMO_LIMITS, 0.2, ORIGIN_FRAME)
    moved = outer_envelope(state, DEMO_LIMITS, 0.2, base)

    assert outer_radius(moved, base) == pytest.approx(
        outer_radius(at_origin, ORIGIN_FRAME), abs=1e-12
    )
    assert outer_radius(moved, ORIGIN_FRAME) != pytest.approx(
        outer_radius(at_origin, ORIGIN_FRAME), abs=1e-6
    )


def test_the_moved_base_negative_is_not_gated_by_the_platform_guard() -> None:
    """**THE NEGATIVE FOR THE GUARD.** Could-not-evaluate must not swallow it."""
    for negative in (
        test_a_base_a_millimetre_away_moves_the_outer_set_by_exactly_that_much,
        test_the_radius_is_measured_from_the_base_it_is_given,
    ):
        assert require_the_capture_platform.__name__ not in inspect.getsource(
            negative
        ), (
            f"{negative.__name__} now calls the platform guard, so a real "
            "divergence reports could-not-evaluate off the capture platform."
        )

    base = BaseFrame(x=0.001, y=0.0, theta=0.0)
    for q_hex, qd_hex, horizon_hex, radius_hex, _area_hex in DEMO_WORLD_OUTER_BEFORE:
        region = outer_envelope(
            _state_from_hex(q_hex, qd_hex),
            DEMO_LIMITS,
            float.fromhex(horizon_hex),
            base,
        )
        got = outer_radius(region, ORIGIN_FRAME)
        expected = float.fromhex(radius_hex)

        assert got.hex() != expected.hex()
        assert abs(got - expected) > 1e9 * math.ulp(expected), (
            f"a base 1 mm away moved outer_radius from {expected!r} to {got!r},"
            " a gap within the range a platform's libm or GEOS build could "
            "account for. This negative would then be indistinguishable from "
            "the noise the guard hides."
        )


def test_the_platform_guard_reports_could_not_evaluate_off_the_capture_platform() -> (
    None
):
    """The reason has to say enough to act on: which platform, and what is not claimed."""
    reason = bit_identity_could_not_evaluate(("arm64", "Darwin"))

    assert reason is not None
    assert "COULD-NOT-EVALUATE" in reason
    assert "arm64/Darwin" in reason, "the reason does not name where it ran"
    assert "x86_64/Linux" in reason, "the reason does not name the capture platform"
    assert "not claimed across architectures" in reason
    assert "not a pass" in reason


def test_the_platform_guard_evaluates_the_table_on_the_capture_platform() -> None:
    """**The other half of the negative**: the guard must not skip everywhere."""
    assert bit_identity_could_not_evaluate(BIT_IDENTITY_CAPTURE_PLATFORM) is None
    assert bit_identity_could_not_evaluate(("x86_64", "Windows")) is not None
    assert bit_identity_could_not_evaluate(("aarch64", "Linux")) is not None


def test_the_guard_warns_and_skips_rather_than_passing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The verdict is delivered, not just computed — and it is not silence."""
    monkeypatch.setattr(platform, "machine", lambda: "arm64")
    monkeypatch.setattr(platform, "system", lambda: "Darwin")

    with pytest.warns(BitIdentityNotEvaluated, match="COULD-NOT-EVALUATE"):
        with pytest.raises(pytest.skip.Exception, match="COULD-NOT-EVALUATE"):
            require_the_capture_platform()


@pytest.mark.parametrize(
    "base",
    [
        BaseFrame(x=0.6, y=0.3, theta=0.5),
        BaseFrame(x=0.4, y=-0.2, theta=-0.3),
        BaseFrame(x=-0.7, y=0.9, theta=2.4),
    ],
)
def test_the_outer_set_still_contains_the_body_at_a_base_away_from_the_origin(
    base: BaseFrame,
) -> None:
    """**THE NEGATIVE FOR THE DANGEROUS CASE** — the disc is a subtraction."""
    state = _state_from_hex(*DEMO_WORLD_OUTER_BEFORE[1][:2])
    region = outer_envelope(state, DEMO_LIMITS, 0.2, base)
    body = unary_union(link_polygons(state.q, DEMO_LIMITS, base))

    escape = body.difference(region)
    assert escape.is_empty, (
        f"{base}: {escape.area:.4e} m^2 of the arm's own body lies outside the "
        "outer set computed for that frame. Something in the construction is "
        "still measured from the origin, and an outer bound with a piece "
        "missing clears what it should refuse."
    )
    at_origin = outer_envelope(state, DEMO_LIMITS, 0.2, ORIGIN_FRAME)
    assert region.area == pytest.approx(at_origin.area, rel=1e-5)


def test_the_outer_set_refuses_a_base_that_is_not_a_frame() -> None:
    """No default, and no duck-type either — `reg.kinematics._base_frame`'s rule."""
    for bad in ((0.0, 0.0, 0.0), [0.0, 0.0, 0.0], None, 0.0):
        with pytest.raises(TypeError, match="BaseFrame"):
            outer_envelope(STATIONARY, LIMITS, 0.2, bad)  # type: ignore[arg-type]
        with pytest.raises(TypeError, match="BaseFrame"):
            outer_radius(Polygon([(0, 0), (1, 0), (1, 1)]), bad)  # type: ignore[arg-type]


def test_the_outer_set_cannot_be_computed_without_a_base() -> None:
    """It is positional and required: omitting it is a `TypeError`, not a guess."""
    with pytest.raises(TypeError):
        outer_envelope(STATIONARY, LIMITS, 0.2)  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        outer_radius(Polygon([(0, 0), (1, 0), (1, 1)]))  # type: ignore[call-arg]


@pytest.mark.parametrize("horizon", (0.05, 0.2, 0.5, 5.0))
def test_a_base_that_cannot_move_contributes_exactly_zero(horizon: float) -> None:
    """`(0.0, 0.0)` to the bit, at every horizon and from every state."""
    for state in SOUNDNESS_STATES:
        assert base_motion_bounds(state, LIMITS, horizon) == (0.0, 0.0), (
            f"q={state.q}, horizon={horizon}: a base with all four bounds at "
            "zero contributed something to the outer set."
        )


def test_a_base_that_cannot_move_needs_no_base_velocity() -> None:
    """`base_vel=None` is fine for a bolted base and refused for a driven one."""
    state = SOUNDNESS_STATES[2]
    assert state.base_vel is None
    assert base_motion_bounds(state, LIMITS, 0.2) == (0.0, 0.0)

    with pytest.raises(ValueError, match="base_vel is None"):
        base_motion_bounds(state, MOBILE_LIMITS, 0.2)
    with pytest.raises(ValueError, match="base_vel is None"):
        outer_envelope(state, MOBILE_LIMITS, 0.2, ORIGIN_FRAME)


@pytest.mark.parametrize(
    "field,value",
    (
        ("base_v_max", 0.8),
        ("base_a_max", 1.5),
        ("base_omega_max", 1.2),
        ("base_alpha_max", 2.5),
    ),
)
def test_any_one_nonzero_base_bound_is_enough_to_require_a_base_velocity(
    field: str, value: float
) -> None:
    """Each of the four on its own, because "can the base move" is an `any`."""
    limits = dataclasses.replace(LIMITS, **{field: value})
    with pytest.raises(ValueError, match="base_vel is None"):
        base_motion_bounds(SOUNDNESS_STATES[0], limits, 0.2)


def test_a_base_velocity_outside_its_own_limits_is_refused() -> None:
    """The same refusal `_check_state_within_limits` makes for a joint."""
    state = SOUNDNESS_STATES[0]
    with pytest.raises(ValueError, match="base_v_max"):
        base_motion_bounds(_mobile(state, 0.9, 0.0, 0.0), MOBILE_LIMITS, 0.2)
    with pytest.raises(ValueError, match="base_v_max"):
        base_motion_bounds(_mobile(state, 0.6, 0.6, 0.0), MOBILE_LIMITS, 0.2)
    with pytest.raises(ValueError, match="base_omega_max"):
        base_motion_bounds(_mobile(state, 0.0, 0.0, -1.3), MOBILE_LIMITS, 0.2)
    assert base_motion_bounds(_mobile(state, 0.6, 0.5, 1.2), MOBILE_LIMITS, 0.2)


def test_a_non_finite_base_velocity_is_refused_rather_than_propagated() -> None:
    """NaN compares False against every bound, so it would reach the geometry."""
    for bad in (float("nan"), float("inf")):
        with pytest.raises(ValueError, match="finite"):
            base_motion_bounds(
                _mobile(SOUNDNESS_STATES[0], bad, 0.0, 0.0), MOBILE_LIMITS, 0.2
            )
        with pytest.raises(ValueError, match="finite"):
            base_motion_bounds(
                _mobile(SOUNDNESS_STATES[0], 0.0, 0.0, bad), MOBILE_LIMITS, 0.2
            )


def test_the_base_bounds_are_the_integral_they_claim_to_be() -> None:
    """The arithmetic, stated rather than eyeballed off a polygon."""
    state = SOUNDNESS_STATES[0]
    v0, h = 0.4, 0.05
    v_max, a_max = MOBILE_LIMITS.base_v_max, MOBILE_LIMITS.base_a_max
    speed = min(v0 + 0.5 * a_max * SUBSTEP_DT, v_max)
    assert speed + a_max * h <= v_max, "this leg is meant to keep the cap slack"

    d_trans, _ = base_motion_bounds(_mobile(state, v0, 0.0, 0.0), MOBILE_LIMITS, h)
    assert d_trans == pytest.approx(speed * h + 0.5 * a_max * h**2, rel=1e-12)

    long_h = 5.0
    capped, _ = base_motion_bounds(
        _mobile(state, v0, 0.0, 0.0), MOBILE_LIMITS, long_h
    )
    assert capped < speed * long_h + 0.5 * a_max * long_h**2
    assert capped <= v_max * long_h


def test_the_base_bounds_are_monotone_in_the_horizon() -> None:
    """More time cannot mean less travel, in either the metres or the radians."""
    state = _mobile(SOUNDNESS_STATES[2], 0.3, -0.2, 0.4)
    trans = []
    yaw = []
    for h in (0.05, 0.1, 0.2, 0.4, 0.5, 1.0):
        d_trans, d_yaw = base_motion_bounds(state, MOBILE_LIMITS, h)
        trans.append(d_trans)
        yaw.append(d_yaw)
    assert trans == sorted(trans), f"translation bounds {trans} are not monotone"
    assert yaw == sorted(yaw), f"yaw bounds {yaw} are not monotone"


def test_a_driven_base_gives_a_strictly_larger_outer_set() -> None:
    """**The positive half of the negative the issue asks for.**"""
    state = SOUNDNESS_STATES[2]
    fixed = outer_envelope(state, LIMITS, 0.2, ORIGIN_FRAME)
    driven = outer_envelope(
        _mobile(state, 0.5, 0.0, 0.3), MOBILE_LIMITS, 0.2, ORIGIN_FRAME
    )

    assert fixed.difference(driven).is_empty, (
        "the fixed-base outer set is not inside the driven one, so the two are "
        "not bounds on the same arm."
    )
    assert envelope_area(driven) > envelope_area(fixed)
    assert outer_radius(driven, ORIGIN_FRAME) > outer_radius(fixed, ORIGIN_FRAME)


def test_a_point_the_base_can_reach_and_the_arm_cannot_is_inside_the_set() -> None:
    """The negative the issue names, as a point rather than as an area."""
    bolted = ProprioState(
        t=0.0, q=np.array([0.0, 0.0]), qd=np.array([0.0, 0.0]), base_vel=None
    )
    state = _mobile(bolted, 0.8, 0.0, 0.0)
    horizon = 0.5
    fixed = outer_envelope(bolted, LIMITS, horizon, ORIGIN_FRAME)
    driven = outer_envelope(state, MOBILE_LIMITS, horizon, ORIGIN_FRAME)
    d_trans, _ = base_motion_bounds(state, MOBILE_LIMITS, horizon)
    assert d_trans > 0.1, "the fixture is meant to let the base travel a long way"

    disc = float(np.sum(LIMITS.link_lengths) + LIMITS.link_radius)
    reachable_only_by_driving = Point(disc + 0.5 * d_trans, 0.0)
    assert not fixed.contains(reachable_only_by_driving), (
        "the point is inside the fixed-base set, so it does not distinguish the "
        "two and this test proves nothing."
    )
    assert driven.contains(reachable_only_by_driving), (
        "a point the vehicle can drive to is outside the outer set computed for "
        "a vehicle that can drive."
    )
    assert not driven.contains(Point(disc + 2.0 * d_trans, 0.0)), (
        "a point beyond the base's own travel is inside the set, so the "
        "enlargement is not bounded by anything and the assertion above is "
        "satisfied by an arbitrarily large region."
    )


def test_yaw_alone_enlarges_the_set_without_translating_it() -> None:
    """The yaw term is separately load-bearing, so it is separately tested."""
    state = _mobile(SOUNDNESS_STATES[1], 0.0, 0.0, 1.0)
    turning = dataclasses.replace(
        LIMITS, base_omega_max=1.2, base_alpha_max=2.5
    )
    assert turning.base_v_max == 0.0 and turning.base_a_max == 0.0

    fixed = outer_envelope(SOUNDNESS_STATES[1], LIMITS, 0.5, ORIGIN_FRAME)
    spun = outer_envelope(state, turning, 0.5, ORIGIN_FRAME)

    assert envelope_area(spun) > envelope_area(fixed)
    disc = float(np.sum(LIMITS.link_lengths) + LIMITS.link_radius)
    assert outer_radius(spun, ORIGIN_FRAME) <= disc * 1.001, (
        "a base that only turns pushed the outer set past the workspace disc, "
        "so the yaw is being applied as a displacement rather than a rotation."
    )


def test_a_yaw_span_past_a_full_turn_is_capped_at_one() -> None:
    """Exact, not conservative: the geometry depends on the angle modulo 2 pi."""
    state_slow = _mobile(SOUNDNESS_STATES[0], 0.0, 0.0, 0.0)
    slow = dataclasses.replace(LIMITS, base_omega_max=8.0, base_alpha_max=40.0)
    fast = dataclasses.replace(LIMITS, base_omega_max=40.0, base_alpha_max=400.0)

    a = outer_envelope(state_slow, slow, 1.0, ORIGIN_FRAME)
    b = outer_envelope(state_slow, fast, 1.0, ORIGIN_FRAME)
    assert base_motion_bounds(state_slow, slow, 1.0)[1] > 2.0 * math.pi
    assert a.area.hex() == b.area.hex(), (
        "two bases that can each spin more than a full turn returned different "
        "outer sets, so the 2 pi cap is not exact."
    )


def test_the_grid_guard_is_not_raised_for_the_base() -> None:
    """`MAX_OUTER_GRID_CONFIGS` stays where it was, and still refuses."""
    assert MAX_OUTER_GRID_CONFIGS == 50_000
    state = _mobile(SOUNDNESS_STATES[0], 0.0, 0.0, 0.0)
    quick = dataclasses.replace(
        LIMITS, base_v_max=2.0, base_a_max=4.0, base_omega_max=20.0, base_alpha_max=100.0
    )
    assert isinstance(outer_envelope(state, quick, 2.0, ORIGIN_FRAME), Polygon)


def test_the_looseness_a_caller_must_publish_changes_when_the_base_can_drive() -> None:
    """The caveat is a value, not a docstring — `envelope_layer`'s shape."""
    fixed = outer_envelope_looseness(LIMITS)
    mobile = outer_envelope_looseness(MOBILE_LIMITS)

    assert fixed != mobile, (
        "the same sentence is published for a bolted-down arm and for a "
        "vehicle, so it says nothing about the difference between them."
    )
    assert "nonholonomic" in mobile and "disc" in mobile.lower()
    assert "nonholonomic" not in fixed, (
        "the fixed-base sentence carries the mobile caveat, which would make it "
        "wrong about the arm every artifact in this repository is built from."
    )
    # Both halves say the direction, because that is the part a reader acts on.
    assert "outer approximation" in fixed and "outer approximation" in mobile

    for field in Limits.BASE_BOUND_FIELDS:
        one = dataclasses.replace(LIMITS, **{field: 1.0})
        assert outer_envelope_looseness(one) == mobile, (
            f"a base with only {field} nonzero published the fixed-base "
            "sentence; the caveat has to fire on any of the four."
        )

    with pytest.raises(TypeError, match="Limits"):
        outer_envelope_looseness(MOBILE_LIMITS.base_v_max)  # type: ignore[arg-type]


def test_base_motion_bounds_refuse_a_state_frame_and_a_guessed_horizon() -> None:
    """The Layer A boundary and the no-default rule, on the new entry point."""
    frame = StateFrame(
        t=0.0,
        q=np.array([0.0, 0.0]),
        qd=np.array([0.0, 0.0]),
        human_pos=np.array([1.0, 1.0]),
        human_vel=np.array([0.0, 0.0]),
        base_vel=None,
        base_pose=None,
        objects=(Obstacle(entity_id="e", kind="crate", cx=1.0, cy=1.0, radius=0.2),),
    )
    with pytest.raises(TypeError, match="ProprioState"):
        base_motion_bounds(frame, MOBILE_LIMITS, 0.2)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        base_motion_bounds(SOUNDNESS_STATES[0], LIMITS)  # type: ignore[call-arg]
    with pytest.raises(ValueError, match="strictly positive"):
        base_motion_bounds(SOUNDNESS_STATES[0], LIMITS, 0.0)


def test_the_outer_set_of_a_driven_base_is_still_a_single_polygon() -> None:
    """Connectedness survives the Minkowski sum, which is not automatic."""
    for horizon in (0.05, 0.5, 2.0):
        region = outer_envelope(
            _mobile(SOUNDNESS_STATES[3], 0.4, -0.3, 0.9),
            MOBILE_LIMITS,
            horizon,
            ORIGIN_FRAME,
        )
        assert isinstance(region, Polygon) and region.is_valid
