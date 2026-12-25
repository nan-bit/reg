"""The obstacle-independent forward reachable set. Layer A when its bounds are."""

from __future__ import annotations

import hashlib
import itertools
import math

import numpy as np
import shapely
from shapely.geometry import Point, Polygon
from shapely.geometry.base import BaseGeometry
from shapely.ops import unary_union

from reg.kinematics import (
    ORIGIN_FRAME,
    BaseFrame,
    _base_frame,
    clamp_to_limits,
    link_polygons,
)
from reg.store import (
    BASIS_BASE_VEL_SOURCE,
    BASIS_LIMITS_SOURCE,
    BASIS_NO_BASE_VELOCITY,
    BASIS_PROVENANCE,
    LayerInput,
    layer_from_basis,
)
from reg.types import Layer, Limits, LimitSource, ProprioState, VelocitySource

__all__ = [
    "ARC_QUAD_SEGS",
    "MAX_OUTER_GRID_CONFIGS",
    "SUBSTEP_DT",
    "HASH_COORD_PRECISION",
    "base_motion_bounds",
    "compute_envelope",
    "envelope_area",
    "envelope_hash",
    "envelope_layer",
    "envelope_layer_basis",
    "outer_envelope",
    "outer_envelope_looseness",
    "outer_radius",
    "reachable_joint_box",
]

SUBSTEP_DT: float = 0.02

HASH_COORD_PRECISION: int = 9

_HASH_DOMAIN = b"reg-envelope-v1\x00"


def _require_int(value: object, name: str) -> int:
    """Accept a genuine integer, refuse everything else — `None` included."""
    if isinstance(value, bool) or not isinstance(value, (int, np.integer)):
        raise TypeError(
            f"{name} must be an int, got {value!r}. In particular {name}=None is "
            "not 'unspecified': for a seed it means OS entropy, and an envelope "
            "that cannot be recomputed from the record is not evidence."
        )
    return int(value)


def _require_positive_float(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float, np.floating, np.integer)):
        raise TypeError(f"{name} must be a number, got {value!r}.")
    out = float(value)
    if not np.isfinite(out) or out <= 0.0:
        raise ValueError(
            f"{name} must be finite and strictly positive, got {out!r}. A "
            "non-positive value here yields an envelope of the current pose "
            "alone, which reads as 'the robot cannot move'."
        )
    return out


def _require_finite_float(value: object, name: str) -> float:
    """A number a bound may be computed from. Zero and negatives are fine here."""
    if isinstance(value, bool) or not isinstance(
        value, (int, float, np.floating, np.integer)
    ):
        raise TypeError(f"{name} must be a number, got {value!r}.")
    out = float(value)
    if not math.isfinite(out):
        raise ValueError(
            f"{name} must be finite, got {out!r}. A NaN compares False against "
            "every bound it is tested against, so it would not be caught by the "
            "limit checks below — it would reach the geometry."
        )
    return out


def _qdd_max(limits: Limits, n: int) -> np.ndarray:
    """The acceleration bound, checked. It is what bounds the whole envelope."""
    qdd_max = np.asarray(limits.qdd_max, dtype=float)
    if qdd_max.shape != (n,):
        raise ValueError(
            f"limits.qdd_max has shape {qdd_max.shape} but there are {n} links."
        )
    if not np.all(np.isfinite(qdd_max)) or np.any(qdd_max < 0.0):
        raise ValueError(
            f"limits.qdd_max must be finite and non-negative, got {qdd_max!r}. "
            "It is the bound the entire envelope derives from; a negative or "
            "non-finite entry produces a region with no physical meaning."
        )
    return qdd_max


def _control_samples(limits: Limits, n_samples: int, seed: int, n: int) -> np.ndarray:
    """`(n_samples, n)` constant accelerations: every corner, then interior draws."""
    qdd_max = _qdd_max(limits, n)

    corners = np.array(
        list(itertools.product(*[(-a, +a) for a in qdd_max])), dtype=float
    ).reshape(-1, n)
    n_corners = corners.shape[0]

    if n_samples < n_corners:
        raise ValueError(
            f"n_samples={n_samples} is fewer than the {n_corners} corner "
            f"controls of a {n}-joint arm (2**{n}). The corners are the extreme "
            "accelerations and therefore the extremes of the envelope; dropping "
            "some of them silently shrinks the region without any sign that it "
            f"happened. Ask for at least {n_corners} samples."
        )

    rng = np.random.default_rng(seed)
    interior = rng.uniform(-1.0, 1.0, size=(n_samples - n_corners, n)) * qdd_max
    return np.vstack((corners, interior))


def _substep_times(horizon: float, substep_dt: float) -> np.ndarray:
    """`0, dt, 2dt, ...` up to and including `horizon`."""
    n_full = int(np.floor(horizon / substep_dt))
    times = [substep_dt * k for k in range(n_full + 1)]
    if times[-1] < horizon:
        times.append(horizon)
    return np.asarray(times, dtype=float)


def _check_state_within_limits(
    q: np.ndarray, qd: np.ndarray, limits: Limits
) -> None:
    """Refuse a state the robot's own limits say is impossible."""
    q_min = np.asarray(limits.q_min, dtype=float)
    q_max = np.asarray(limits.q_max, dtype=float)
    qd_max = np.asarray(limits.qd_max, dtype=float)

    bad_q = np.flatnonzero((q < q_min) | (q > q_max))
    if bad_q.size:
        raise ValueError(
            f"state.q is outside limits at joint(s) {bad_q.tolist()}: "
            f"q={q[bad_q].tolist()} against [{q_min[bad_q].tolist()}, "
            f"{q_max[bad_q].tolist()}]. The envelope must contain the pose the "
            "robot is in; it cannot be computed for a pose the limits say is "
            "unreachable."
        )
    bad_qd = np.flatnonzero(np.abs(qd) > qd_max)
    if bad_qd.size:
        raise ValueError(
            f"state.qd exceeds limits.qd_max at joint(s) {bad_qd.tolist()}: "
            f"qd={qd[bad_qd].tolist()} against ±{qd_max[bad_qd].tolist()}. "
            "Integrating from a velocity the robot cannot have would produce an "
            "envelope for a different robot."
        )


def compute_envelope(
    state: ProprioState,
    limits: Limits,
    horizon: float = 0.2,
    n_samples: int = 1000,
    seed: int = 0,
    substep_dt: float = SUBSTEP_DT,
) -> Polygon:
    """The region the body can occupy within `horizon`, from proprioception alone."""
    if not isinstance(state, ProprioState):
        raise TypeError(
            f"compute_envelope takes a ProprioState, got {type(state).__name__}. "
            "This is the Layer A boundary and it is the whole argument: the "
            "envelope may not see the world. If you are holding a StateFrame, "
            "call .proprio() — the narrowing is the enforcement, not a "
            "formality (reg/types.py)."
        )

    horizon = _require_positive_float(horizon, "horizon")
    substep_dt = _require_positive_float(substep_dt, "substep_dt")
    n_samples = _require_int(n_samples, "n_samples")
    seed = _require_int(seed, "seed")
    if n_samples <= 0:
        raise ValueError(f"n_samples must be positive, got {n_samples}.")

    q0, qd0 = clamp_to_limits(state, state, limits)
    _check_state_within_limits(
        np.asarray(state.q, dtype=float), np.asarray(state.qd, dtype=float), limits
    )
    n = q0.shape[0]

    qd_max = np.asarray(limits.qd_max, dtype=float)
    controls = _control_samples(limits, n_samples, seed, n)
    times = _substep_times(horizon, substep_dt)

    polys: list[Polygon] = list(link_polygons(q0, limits, ORIGIN_FRAME))

    for u in controls:
        q = q0.copy()
        qd = qd0.copy()
        for step in range(1, times.shape[0]):
            dt = float(times[step] - times[step - 1])
            q = q + np.clip(qd + 0.5 * u * dt, -qd_max, qd_max) * dt
            qd = qd + u * dt
            q, qd = clamp_to_limits(q, qd, limits)
            polys.extend(link_polygons(q, limits, ORIGIN_FRAME))

    region = unary_union(polys)

    if region.is_empty:
        raise ValueError(
            "the envelope union came out empty. That is a failed computation, "
            "not a robot that cannot move — an empty region read as an envelope "
            "clears every separation test downstream."
        )
    if not isinstance(region, Polygon):
        raise ValueError(
            f"the envelope union is a {type(region).__name__}, not a Polygon. "
            "Every sampled trajectory starts from the current pose, so the "
            "union is connected by construction; a disconnected result means "
            "the geometry is wrong, and reporting its area would hide that."
        )
    return region


ARC_QUAD_SEGS: int = 8

_CIRCUMSCRIBE: float = 1.0 / math.cos(math.pi / (4 * ARC_QUAD_SEGS))

MAX_OUTER_GRID_CONFIGS: int = 50_000


def _reach(limits: Limits) -> np.ndarray:
    """`reach[i]`: the length of the arm from joint `i` outwards, in metres."""
    lengths = np.asarray(limits.link_lengths, dtype=float)
    return np.cumsum(lengths[::-1])[::-1]


def _displacement_bound(
    rate0: np.ndarray,
    acc_max: np.ndarray,
    rate_max: np.ndarray,
    horizon: float,
    substep_dt: float,
) -> np.ndarray:
    """`integral_0^H min(|rate0| + acc_max * (s + dt/2), rate_max) ds`, elementwise."""
    speed = np.minimum(np.abs(rate0) + 0.5 * acc_max * substep_dt, rate_max)

    accelerating = acc_max > 0.0
    t_star = np.where(
        accelerating,
        (rate_max - speed) / np.where(accelerating, acc_max, 1.0),
        float(horizon),
    )
    t_star = np.clip(t_star, 0.0, horizon)
    return speed * t_star + 0.5 * acc_max * t_star**2 + rate_max * (horizon - t_star)


def reachable_joint_box(
    state: ProprioState,
    limits: Limits,
    horizon: float,
    substep_dt: float = SUBSTEP_DT,
) -> tuple[np.ndarray, np.ndarray]:
    """`(lo, hi)`: the joint interval reachable within `horizon`. Step 1 above."""
    if not isinstance(state, ProprioState):
        raise TypeError(
            f"reachable_joint_box takes a ProprioState, got "
            f"{type(state).__name__}. This is the Layer A boundary: the "
            "reachable set may not see the world. If you hold a StateFrame, "
            "call .proprio()."
        )
    horizon = _require_positive_float(horizon, "horizon")
    substep_dt = _require_positive_float(substep_dt, "substep_dt")

    q0 = np.asarray(state.q, dtype=float)
    qd0 = np.asarray(state.qd, dtype=float)
    n = q0.shape[0]
    qdd_max = _qdd_max(limits, n)
    _check_state_within_limits(q0, qd0, limits)

    qd_max = np.asarray(limits.qd_max, dtype=float)
    delta = _displacement_bound(qd0, qdd_max, qd_max, horizon, substep_dt)

    lo = np.maximum(q0 - delta, np.asarray(limits.q_min, dtype=float))
    hi = np.minimum(q0 + delta, np.asarray(limits.q_max, dtype=float))
    return lo, hi


def base_motion_bounds(
    state: ProprioState,
    limits: Limits,
    horizon: float,
    substep_dt: float = SUBSTEP_DT,
) -> tuple[float, float]:
    """`(d_trans, d_yaw)`: how far the *vehicle* can move in `horizon`. Step 2."""
    if not isinstance(state, ProprioState):
        raise TypeError(
            f"base_motion_bounds takes a ProprioState, got "
            f"{type(state).__name__}. The base's *body-frame* velocity is Layer "
            "A and its room-frame pose is not (reg.types.BaseVelocity, "
            "reg.types.BasePose); if you hold a StateFrame, call .proprio()."
        )
    horizon = _require_positive_float(horizon, "horizon")
    substep_dt = _require_positive_float(substep_dt, "substep_dt")

    v_max = float(limits.base_v_max)
    a_max = float(limits.base_a_max)
    omega_max = float(limits.base_omega_max)
    alpha_max = float(limits.base_alpha_max)
    can_move = any(b > 0.0 for b in (v_max, a_max, omega_max, alpha_max))

    if state.base_vel is None:
        if can_move:
            raise ValueError(
                "state.base_vel is None but limits say the base can move "
                f"(base_v_max={v_max}, base_a_max={a_max}, "
                f"base_omega_max={omega_max}, base_alpha_max={alpha_max}). "
                "`None` records that this state has no base velocity in it, "
                "which is a could-not-evaluate; reading it as zero would "
                "compute a standing-still outer bound for a vehicle that was "
                "driving, and an outer bound that is too small clears "
                "declarations it should refuse while looking exactly like a "
                "sound one. Supply a BaseVelocity, or state a base that cannot "
                "move by setting all four bounds to 0.0."
            )
        return 0.0, 0.0

    vx = _require_finite_float(state.base_vel.vx, "state.base_vel.vx")
    vy = _require_finite_float(state.base_vel.vy, "state.base_vel.vy")
    omega = _require_finite_float(state.base_vel.omega, "state.base_vel.omega")

    speed = math.hypot(vx, vy)
    if speed > v_max:
        raise ValueError(
            f"state.base_vel is moving at {speed} m/s against a base_v_max of "
            f"{v_max} m/s. The displacement bound integrates min(|v0| + a*s, "
            "v_max), which is only an upper bound while |v0| <= v_max, so a "
            "state that violates its own speed limit would silently produce a "
            "bound that is too small. A state outside its own limits is a fault "
            "in whatever produced it (reg.envelope._check_state_within_limits "
            "refuses the joint-space version for the same reason)."
        )
    if abs(omega) > omega_max:
        raise ValueError(
            f"state.base_vel is turning at {abs(omega)} rad/s against a "
            f"base_omega_max of {omega_max} rad/s. Same argument as the speed "
            "bound above: the yaw bound is only an upper bound while the state "
            "satisfies the limit it is measured against."
        )

    d_trans = float(
        _displacement_bound(
            np.float64(speed),
            np.float64(a_max),
            np.float64(v_max),
            horizon,
            substep_dt,
        )
    )
    d_yaw = float(
        _displacement_bound(
            np.float64(omega),
            np.float64(alpha_max),
            np.float64(omega_max),
            horizon,
            substep_dt,
        )
    )
    return d_trans, d_yaw


_LOOSENESS_ARM = (
    "outer approximation: the true reachable set is inside this region and "
    "there are points inside it the robot cannot reach. Its area is an upper "
    "bound on the reachable area, never an estimate of it."
)

_LOOSENESS_MOBILE = (
    _LOOSENESS_ARM
    + " The base's own motion is added as a DISC of radius base_motion_bounds()"
    " (Minkowski sum), and a nonholonomic base cannot move sideways, so this"
    " region over-covers a differential-drive vehicle by a wide and uncomputed"
    " margin. Do not read the area as where the robot can get."
    " docs/limitations.md §10."
)


def outer_envelope_looseness(limits: Limits) -> str:
    """What a caller publishing an outer set's area or radius must say about it."""
    if not isinstance(limits, Limits):
        raise TypeError(
            f"outer_envelope_looseness takes a Limits, got "
            f"{type(limits).__name__}. Which sentence is true is decided by the "
            "base bounds, so there is no answer without them."
        )
    if any(float(getattr(limits, name)) > 0.0 for name in Limits.BASE_BOUND_FIELDS):
        return _LOOSENESS_MOBILE
    return _LOOSENESS_ARM


def _sector(
    cx: float, cy: float, radius: float, start: float, end: float
) -> Polygon:
    """A polygon **containing** the pie slice of `radius` from `start` to `end`."""
    span = end - start
    if span >= 2.0 * math.pi:
        return Point(cx, cy).buffer(radius * _CIRCUMSCRIBE, quad_segs=ARC_QUAD_SEGS)
    n_seg = max(1, math.ceil(span / (math.pi / (2 * ARC_QUAD_SEGS))))
    dtheta = span / n_seg
    r = radius / math.cos(dtheta / 2.0)
    points = [(cx, cy)]
    points.extend(
        (cx + r * math.cos(start + i * dtheta), cy + r * math.sin(start + i * dtheta))
        for i in range(n_seg + 1)
    )
    return Polygon(points)


def _ancestor_grid(
    lo: np.ndarray, hi: np.ndarray, reach: np.ndarray, link_radius: float, k: int
) -> tuple[np.ndarray, float]:
    """The grid over joints `0..k-1`, and the dilation that covers between it."""
    steps: list[int] = []
    for j in range(k):
        width = float(hi[j] - lo[j])
        steps.append(
            1 if width == 0.0 else math.ceil(width * reach[j] / link_radius) + 1
        )
    total = math.prod(steps) if steps else 1
    if total > MAX_OUTER_GRID_CONFIGS:
        raise ValueError(
            f"the outer set for link {k} would sample {total} ancestor "
            f"configurations ({' x '.join(str(s) for s in steps)}), over the "
            f"{MAX_OUTER_GRID_CONFIGS} guard. The resolution is derived from the "
            "arm's geometry, so this is an arm with more joints than this "
            "construction can carry at a resolution worth having. Refusing "
            "rather than sampling coarser: a coarser grid under a buffer sized "
            "for a finer one is an unsound bound that looks exactly like a sound "
            "one."
        )

    dilation = 0.0
    for j in range(k):
        if steps[j] > 1:
            dilation += 0.5 * float(hi[j] - lo[j]) / (steps[j] - 1) * float(reach[j])
    axes = [np.linspace(lo[j], hi[j], steps[j]) for j in range(k)]
    grid = (
        np.asarray(list(itertools.product(*axes)), dtype=float).reshape(total, k)
        if k
        else np.zeros((1, 0), dtype=float)
    )
    return grid, dilation


def outer_envelope(
    state: ProprioState,
    limits: Limits,
    horizon: float,
    base: BaseFrame,
    substep_dt: float = SUBSTEP_DT,
) -> Polygon:
    """The region the body **cannot leave** within `horizon`. An outer bound."""
    base = _base_frame(base)
    lo, hi = reachable_joint_box(state, limits, horizon, substep_dt)
    d_trans, d_yaw = base_motion_bounds(state, limits, horizon, substep_dt)
    lengths = np.asarray(limits.link_lengths, dtype=float)
    n = lengths.shape[0]
    radius = float(limits.link_radius)
    if not math.isfinite(radius) or radius <= 0.0:
        raise ValueError(
            f"limits.link_radius must be finite and strictly positive, got "
            f"{limits.link_radius!r}. It is both the body's half-width and what "
            "the grid resolution is derived from."
        )
    reach = _reach(limits)

    if n and d_yaw > 0.0:
        yaw = min(d_yaw, math.pi)
        lo = lo.copy()
        hi = hi.copy()
        lo[0] -= yaw
        hi[0] += yaw

    bodies: list[Polygon] = []
    for k in range(n):
        grid, dilation = _ancestor_grid(lo, hi, reach, radius, k)
        sweeps: list[Polygon] = []
        for ancestors in grid:
            base_x, base_y, angle = base.x, base.y, base.theta
            for j in range(k):
                angle += float(ancestors[j])
                base_x += float(lengths[j]) * math.cos(angle)
                base_y += float(lengths[j]) * math.sin(angle)
            sweeps.append(
                _sector(
                    base_x,
                    base_y,
                    float(lengths[k]),
                    angle + float(lo[k]),
                    angle + float(hi[k]),
                )
            )
        centrelines = unary_union(sweeps)
        bodies.append(
            centrelines.buffer(
                (dilation + radius) * _CIRCUMSCRIBE, quad_segs=ARC_QUAD_SEGS
            )
        )

    region = unary_union(bodies)

    if d_trans > 0.0:
        region = region.buffer(d_trans * _CIRCUMSCRIBE, quad_segs=ARC_QUAD_SEGS)

    disc = Point(base.x, base.y).buffer(
        (float(lengths.sum()) + radius + d_trans) * (1.0 / math.cos(math.pi / 256.0)),
        quad_segs=64,
    )
    region = region.intersection(disc)

    if region.is_empty:
        raise ValueError(
            "the outer envelope came out empty. That is a failed computation, "
            "not a robot that can occupy nowhere — an empty outer bound contains "
            "no declared region at all, so every overclaim check against it fires."
        )
    if not isinstance(region, Polygon):
        raise ValueError(
            f"the outer envelope is a {type(region).__name__}, not a Polygon. "
            "Consecutive links share a joint, so the union is connected by "
            "construction; a disconnected result means the geometry is wrong."
        )
    return region


def outer_radius(poly: Polygon, base: BaseFrame) -> float:
    """The furthest any point of an outer envelope lies from `base`, metres."""
    base = _base_frame(base)
    region = _checked_region(poly, "outer_radius")
    coords = shapely.get_coordinates(region)
    if coords.size == 0:
        raise ValueError("outer_radius was given a geometry with no coordinates.")
    return float(np.hypot(coords[:, 0] - base.x, coords[:, 1] - base.y).max())


_LAYER_BY_LIMIT_SOURCE: dict[LimitSource, Layer] = {
    LimitSource.PROPRIOCEPTIVE: "A",
    LimitSource.DERIVED: "B",
}

_LAYER_BY_VELOCITY_SOURCE: dict[VelocitySource, Layer] = {
    VelocitySource.PROPRIOCEPTIVE: "A",
    VelocitySource.DERIVED: "B",
}


def _velocity_input(base_vel_source: VelocitySource | None) -> LayerInput:
    """The `base_vel_source` basis row, or the stated absence of one."""
    if base_vel_source is None:
        return LayerInput(
            name=BASIS_BASE_VEL_SOURCE,
            value=BASIS_NO_BASE_VELOCITY,
            provenance=BASIS_PROVENANCE[BASIS_BASE_VEL_SOURCE],
            layer="A",
        )
    if not isinstance(base_vel_source, VelocitySource):
        raise TypeError(
            f"the base velocity provenance must be a VelocitySource or None, got "
            f"{type(base_vel_source).__name__}. `None` is the one way to say "
            "'this run records no base velocity'; a string or a BaseVelocity is "
            "a provenance nothing here can map to a layer."
        )
    try:
        layer = _LAYER_BY_VELOCITY_SOURCE[base_vel_source]
    except KeyError:  # pragma: no cover - unreachable while the map is exhaustive
        raise ValueError(
            f"no layer is decided for VelocitySource {base_vel_source!r}. Adding "
            "a velocity source means deciding which layer an outer envelope "
            "integrated from it belongs to, in "
            "reg.envelope._LAYER_BY_VELOCITY_SOURCE — an undecided source must "
            "not resolve to 'A', which is issue #84's rule one type over."
        ) from None
    return LayerInput(
        name=BASIS_BASE_VEL_SOURCE,
        value=base_vel_source.value,
        provenance=BASIS_PROVENANCE[BASIS_BASE_VEL_SOURCE],
        layer=layer,
    )


def _limits_input(limits: Limits) -> LayerInput:
    """The `limits_source` basis row. Refuses anything that is not a `Limits`."""
    if not isinstance(limits, Limits):
        raise TypeError(
            f"envelope_layer takes a Limits, got {type(limits).__name__}."
        )
    try:
        layer = _LAYER_BY_LIMIT_SOURCE[limits.source]
    except KeyError:  # pragma: no cover - unreachable while the map is exhaustive
        raise ValueError(
            f"no layer is decided for LimitSource {limits.source!r}. Adding a "
            "limit source means deciding which layer an envelope computed from "
            "it belongs to, in reg.envelope._LAYER_BY_LIMIT_SOURCE — an "
            "undecided source must not resolve to 'A', which is the whole point "
            "of issue #84."
        ) from None
    return LayerInput(
        name=BASIS_LIMITS_SOURCE,
        value=limits.source.value,
        provenance=BASIS_PROVENANCE[BASIS_LIMITS_SOURCE],
        layer=layer,
    )


def envelope_layer_basis(
    limits: Limits, base_vel_source: VelocitySource | None
) -> tuple[LayerInput, ...]:
    """What a `HAS_ENVELOPE` tag is computed from, on this side of the edge."""
    return (_limits_input(limits), _velocity_input(base_vel_source))


def envelope_layer(
    limits: Limits, base_vel_source: VelocitySource | None, *, posed: bool
) -> Layer:
    """The layer an envelope belongs to: **the weakest of its inputs**."""
    if not isinstance(posed, bool):
        raise TypeError(
            f"envelope_layer takes posed as a bool, got {type(posed).__name__}. "
            "It says whether the configuration this region was computed at "
            "states a room-frame pose; a PoseSource is not that question and "
            "there is no mapping from one to a layer (docs/sufficiency.md §5.6)."
        )
    basis = envelope_layer_basis(limits, base_vel_source)
    if posed:
        return "B"
    return layer_from_basis(basis)


def _checked_region(poly: object, fn: str) -> Polygon:
    """A geometry an envelope answer may be derived from, or a loud refusal."""
    if not isinstance(poly, BaseGeometry):
        raise TypeError(f"{fn} takes a shapely geometry, got {type(poly).__name__}.")
    if poly.is_empty:
        raise ValueError(
            f"{fn} was given an empty geometry. An empty envelope is a "
            "could-not-evaluate: reporting zero area or a stable digest for it "
            "would let a failed computation pass as 'the robot cannot move' or "
            "as 'nothing changed'."
        )
    if not poly.is_valid:
        raise ValueError(
            f"{fn} was given an invalid geometry: "
            f"{shapely.is_valid_reason(poly)}. Area and digest of an invalid "
            "polygon are not meaningful."
        )
    return poly  # type: ignore[return-value]


def envelope_area(poly: Polygon) -> float:
    """Area of an envelope, m². Refuses an empty or invalid geometry."""
    return float(_checked_region(poly, "envelope_area").area)


def envelope_hash(poly: Polygon, precision: int = HASH_COORD_PRECISION) -> str:
    """A stable digest of an envelope: hex SHA-256, what Phase 5 diffs on."""
    region = _checked_region(poly, "envelope_hash")
    precision = _require_int(precision, "precision")
    if precision < 0:
        raise ValueError(f"precision must be non-negative, got {precision}.")

    canonical = shapely.to_wkt(
        shapely.normalize(region), rounding_precision=precision, trim=True
    )
    return hashlib.sha256(_HASH_DOMAIN + canonical.encode("utf-8")).hexdigest()
