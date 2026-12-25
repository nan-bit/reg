"""Shared types — and the layer boundary the whole argument rests on."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from enum import Enum
from typing import Literal

import numpy as np

# Layer tags. Every graph edge carries one; Claim 3 is a query over these.
Layer = Literal["A", "B"]


class LimitSource(Enum):
    """Where a `Limits` object's numbers came from (issue #84)."""

    PROPRIOCEPTIVE = "proprioceptive"
    DERIVED = "derived"


class PoseSource(Enum):
    """What a `BasePose` inherits, and over what horizon (issue #149)."""

    DEAD_RECKONED = "dead_reckoned"
    LOCALIZED = "localized"


class VelocitySource(Enum):
    """Where a `BaseVelocity`'s numbers came from (issue #156)."""

    PROPRIOCEPTIVE = "proprioceptive"
    DERIVED = "derived"


@dataclass(frozen=True)
class Limits:
    """Kinematic and actuation bounds, and where they came from.

    **Not Layer A by fiat.** `source` says which layer the bounds belong to and
    it is required — see `LimitSource` for why a value can smuggle perception
    into a structure whose field names are all innocent.

    `qdd_max` is an acceleration bound standing in for a torque limit. This is
    deliberate — see docs/plan.md, Phase 1. There is no dynamics model here and
    there should not be one.

    **No field here has a default, and that is the point.** `link_radius` had
    one — `0.05` — until issue #115, on the unstated argument that it was only
    geometry. It is not: it is the radius `reg.enforce.computed_bound` VETOes a
    declaration against, the half-width `reg.envelope` dilates the centreline
    union by, and the bound that fixes the sampling step (`h_j * reach[j] <=
    link_radius`). Most call sites already stated it — the default covered the
    remainder, and a figure measured against a value a caller never chose is
    indistinguishable downstream from one it did. The value did not change when
    the default went; what changed is that the distinction is no longer possible.

    THE BASE'S OWN BOUNDS (issue #151)
    ----------------------------------
    Four more fields, with their units written down here rather than left to be
    inferred from a name:

    * `base_v_max` — **m/s**. The magnitude of the base's body-frame
      translational velocity, i.e. of `BaseVelocity`'s `(vx, vy)`.
    * `base_a_max` — **m/s^2**. The magnitude of its body-frame translational
      acceleration.
    * `base_omega_max` — **rad/s**. The magnitude of its yaw rate, i.e. of
      `BaseVelocity.omega`.
    * `base_alpha_max` — **rad/s^2**. The magnitude of its yaw acceleration.

    **The two acceleration bounds stand in for a force and a torque limit
    exactly as `qdd_max` stands in for a joint torque limit** (docs/plan.md,
    Phase 1). There is no mass, no inertia and no wheel model anywhere in this
    package, so `base_a_max` is not evidence of a dynamics model — it is the
    same deliberate stand-in one level up, said here rather than left for a
    reader to infer a model that does not exist.

    **They are magnitude bounds, not a geometry.** `base_v_max` caps
    `hypot(vx, vy)` and says nothing about which directions are attainable. A
    differential-drive base is nonholonomic and cannot move sideways at all, so
    the velocities it can actually command are a strict subset of the disc these
    numbers describe. Bounding the superset is the safe direction — an
    over-approximation of what the base can do — and it is loose; that looseness
    is docs/mobile-base.md §3's subject and Tier 3's problem, and it is a
    property of these fields rather than a defect in whatever consumes them.

    **A bolted-down arm states zeros; it does not omit them.** There is no
    arm-only `Limits`, because an arm-only `Limits` would be a default arriving
    by another route: the caller who never considered the base would produce the
    same object as the one who considered it and wrote down *this base does not
    move*. `reg.world.LIMITS` is the worked example, and
    `tests/test_layer_boundary.py` asserts it states them rather than leaving
    them out.

    `source` governs all four the way it governs `qd_max`. A base speed cap
    computed from a measured separation distance — the ISO/TS 15066 case — makes
    the whole object `DERIVED` and every envelope computed from it Layer B.
    """

    q_min: np.ndarray
    q_max: np.ndarray
    qd_max: np.ndarray
    qdd_max: np.ndarray
    link_lengths: np.ndarray
    source: LimitSource
    link_radius: float
    base_v_max: float
    base_a_max: float
    base_omega_max: float
    base_alpha_max: float

    BASE_BOUND_FIELDS = ("base_v_max", "base_a_max", "base_omega_max", "base_alpha_max")

    def __post_init__(self) -> None:
        if not isinstance(self.source, LimitSource):
            raise TypeError(
                f"Limits.source must be a LimitSource, got {self.source!r}. It is "
                "the artifact's record of whether these bounds are a property of "
                "the robot or a function of something perceived, and the layer "
                "tag on every envelope computed from them follows it. A string "
                "or None here is not 'unspecified' — it is a provenance nobody "
                "stated arriving as one somebody did."
            )
        n = len(self.link_lengths)
        for name in ("q_min", "q_max", "qd_max", "qdd_max"):
            got = len(getattr(self, name))
            if got != n:
                raise ValueError(
                    f"{name} has {got} entries but there are {n} links. "
                    "Limits must be stated per joint; a mismatch here would be "
                    "silently broadcast by numpy into a bound nobody wrote."
                )
        for name in self.BASE_BOUND_FIELDS:
            raw = getattr(self, name)
            if isinstance(raw, (str, bytes)):
                raise TypeError(
                    f"Limits.{name} must be a number, got {raw!r}. A string that "
                    "happens to parse as one is not a bound somebody stated in "
                    "these units."
                )
            try:
                value = float(raw)
            except (TypeError, ValueError) as exc:
                raise TypeError(
                    f"Limits.{name} must be a number, got {raw!r}. It bounds "
                    "what the base may command, and something that is not a "
                    "number is not a bound."
                ) from exc
            if not math.isfinite(value):
                raise ValueError(
                    f"Limits.{name} is {raw!r}, which is not finite. An infinite "
                    "or NaN bound is not a permissive bound: it is an unbounded "
                    "workspace written as though somebody had measured one, and "
                    "an unbounded workspace is a could-not-evaluate here "
                    "(docs/mobile-base.md §1)."
                )
            if value < 0.0:
                raise ValueError(
                    f"Limits.{name} must be a non-negative magnitude bound, got "
                    f"{raw!r}. A negative bound has no value that satisfies it — "
                    "the argument qd_max is refused under in "
                    "`reg.kinematics.clamp_to_limits`. A base that does not move "
                    "states 0.0."
                )


@dataclass(frozen=True)
class BaseVelocity:
    """The base's velocity **in its own body frame**. Layer A (issue #150)."""

    vx: float
    vy: float
    omega: float
    source: VelocitySource

    def __post_init__(self) -> None:
        if not isinstance(self.source, VelocitySource):
            raise TypeError(
                f"BaseVelocity.source must be a VelocitySource, got "
                f"{self.source!r}. It is the artifact's record of whether this "
                "rate was measured on the robot or estimated from something "
                "perceived — wheel encoders against visual odometry. A string "
                "or None here is not 'unspecified': it is a provenance nobody "
                "stated arriving as one somebody did, and the outer bound every "
                "VETO for a mobile robot rests on is computed from this value "
                "(reg.envelope.base_motion_bounds)."
            )


@dataclass(frozen=True)
class ProprioState:
    """Everything the certifiable layer is allowed to know."""

    t: float
    q: np.ndarray
    qd: np.ndarray
    base_vel: BaseVelocity | None

    def __post_init__(self) -> None:
        if self.base_vel is not None and not isinstance(self.base_vel, BaseVelocity):
            raise TypeError(
                f"ProprioState.base_vel must be a BaseVelocity or None, got "
                f"{self.base_vel!r}. `None` is the one way to say 'not "
                "recorded'; a tuple or a bare array is a body-frame rate whose "
                "units and ordering nothing checks, and this field is on the "
                "Layer A side of the boundary."
            )


@dataclass(frozen=True)
class BasePose:
    """Where the robot's base sits in the room. **Layer B** (issue #149)."""

    x: float
    y: float
    theta: float
    source: PoseSource

    def __post_init__(self) -> None:
        if not isinstance(self.source, PoseSource):
            raise TypeError(
                f"BasePose.source must be a PoseSource, got {self.source!r}. It "
                "is the artifact's record of what the pose inherits and over "
                "what horizon — integration from a last known pose, or a map. A "
                "string or None here is not 'unspecified': it is a provenance "
                "nobody stated arriving as one somebody did. Note that it does "
                "not decide a layer; the pose is Layer B either way."
            )


@dataclass(frozen=True)
class Obstacle:
    """A static entity. Layer B — position is ground truth from the sim."""

    entity_id: str
    kind: str
    cx: float
    cy: float
    radius: float


@dataclass(frozen=True)
class StateFrame:
    """One tick of simulator ground truth."""

    t: float
    q: np.ndarray
    qd: np.ndarray
    human_pos: np.ndarray  # Layer B
    human_vel: np.ndarray  # Layer B
    base_vel: BaseVelocity | None
    base_pose: BasePose | None
    objects: tuple[Obstacle, ...] = field(default=())  # Layer B

    def __post_init__(self) -> None:
        if self.base_vel is not None and not isinstance(self.base_vel, BaseVelocity):
            raise TypeError(
                f"StateFrame.base_vel must be a BaseVelocity or None, got "
                f"{self.base_vel!r}. This field is narrowed into Layer A by "
                "`proprio()`, so what arrives here is what the envelope would "
                "eventually be computed from."
            )
        if self.base_pose is not None and not isinstance(self.base_pose, BasePose):
            raise TypeError(
                f"StateFrame.base_pose must be a BasePose or None, got "
                f"{self.base_pose!r}. A bare `(x, y, theta)` tuple carries no "
                "`PoseSource`, and a room-frame pose whose provenance nobody "
                "stated is the one thing `BasePose` exists to make impossible."
            )

    def proprio(self) -> ProprioState:
        """Narrow to Layer A. The only supported way to feed the envelope."""
        return ProprioState(t=self.t, q=self.q, qd=self.qd, base_vel=self.base_vel)
