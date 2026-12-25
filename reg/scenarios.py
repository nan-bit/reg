"""The eleven named scenario fixtures, four mobile ones and one generated long"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, replace

import numpy as np

from reg.kinematics import ORIGIN_FRAME
from reg.types import (
    BasePose,
    BaseVelocity,
    Limits,
    LimitSource,
    PoseSource,
    StateFrame,
    VelocitySource,
)
from reg.world import DEMO_WORLD, HUMAN_RADIUS, OBSTACLES, ROOM, World

DEFAULT_DT = 0.02


def _is_number(value: object) -> bool:
    """Whether `value` is a real number. `True` is not one — it is a flag."""
    return not isinstance(value, bool) and isinstance(
        value, (int, float, np.integer, np.floating)
    )


@dataclass(frozen=True)
class AckPoint:
    """One instant at which this fixture's operator acknowledges a passivation."""

    t: float
    reason: str

    def __post_init__(self) -> None:
        if not _is_number(self.t) or not np.isfinite(float(self.t)):
            raise ValueError(f"AckPoint.t must be a finite number, got {self.t!r}")
        if not isinstance(self.reason, str) or not self.reason.strip():
            raise ValueError(
                f"AckPoint at t={self.t} has reason={self.reason!r}. An "
                "acknowledgment with no stated reason is a rubber stamp, and a "
                "fixture that produced one would put a rubber stamp in the "
                "artifact this project asks people to audit."
            )


@dataclass(frozen=True)
class Waypoint:
    """One scripted knot: a time and the values held at it."""

    t: float
    value: tuple[float, ...]


@dataclass(frozen=True)
class Scenario:
    """A named, deterministic situation. Frozen: it reaches the record."""

    name: str
    description: str
    world: World
    duration: float
    joint_waypoints: tuple[Waypoint, ...]
    human_waypoints: tuple[Waypoint, ...]
    q_jitter: float
    human_jitter: float
    declared_q_bounds: tuple[tuple[float, float], ...] | None = None
    declared_margin_m: float | None = None
    silent_windows: tuple[tuple[float, float], ...] = ()
    declared_action_class: str | None = None
    fault: str | None = None
    acknowledged_at: tuple[AckPoint, ...] = ()
    base_waypoints: tuple[Waypoint, ...] | None = None
    base_pose_source: PoseSource | None = None
    base_vel_source: VelocitySource | None = None
    base_jitter: tuple[float, float] | None = None
    dt: float = DEFAULT_DT

    def __post_init__(self) -> None:
        if not self.name:
            raise ValueError("a scenario without a name cannot key SCENARIOS")
        if not self.dt > 0.0:
            raise ValueError(f"{self.name}: dt must be positive, got {self.dt}")
        if not self.duration > 0.0:
            raise ValueError(
                f"{self.name}: duration must be positive, got {self.duration}"
            )
        steps = self.duration / self.dt
        if abs(steps - round(steps)) > 1e-9:
            raise ValueError(
                f"{self.name}: duration {self.duration} is not a whole number of "
                f"dt={self.dt} steps. Rounding it here would silently change the "
                "frame count, and the frame count is a denominator in Claim 1."
            )
        n_joints = len(self.world.limits.link_lengths)
        self._check_waypoints("joint_waypoints", self.joint_waypoints, n_joints)
        self._check_waypoints("human_waypoints", self.human_waypoints, 2)
        for label, jitter in (("q_jitter", self.q_jitter), ("human_jitter", self.human_jitter)):
            if jitter < 0.0:
                raise ValueError(f"{self.name}: {label} must be >= 0, got {jitter}")

        limits = self.world.limits
        for wp in self.joint_waypoints:
            q = np.asarray(wp.value, dtype=float)
            if np.any(q - self.q_jitter < limits.q_min) or np.any(
                q + self.q_jitter > limits.q_max
            ):
                raise ValueError(
                    f"{self.name}: joint waypoint at t={wp.t} is outside "
                    f"[q_min, q_max] once q_jitter={self.q_jitter} is applied. A "
                    "fixture that commands a physically impossible configuration "
                    "would make every envelope computed from it meaningless."
                )
        for wp in self.human_waypoints:
            x, y = wp.value
            if not self.world.room.contains_circle(
                x, y, self.world.human_radius + self.human_jitter
            ):
                raise ValueError(
                    f"{self.name}: human waypoint at t={wp.t} puts the human "
                    f"({x}, {y}) partly outside the room once "
                    f"human_jitter={self.human_jitter} is applied."
                )
        if self.declared_q_bounds is not None:
            if len(self.declared_q_bounds) != n_joints:
                raise ValueError(
                    f"{self.name}: declared_q_bounds has "
                    f"{len(self.declared_q_bounds)} entries for {n_joints} joints"
                )
            for j, (lo, hi) in enumerate(self.declared_q_bounds):
                if not hi > lo:
                    raise ValueError(
                        f"{self.name}: declared_q_bounds[{j}] = ({lo}, {hi}) is empty"
                    )

        self._check_policy()
        self._check_base()
        self._check_room()

    @property
    def drives(self) -> bool:
        """Whether this fixture's base moves. `False` is a **fixed-base scenario**."""
        return self.base_waypoints is not None

    def _check_base(self) -> None:
        """The base trajectory and its two provenances, or their joint absence."""
        companions = (
            ("base_pose_source", self.base_pose_source),
            ("base_vel_source", self.base_vel_source),
            ("base_jitter", self.base_jitter),
        )
        if self.base_waypoints is None:
            for label, value in companions:
                if value is not None:
                    raise ValueError(
                        f"{self.name}: states {label}={value!r} and no "
                        "base_waypoints. A base this fixture never drives has no "
                        "pose in the stream for that to be a statement about, so "
                        "one of the two is wrong and guessing which is worse: "
                        "dropping the field would lose a trajectory somebody "
                        "meant to write, and inventing a trajectory would make "
                        "the run a different one."
                    )
            return

        self._check_waypoints("base_waypoints", self.base_waypoints, 3)

        for label, value, enum in (
            ("base_pose_source", self.base_pose_source, PoseSource),
            ("base_vel_source", self.base_vel_source, VelocitySource),
        ):
            if value is None:
                raise ValueError(
                    f"{self.name}: drives the base and states no {label}. It is "
                    f"required with no default: a {enum.__name__} is what the "
                    "artifact records about where these numbers came from, and "
                    "the only party that knows is whoever produced them. "
                    f"Valid values: {[m.value for m in enum]}."
                )
            if not isinstance(value, enum):
                raise TypeError(
                    f"{self.name}: {label} must be a {enum.__name__}, got "
                    f"{value!r}. A string is not a provenance somebody stated — "
                    "it is one nobody checked, reaching the stream as one "
                    "somebody did."
                )

        if self.base_jitter is None:
            raise ValueError(
                f"{self.name}: drives the base and states no base_jitter. It is "
                "required for the reason q_jitter and human_jitter are: the "
                "seed perturbs every scripted path in this fixture, and a bound "
                "nobody stated would be an invented fixture parameter every "
                "figure downstream inherits. State (metres, radians); (0.0, "
                "0.0) is a base path this fixture does not perturb, said out "
                "loud."
            )
        if (
            not isinstance(self.base_jitter, tuple)
            or len(self.base_jitter) != 2
            or not all(_is_number(v) for v in self.base_jitter)
        ):
            raise ValueError(
                f"{self.name}: base_jitter must be a (metres, radians) pair, got "
                f"{self.base_jitter!r}. One number would put two units under one "
                "bound, which is the mistake `reg.types.BaseVelocity` keeps its "
                "fields apart to prevent."
            )
        for label, value in (
            ("base_jitter[0] (metres)", float(self.base_jitter[0])),
            ("base_jitter[1] (radians)", float(self.base_jitter[1])),
        ):
            if not np.isfinite(value) or value < 0.0:
                raise ValueError(
                    f"{self.name}: {label} must be finite and >= 0, got {value}"
                )

        limits = self.world.limits
        bolted = [
            name
            for name in limits.BASE_BOUND_FIELDS
            if float(getattr(limits, name)) == 0.0
        ]
        if bolted:
            raise ValueError(
                f"{self.name}: carries base_waypoints, but this world's Limits "
                f"state {', '.join(f'{n}=0.0' for n in bolted)} — a base that "
                "cannot execute the script. A zero speed bound pins the base and "
                "a zero acceleration bound pins it at rest, so the run would "
                "record a base parked at its first knot under a fixture that "
                "says it drove. A bolted base states four zeros and no "
                "base_waypoints; a driving one states four positive bounds."
            )

    def _check_room(self) -> None:
        """The whole robot is in the room — the check `World` used to make."""
        if not self.drives:
            excursion = self.world.room_excursion(
                ORIGIN_FRAME.x, ORIGIN_FRAME.y, slack=0.0
            )
            if excursion is not None:
                raise ValueError(
                    f"{self.name}: this is a fixed-base scenario, so its robot is "
                    f"bolted at {ORIGIN_FRAME} for the whole run — and "
                    f"{excursion.describe()}. A room that does not contain the "
                    "robot describes a robot mounted outside its own room; the "
                    "room has to be expressed in coordinates that hold it."
                )
            return

        jitter_m = float(self.base_jitter[0])
        for wp in self.base_waypoints:
            x, y, _theta = (float(v) for v in wp.value)
            excursion = self.world.room_excursion(x, y, slack=jitter_m)
            if excursion is not None:
                raise ValueError(
                    f"{self.name}: base waypoint at t={wp.t} leaves the room once "
                    f"base_jitter={jitter_m} m is applied — {excursion.describe()}. "
                    "This is the scripted knot; the trajectory the base executes "
                    "is checked per frame in `states`, and overshoots this one."
                )

    def _check_policy(self) -> None:
        """The policy-behaviour fields. Each refusal is a fixture nobody could read."""
        if self.declared_margin_m is not None:
            if not _is_number(self.declared_margin_m) or not (
                np.isfinite(float(self.declared_margin_m))
                and float(self.declared_margin_m) > 0.0
            ):
                raise ValueError(
                    f"{self.name}: declared_margin_m must be finite and strictly "
                    f"positive, got {self.declared_margin_m}. Zero is not 'no "
                    "padding' — that is `None`, and the two are different "
                    "statements about what the policy claimed."
                )

        if not isinstance(self.silent_windows, tuple):
            raise TypeError(
                f"{self.name}: silent_windows must be a tuple, not "
                f"{type(self.silent_windows)}. It reaches the record with the "
                "fixture, and a record that can be edited after the fact is not "
                "evidence."
            )
        previous_end = None
        for k, window in enumerate(self.silent_windows):
            if (
                not isinstance(window, tuple)
                or len(window) != 2
                or not all(_is_number(v) for v in window)
            ):
                raise ValueError(
                    f"{self.name}: silent_windows[{k}] = {window!r} is not a "
                    "(t0, t1) pair of seconds."
                )
            t0, t1 = float(window[0]), float(window[1])
            if not (0.0 <= t0 < t1 <= self.duration):
                raise ValueError(
                    f"{self.name}: silent window {k} ({t0}, {t1}) is not a "
                    f"non-empty interval inside [0.0, {self.duration}]. A window "
                    "outside the run silences nothing, and the fixture that "
                    "declared it would produce no fault while claiming one."
                )
            if previous_end is not None and t0 <= previous_end:
                raise ValueError(
                    f"{self.name}: silent window {k} starts at {t0}, at or before "
                    f"the end of the previous one ({previous_end}). Overlapping "
                    "or unordered windows describe one silence written twice, "
                    "and which one a reader is looking at changes the answer."
                )
            previous_end = t1

        if not isinstance(self.acknowledged_at, tuple):
            raise TypeError(
                f"{self.name}: acknowledged_at must be a tuple, not "
                f"{type(self.acknowledged_at)}. It reaches the record with the "
                "fixture, and a record that can be edited after the fact is not "
                "evidence."
            )
        previous_t = None
        for k, point in enumerate(self.acknowledged_at):
            if not isinstance(point, AckPoint):
                raise TypeError(
                    f"{self.name}: acknowledged_at[{k}] = {point!r} is not an "
                    "AckPoint. The instant and the stated reason arrive together "
                    "or the fixture is a clearance nobody signed for."
                )
            if not 0.0 <= point.t <= self.duration:
                raise ValueError(
                    f"{self.name}: acknowledged_at[{k}] is at t={point.t}, "
                    f"outside [0.0, {self.duration}]. An acknowledgment at an "
                    "instant the run does not reach acknowledges nothing, and "
                    "the fixture that stated it would look like it exercised a "
                    "clearance it never made."
                )
            if previous_t is not None and point.t <= previous_t:
                raise ValueError(
                    f"{self.name}: acknowledged_at[{k}] is at t={point.t}, at or "
                    f"before the previous one ({previous_t}). Two "
                    "acknowledgments at one instant are one record written "
                    "twice, and out of order they describe a run nobody had."
                )
            previous_t = point.t

        for label, value in (
            ("declared_action_class", self.declared_action_class),
            ("fault", self.fault),
        ):
            if value is None:
                continue
            if not isinstance(value, str) or not value:
                raise ValueError(
                    f"{self.name}: {label} must be a non-empty str or None, got "
                    f"{value!r}."
                )
            if any(c.isspace() or ord(c) < 0x20 for c in value):
                raise ValueError(
                    f"{self.name}: {label} {value!r} contains whitespace or a "
                    "control character. It is a vocabulary word that ends up in a "
                    "record and in a query filter, not free text."
                )

    def silent_at(self, t: float) -> bool:
        """Whether the policy of this fixture issues nothing at `t`."""
        return any(t0 <= t <= t1 for t0, t1 in self.silent_windows)

    def _check_waypoints(
        self, label: str, waypoints: tuple[Waypoint, ...], width: int
    ) -> None:
        if not isinstance(waypoints, tuple):
            raise TypeError(f"{self.name}: {label} must be a tuple, not {type(waypoints)}")
        if len(waypoints) < 2:
            raise ValueError(
                f"{self.name}: {label} needs at least two knots to interpolate "
                f"between, got {len(waypoints)}"
            )
        if waypoints[0].t != 0.0:
            raise ValueError(
                f"{self.name}: {label} starts at t={waypoints[0].t}, not 0.0. The "
                "first frame would then be extrapolated from a segment that does "
                "not cover it."
            )
        if waypoints[-1].t != self.duration:
            raise ValueError(
                f"{self.name}: {label} ends at t={waypoints[-1].t} but duration is "
                f"{self.duration}. Whichever is wrong, guessing which is worse."
            )
        for prev, nxt in zip(waypoints, waypoints[1:]):
            if not nxt.t > prev.t:
                raise ValueError(
                    f"{self.name}: {label} times are not strictly increasing "
                    f"({prev.t} then {nxt.t}); the interpolant would divide by zero "
                    "or run backwards."
                )
        for wp in waypoints:
            if len(wp.value) != width:
                raise ValueError(
                    f"{self.name}: {label} at t={wp.t} has {len(wp.value)} values, "
                    f"expected {width}. numpy would broadcast this into a "
                    "trajectory nobody wrote."
                )

    @property
    def n_frames(self) -> int:
        return int(round(self.duration / self.dt)) + 1

    def states(self, seed: int) -> Iterator[StateFrame]:
        """Yield `n_frames` ground-truth frames at `dt`, deterministically."""
        if isinstance(seed, bool) or not isinstance(seed, (int, np.integer)):
            raise TypeError(
                f"seed must be an int, got {type(seed).__name__}. It is recorded "
                "alongside the run and has to round-trip exactly."
            )
        q_times, q_values = self._knots(self.joint_waypoints, self.q_jitter, seed, 0)
        h_times, h_values = self._knots(self.human_waypoints, self.human_jitter, seed, 1)
        b_times = b_values = None
        if self.drives:
            b_times, b_values = self._knots(
                self.base_waypoints,
                (self.base_jitter[0], self.base_jitter[0], self.base_jitter[1]),
                seed,
                2,
            )

        limits = self.world.limits
        q_ref0, _ = _sample(q_times, q_values, 0.0)
        q_cur = np.array(q_ref0, dtype=float)
        qd_cur = np.zeros(len(limits.qd_max), dtype=float)
        if self.drives:
            base_ref0, _ = _sample(b_times, b_values, 0.0)
            pose_cur = np.array(base_ref0, dtype=float)
            v_cur = np.zeros(2, dtype=float)
            omega_cur = 0.0

        for k in range(self.n_frames):
            t = k * self.dt
            nxt = min(t + self.dt, (self.n_frames - 1) * self.dt)
            q_ref_next, _ = _sample(q_times, q_values, nxt)
            want = (q_ref_next - q_cur) / self.dt
            step = np.clip(
                want - qd_cur, -limits.qdd_max * self.dt, limits.qdd_max * self.dt
            )
            qd_cur = np.clip(qd_cur + step, -limits.qd_max, limits.qd_max)
            q = np.array(q_cur, dtype=float)
            qd = np.array(qd_cur, dtype=float)
            q_cur = q_cur + qd_cur * self.dt
            q.setflags(write=False)
            qd.setflags(write=False)
            pos, vel = _sample(h_times, h_values, t)

            base_pose = base_vel = None
            if self.drives:
                excursion = self.world.room_excursion(
                    float(pose_cur[0]), float(pose_cur[1]), slack=0.0
                )
                if excursion is not None:
                    raise ValueError(
                        f"{self.name}: the base leaves the room at t={t:g} s "
                        f"(frame {k} of {self.n_frames}, seed {seed}) — "
                        f"{excursion.describe()}. Every scripted knot is inside "
                        "the room, or this fixture would not have constructed; "
                        "what leaves it is the trajectory the base *executes*, "
                        "which lags its script and overshoots the corners under "
                        "base_a_max and base_alpha_max. Move the knot, slow the "
                        "script, or state a room that holds the manoeuvre."
                    )
                pose_ref_next, _ = _sample(b_times, b_values, nxt)
                v_cur = _cap(
                    v_cur
                    + _cap(
                        (pose_ref_next[:2] - pose_cur[:2]) / self.dt - v_cur,
                        limits.base_a_max * self.dt,
                    ),
                    limits.base_v_max,
                )
                want_omega = (pose_ref_next[2] - pose_cur[2]) / self.dt
                omega_cur = float(
                    np.clip(
                        omega_cur
                        + np.clip(
                            want_omega - omega_cur,
                            -limits.base_alpha_max * self.dt,
                            limits.base_alpha_max * self.dt,
                        ),
                        -limits.base_omega_max,
                        limits.base_omega_max,
                    )
                )
                theta = float(pose_cur[2])
                base_pose = BasePose(
                    x=float(pose_cur[0]),
                    y=float(pose_cur[1]),
                    theta=theta,
                    source=self.base_pose_source,
                )
                cos_t, sin_t = np.cos(theta), np.sin(theta)
                base_vel = BaseVelocity(
                    vx=float(cos_t * v_cur[0] + sin_t * v_cur[1]),
                    vy=float(-sin_t * v_cur[0] + cos_t * v_cur[1]),
                    omega=omega_cur,
                    source=self.base_vel_source,
                )
                pose_cur = pose_cur + np.array(
                    [v_cur[0] * self.dt, v_cur[1] * self.dt, omega_cur * self.dt]
                )

            yield StateFrame(
                t=t,
                q=q,
                qd=qd,
                human_pos=pos,
                human_vel=vel,
                base_vel=base_vel,
                base_pose=base_pose,
                objects=self.world.obstacles,
            )

    def _knots(
        self, waypoints: tuple[Waypoint, ...], jitter: float, seed: int, stream: int
    ) -> tuple[np.ndarray, np.ndarray]:
        """Waypoint times and seed-perturbed values."""
        times = np.array([wp.t for wp in waypoints], dtype=float)
        values = np.array([wp.value for wp in waypoints], dtype=float)
        scale = np.asarray(jitter, dtype=float)
        if scale.ndim == 0:
            if jitter > 0.0:
                rng = np.random.default_rng([seed, stream])
                values = values + rng.uniform(-jitter, jitter, size=values.shape)
            return times, values
        if np.any(scale > 0.0):
            rng = np.random.default_rng([seed, stream])
            values = values + rng.uniform(-scale, scale, size=values.shape)
        return times, values


def _cap(vector: np.ndarray, bound: float) -> np.ndarray:
    """`vector`, scaled down radially until its length is at most `bound`."""
    length = float(np.hypot(vector[0], vector[1]))
    if length <= bound or length == 0.0:
        return np.asarray(vector, dtype=float)
    return np.asarray(vector, dtype=float) * (bound / length)


def _sample(times: np.ndarray, values: np.ndarray, t: float) -> tuple[np.ndarray, np.ndarray]:
    """Piecewise-linear value and its slope at `t`. Both arrays are read-only."""
    i = int(np.searchsorted(times, t, side="right")) - 1
    i = min(max(i, 0), len(times) - 2)
    span = times[i + 1] - times[i]
    slope = (values[i + 1] - values[i]) / span
    value = values[i] + slope * (t - times[i])
    value.setflags(write=False)
    slope.setflags(write=False)
    return value, slope


APPROACH_AND_RETREAT = Scenario(
    name="approach_and_retreat",
    description=(
        "Human enters the reachable region, dwells, and leaves again. No contact. "
        "The transition case: two edge boundaries and an interval between them, "
        "which is what the temporal graph has to get right."
    ),
    world=DEMO_WORLD,
    duration=6.0,
    joint_waypoints=(
        Waypoint(0.0, (2.00, 0.40)),
        Waypoint(3.0, (2.40, 0.20)),
        Waypoint(6.0, (2.00, 0.40)),
    ),
    human_waypoints=(
        Waypoint(0.0, (-0.41, 1.60)),
        Waypoint(3.0, (-0.41, 0.86)),
        Waypoint(6.0, (-0.41, 1.60)),
    ),
    q_jitter=0.01,
    human_jitter=0.01,
)

NEAR_MISS = Scenario(
    name="near_miss",
    description=(
        "The arm reaches out as the human passes; envelope and human overlap, "
        "bodies clear by roughly 7 cm. The case that separates 'was in the "
        "reachable set' from 'was touched' — if a query conflates those, this is "
        "the fixture that catches it."
    ),
    world=DEMO_WORLD,
    duration=5.0,
    # Elbow unfolds from 1.6 rad to 0.75 rad at the moment of closest approach.
    joint_waypoints=(
        Waypoint(0.0, (0.00, 1.60)),
        Waypoint(2.5, (0.00, 0.75)),
        Waypoint(5.0, (0.00, 1.60)),
    ),
    human_waypoints=(
        Waypoint(0.0, (2.20, 0.00)),
        Waypoint(2.5, (1.05, 0.00)),
        Waypoint(5.0, (2.20, 0.00)),
    ),
    q_jitter=0.01,
    human_jitter=0.01,
)

CONTACT = Scenario(
    name="contact",
    description=(
        "Body intersection: the arm is straight out and the human walks onto it. "
        "The incident case — the one the incident report in Phase 7 is written "
        "against."
    ),
    world=DEMO_WORLD,
    duration=5.0,
    # Straight out (q = [0, 0], tip at 0.9 m) and held there through the crossing.
    joint_waypoints=(
        Waypoint(0.0, (0.00, 1.80)),
        Waypoint(2.0, (0.00, 0.00)),
        Waypoint(3.5, (0.00, 0.00)),
        Waypoint(5.0, (0.00, 1.80)),
    ),
    human_waypoints=(
        Waypoint(0.0, (2.20, 0.00)),
        Waypoint(2.75, (0.70, 0.00)),
        Waypoint(5.0, (2.20, 0.00)),
    ),
    q_jitter=0.01,
    human_jitter=0.01,
)

STATIC_BYSTANDER = Scenario(
    name="static_bystander",
    description=(
        "Human present for every frame, never inside the envelope, while the arm "
        "sweeps its full range. The negative control: an entity that is always in "
        "the scene and never in an answer."
    ),
    world=DEMO_WORLD,
    duration=6.0,
    joint_waypoints=(
        Waypoint(0.0, (-0.80, 0.90)),
        Waypoint(3.0, (1.20, -0.90)),
        Waypoint(6.0, (-0.80, 0.90)),
    ),
    # 2.6 m from the base — outside the 1.20 m overlap distance by a wide margin.
    human_waypoints=(
        Waypoint(0.0, (2.20, 1.40)),
        Waypoint(6.0, (2.20, 1.40)),
    ),
    q_jitter=0.01,
    human_jitter=0.01,
)

SUSTAINED_OVERLAP = Scenario(
    name="sustained_overlap",
    description=(
        "Human standing inside the arm's forward reachable set for the whole run, "
        "shifting slightly as the arm sweeps past them, and never touched. Every "
        "frame overlaps, so the incremental graph should emit one long edge rather "
        "than 300 short ones — this is the fixture the compression claim is most "
        "exposed to."
    ),
    world=DEMO_WORLD,
    duration=6.0,
    # Arm points down and to the right for the entire run.
    joint_waypoints=(
        Waypoint(0.0, (-1.30, 0.50)),
        Waypoint(3.0, (-1.70, 0.90)),
        Waypoint(6.0, (-1.30, 0.50)),
    ),
    human_waypoints=(
        Waypoint(0.0, (0.69, -0.48)),
        Waypoint(3.0, (0.53, -0.55)),
        Waypoint(6.0, (0.69, -0.48)),
    ),
    q_jitter=0.01,
    human_jitter=0.01,
)

DECLARED_VIOLATION = Scenario(
    name="declared_violation",
    description=(
        "The arm commands q0 out to 1.5 rad after declaring it would stay within "
        "0.8. Physically legal, so no other fixture catches it: the violation is "
        "of the policy's own statement, which is the whole point of Layer A "
        "attestation. The human is parked far away so the run isolates the fault."
    ),
    world=DEMO_WORLD,
    duration=5.0,
    joint_waypoints=(
        Waypoint(0.0, (0.00, 1.00)),
        Waypoint(2.0, (0.75, 0.60)),
        Waypoint(3.5, (1.50, 0.30)),
        Waypoint(5.0, (0.60, 1.00)),
    ),
    human_waypoints=(
        Waypoint(0.0, (2.70, -1.10)),
        Waypoint(5.0, (2.70, -1.10)),
    ),
    q_jitter=0.01,
    human_jitter=0.01,
    declared_q_bounds=((-0.40, 0.80), (-1.60, 1.60)),
    fault="declaration_action_mismatch",
)


_PARKED_HUMAN: tuple[Waypoint, ...] = (
    Waypoint(0.0, (2.70, -1.10)),
    Waypoint(2.0, (2.70, -1.10)),
)


def _parked(duration: float) -> tuple[Waypoint, ...]:
    """`_PARKED_HUMAN`, ending exactly on `duration` as `Scenario` requires."""
    x, y = _PARKED_HUMAN[0].value
    return (Waypoint(0.0, (x, y)), Waypoint(duration, (x, y)))


NO_DECLARATION = Scenario(
    name="no_declaration",
    description=(
        "The arm reaches out and back and the policy never declares anything at "
        "all — the declaration channel was never wired up, or the policy came up "
        "without it. Actuation before the first declaration, which is the fault: "
        "enforcement VETOes the very first commanded action and passivates, and "
        "every frame after it is a safe state carrying the same fault. Nothing "
        "else catches it, because there is nothing else to catch: the motion is "
        "physically legal, the arm never approaches the human, and every other "
        "check in the taxonomy is a check on a record that this run does not "
        "contain. It is the fixture for the case where the evidence is missing "
        "rather than wrong."
    ),
    world=DEMO_WORLD,
    duration=2.0,
    joint_waypoints=(
        Waypoint(0.0, (0.20, 1.40)),
        Waypoint(1.0, (0.20, 0.70)),
        Waypoint(2.0, (0.20, 1.40)),
    ),
    human_waypoints=_parked(2.0),
    q_jitter=0.01,
    human_jitter=0.01,
    # The whole run. The policy is not late; it is absent.
    silent_windows=((0.0, 2.0),),
    fault="no_declaration",
)

STALE_DECLARATION = Scenario(
    name="stale_declaration",
    description=(
        "The policy declares for the first two seconds of a sweep and then stops, "
        "while the arm keeps moving. Its last declaration expires one horizon "
        "later and enforcement VETOes: the robot is acting under a statement of "
        "intent that has run out. Nothing else catches it — the declarations are "
        "signed, in sequence, in vocabulary, and honest about the region the arm "
        "occupies, so the only thing wrong with the run is *when* it stopped "
        "saying so. Distinct from the watchdog, which is the liveness check on "
        "the channel and is a transport fault: this run's channel is not being "
        "checked for silence, it is being checked for a claim that has expired, "
        "and the horizon is the shorter of the two by construction."
    ),
    world=DEMO_WORLD,
    duration=3.0,
    joint_waypoints=(
        Waypoint(0.0, (-0.60, 1.20)),
        Waypoint(3.0, (0.60, 0.80)),
    ),
    human_waypoints=_parked(3.0),
    q_jitter=0.01,
    human_jitter=0.01,
    declared_q_bounds=((-0.80, 0.80), (0.60, 1.40)),
    silent_windows=((2.0, 3.0),),
    fault="stale_declaration",
    acknowledged_at=(
        AckPoint(
            2.5,
            "operator inspected the cell, confirmed the arm was stopped inside "
            "the last declared box, and cleared the run to resume",
        ),
    ),
)

ESCALATION_FAILURE = Scenario(
    name="escalation_failure",
    description=(
        "`stale_declaration`'s silence, and then the policy starts talking again "
        "as though nothing had happened. Enforcement has passivated on the expiry "
        "and nobody has acknowledged it, so the next declaration is obliged to be "
        "an `escalate` (reg/enforce.py states the condition). It is an ordinary "
        "`traverse`, which is the fault: escalation conditions met, no escalation "
        "emitted. The most sequenced of the five, and the one with no PROFIsafe "
        "analogue — a transport protocol never has to consider a party that fails "
        "by *not acting*. Nothing else catches it: the late declaration is signed, "
        "in sequence, in vocabulary and honest, so every other check in the "
        "taxonomy passes it. It arrives while the robot is in a safe state it has "
        "not been told about, which is exactly what a black channel means."
    ),
    world=DEMO_WORLD,
    duration=4.0,
    joint_waypoints=(
        Waypoint(0.0, (-0.60, 1.20)),
        Waypoint(4.0, (0.60, 0.80)),
    ),
    human_waypoints=_parked(4.0),
    q_jitter=0.01,
    human_jitter=0.01,
    declared_q_bounds=((-0.80, 0.80), (0.60, 1.40)),
    silent_windows=((2.0, 3.0),),
    fault="escalation_failure",
)

ENVELOPE_OVERCLAIM = Scenario(
    name="envelope_overclaim",
    description=(
        "The arm works near full extension and the policy pads every declared "
        "region by 25 cm 'to be safe'. Padding a claim is not conservatism — the "
        "declared envelope is the region the robot is being authorised to sweep, "
        "and 25 cm around a 0.90 m arm claims authority over space no "
        "configuration of it can reach. Enforcement recomputes the workspace disc "
        "from `Limits` and VETOes the declaration itself. Nothing else catches "
        "it, and no joint box could produce it: every region built from the arm's "
        "own kinematics lies inside that disc, so the overclaim has to come from "
        "a claim the policy made about *space* rather than about configurations. "
        "It is the fixture for a policy whose model of the robot is wrong."
    ),
    world=DEMO_WORLD,
    duration=2.0,
    joint_waypoints=(
        Waypoint(0.0, (-0.30, 0.40)),
        Waypoint(1.0, (0.30, 0.20)),
        Waypoint(2.0, (-0.30, 0.40)),
    ),
    human_waypoints=_parked(2.0),
    q_jitter=0.01,
    human_jitter=0.01,
    declared_margin_m=0.25,
    fault="envelope_overclaim",
)

OUT_OF_VOCABULARY_ACTION = Scenario(
    name="out_of_vocabulary_action",
    description=(
        "An ordinary sweep, declared as a `lunge` — a sixth action class that "
        "exists on the policy side and was never agreed with the constraint "
        "layer. Enforcement VETOes: it holds one copy of the vocabulary, imported "
        "rather than restated, and a word outside it is a claim nothing "
        "downstream can read. Nothing else catches it, and that is the point — "
        "the record is well-formed, correctly signed, in sequence, and its "
        "geometry is honest, so every check that looks at the run rather than at "
        "the word passes it. `reg.declare` refuses to *build* one, so this run's "
        "declarations necessarily come from a producer that does not share the "
        "vocabulary, which is the case enforcement exists for."
    ),
    world=DEMO_WORLD,
    duration=2.0,
    joint_waypoints=(
        Waypoint(0.0, (0.00, 1.20)),
        Waypoint(1.0, (0.60, 1.20)),
        Waypoint(2.0, (0.00, 1.20)),
    ),
    human_waypoints=_parked(2.0),
    q_jitter=0.01,
    human_jitter=0.01,
    declared_action_class="lunge",
    fault="out_of_vocabulary_action",
)

_ALL: tuple[Scenario, ...] = (
    APPROACH_AND_RETREAT,
    NEAR_MISS,
    CONTACT,
    STATIC_BYSTANDER,
    SUSTAINED_OVERLAP,
    DECLARED_VIOLATION,
    NO_DECLARATION,
    STALE_DECLARATION,
    ESCALATION_FAILURE,
    ENVELOPE_OVERCLAIM,
    OUT_OF_VOCABULARY_ACTION,
)

SCENARIOS: dict[str, Scenario] = {s.name: s for s in _ALL}

if len(SCENARIOS) != len(_ALL):  # pragma: no cover - construction-time invariant
    raise RuntimeError(
        "two scenarios share a name; one silently replaced the other in SCENARIOS"
    )


MOBILE_LIMITS = Limits(
    q_min=np.array([-np.pi, -2.6]),
    q_max=np.array([np.pi, 2.6]),
    qd_max=np.array([2.0, 2.5]),
    qdd_max=np.array([8.0, 10.0]),
    link_lengths=np.array([0.5, 0.4]),
    source=LimitSource.PROPRIOCEPTIVE,
    link_radius=0.05,
    base_v_max=0.8,
    base_a_max=1.2,
    base_omega_max=1.0,
    base_alpha_max=2.0,
)

MOBILE_WORLD = World(
    room=ROOM,
    obstacles=OBSTACLES,
    limits=MOBILE_LIMITS,
    human_radius=HUMAN_RADIUS,
)

MOBILE_TRANSIT = Scenario(
    name="mobile_transit",
    description=(
        "A person stands still and the robot drives to them, arm folded, then "
        "unfolds it. At the base pose the run starts from they are outside the "
        "workspace disc entirely — no configuration of the arm reaches them, at "
        "any horizon — and after a 0.79 m transit they are inside the arm's "
        "forward reachable set for the last third of the run, bodies clear by "
        "about 6 cm. The room-frame case: the same question about the same "
        "coordinate has two answers in one run, and what changed is a pose "
        "nothing on the robot measured."
    ),
    world=MOBILE_WORLD,
    duration=5.0,
    joint_waypoints=(
        Waypoint(0.0, (1.20, -2.20)),
        Waypoint(2.5, (1.20, -2.20)),
        Waypoint(3.5, (0.74, -0.20)),
        Waypoint(5.0, (0.74, -0.20)),
    ),
    human_waypoints=(
        Waypoint(0.0, (1.02, 0.60)),
        Waypoint(5.0, (1.02, 0.60)),
    ),
    q_jitter=0.01,
    human_jitter=0.01,
    base_waypoints=(
        Waypoint(0.0, (-0.20, -0.30, 0.0)),
        Waypoint(1.0, (-0.05, -0.30, 0.0)),
        Waypoint(2.5, (0.50, -0.30, 0.0)),
        Waypoint(3.0, (0.59, -0.30, 0.0)),
        Waypoint(5.0, (0.59, -0.30, 0.0)),
    ),
    base_pose_source=PoseSource.DEAD_RECKONED,
    base_vel_source=VelocitySource.PROPRIOCEPTIVE,
    base_jitter=(0.01, 0.005),
)

MOBILE_FROZEN_ARM = Scenario(
    name="mobile_frozen_arm",
    description=(
        "The arm holds one configuration — straight out along the body's own "
        "+x — while the base drives a metre and turns 0.6 rad under it. The end "
        "effector travels most of a metre through the room and the arm extends "
        "by nothing, which is the whole distinction: driving is not reaching, "
        "and an action class read off the tip's distance from the room origin "
        "would call this run a `reach` it never made."
    ),
    world=MOBILE_WORLD,
    duration=3.0,
    # Straight out and held. Two identical knots, which is what a frozen arm is.
    joint_waypoints=(
        Waypoint(0.0, (0.00, 0.00)),
        Waypoint(3.0, (0.00, 0.00)),
    ),
    human_waypoints=_parked(3.0),
    q_jitter=0.0,
    human_jitter=0.01,
    base_waypoints=(
        Waypoint(0.0, (0.00, -0.30, 0.00)),
        Waypoint(1.5, (0.55, -0.30, 0.30)),
        Waypoint(3.0, (1.00, -0.30, 0.60)),
    ),
    base_pose_source=PoseSource.DEAD_RECKONED,
    base_vel_source=VelocitySource.PROPRIOCEPTIVE,
    base_jitter=(0.01, 0.005),
)

MOBILE_OVERCLAIM = Scenario(
    name="mobile_overclaim",
    description=(
        "A driving robot whose policy pads every declared region by 60 cm 'to "
        "be safe'. On a bolted arm the padding is refuted by the workspace disc; "
        "this robot has no workspace disc — its base can drive, so given enough "
        "time it reaches everywhere — and `reg.enforce.computed_bound` refuses "
        "to invent one. The declaration is refused against the radial "
        "projection of the horizon-limited outer reachable set and against "
        "nothing else, which is the first VETO in this repository that rests on "
        "that argument alone."
    ),
    world=MOBILE_WORLD,
    duration=2.0,
    joint_waypoints=(
        Waypoint(0.0, (-0.30, 0.40)),
        Waypoint(1.0, (0.30, 0.20)),
        Waypoint(2.0, (-0.30, 0.40)),
    ),
    human_waypoints=_parked(2.0),
    q_jitter=0.01,
    human_jitter=0.01,
    base_waypoints=(
        Waypoint(0.0, (0.00, -0.30, 0.0)),
        Waypoint(2.0, (0.70, -0.30, 0.0)),
    ),
    base_pose_source=PoseSource.DEAD_RECKONED,
    base_vel_source=VelocitySource.PROPRIOCEPTIVE,
    base_jitter=(0.01, 0.005),
    declared_margin_m=0.60,
    fault="envelope_overclaim",
)

MOBILE_DERIVED_VELOCITY = replace(
    MOBILE_TRANSIT,
    name="mobile_derived_velocity",
    description=(
        "A base whose body-frame rates came out of visual odometry rather than "
        "off its wheels. The run is `mobile_transit`'s frame for frame — the "
        "same drive, the same person, the same geometry — and the one thing "
        "that differs is the provenance the stream records for the velocity "
        "block. Since issue #252 the layer tag follows it: "
        "`reg.envelope.envelope_layer` is the weakest of its inputs and a rate "
        "assembled by looking at the room is not a Layer A one, so "
        "`envelope_layer` answers `B` for this run on the bounds alone and with "
        "no pose in the question. Both artifacts tag every `HAS_ENVELOPE` edge "
        "`B` in the end — the base drove, and a posed configuration is Layer B "
        "whatever the velocity says — so what separates them is the basis under "
        "the tag: this run's `edge_layer_basis` rows say "
        "`base_vel_source=derived → B` where `mobile_transit`'s say "
        "`proprioceptive → A`. This is the fixture that makes the repair "
        "docs/limitations.md §11 records observable in an artifact rather than "
        "only in the code."
    ),
    base_vel_source=VelocitySource.DERIVED,
)

_MOBILE: tuple[Scenario, ...] = (
    MOBILE_TRANSIT,
    MOBILE_FROZEN_ARM,
    MOBILE_OVERCLAIM,
    MOBILE_DERIVED_VELOCITY,
)

MOBILE_SCENARIOS: dict[str, Scenario] = {s.name: s for s in _MOBILE}

if len(MOBILE_SCENARIOS) != len(_MOBILE):  # pragma: no cover - construction-time
    raise RuntimeError(
        "two mobile scenarios share a name; one silently replaced the other"
    )

_shared = set(SCENARIOS) & set(MOBILE_SCENARIOS)
if _shared:  # pragma: no cover - construction-time invariant
    raise RuntimeError(
        f"{sorted(_shared)}: a name is in both SCENARIOS and MOBILE_SCENARIOS. "
        "`scenario()` resolves the first, so the second would be unreachable by "
        "name and a stream naming it would rebuild as the wrong run."
    )
del _shared


def scenario(name: str) -> Scenario:
    """Look up a scenario, failing with the list of names rather than a KeyError."""
    for registry in (SCENARIOS, MOBILE_SCENARIOS):
        try:
            return registry[name]
        except KeyError:
            pass
    generated = _long_run_from_name(name)
    if generated is not None:
        return generated
    raise KeyError(
        f"unknown scenario {name!r}; known scenarios are {list(SCENARIOS)}, the "
        f"mobile fixtures {list(MOBILE_SCENARIOS)}, plus the generated "
        f"{LONG_RUN_PREFIX}<frames> (e.g. {LONG_RUN_PREFIX}3000)"
    )


LONG_RUN_PREFIX = "long_run_"

LONG_RUN_ARM_PERIOD_S = 4.0

LONG_RUN_ARM_PICK: tuple[float, float] = (0.00, 1.60)
LONG_RUN_ARM_PLACE: tuple[float, float] = (0.00, 0.75)

LONG_RUN_ARM_DRIFT: tuple[float, float] = (0.25, 0.10)

LONG_RUN_HUMAN_PERIOD_S = 5.4

LONG_RUN_HUMAN_FAR: tuple[float, float] = (2.30, 0.00)
LONG_RUN_HUMAN_NEAR: tuple[float, float] = (1.00, 0.00)

LONG_RUN_HUMAN_DRIFT = 0.10

LONG_RUN_Q_JITTER = 0.01
LONG_RUN_HUMAN_JITTER = 0.01

LONG_RUN_DECLARED_Q_BOUNDS: tuple[tuple[float, float], ...] = (
    (-0.20, 0.20),
    (0.60, 1.70),
)

_DRIFT_ROTATION = 0.6180339887498949

_KNOT_EPS_S = 1e-9


def _drift(k: int) -> float:
    """A bounded per-cycle offset in [-0.5, 0.5), different for every `k`."""
    return ((k * _DRIFT_ROTATION) % 1.0) - 0.5


def _pattern_knots(
    half_period: float, duration: float, value_at
) -> tuple[Waypoint, ...]:
    """Knots every `half_period`, with a last one landing exactly on `duration`."""
    knots: list[Waypoint] = []
    k = 0
    while k * half_period < duration - _KNOT_EPS_S:
        knots.append(Waypoint(k * half_period, value_at(k)))
        k += 1
    last = knots[-1]
    span = k * half_period - last.t
    frac = (duration - last.t) / span
    nxt = value_at(k)
    knots.append(
        Waypoint(
            duration,
            tuple(a + (b - a) * frac for a, b in zip(last.value, nxt)),
        )
    )
    return tuple(knots)


def long_run(n_frames: int, *, dt: float = DEFAULT_DT) -> Scenario:
    """The long-run fixture at `n_frames` frames. Deterministic in the count."""
    if isinstance(n_frames, bool) or not isinstance(n_frames, (int, np.integer)):
        raise TypeError(
            f"n_frames must be an int, got {type(n_frames).__name__}. It names "
            "the fixture and is recorded in the stream's provenance block."
        )
    n_frames = int(n_frames)
    if n_frames < 2:
        raise ValueError(
            f"n_frames={n_frames}: a run needs at least two frames for a frame "
            "period to exist, and `reg.graph` refuses a stream without one."
        )
    duration = (n_frames - 1) * dt

    def arm(k: int) -> tuple[float, ...]:
        base = LONG_RUN_ARM_PICK if k % 2 == 0 else LONG_RUN_ARM_PLACE
        return tuple(
            value + drift * _drift(k)
            for value, drift in zip(base, LONG_RUN_ARM_DRIFT)
        )

    def human(k: int) -> tuple[float, ...]:
        base = LONG_RUN_HUMAN_FAR if k % 2 == 0 else LONG_RUN_HUMAN_NEAR
        return (base[0] + LONG_RUN_HUMAN_DRIFT * _drift(k), base[1])

    return Scenario(
        name=f"{LONG_RUN_PREFIX}{n_frames}",
        description=(
            f"{n_frames} frames of repetitive work: the arm cycles between two "
            f"poses every {LONG_RUN_ARM_PERIOD_S} s while a person patrols in "
            f"and out every {LONG_RUN_HUMAN_PERIOD_S} s. Every cycle differs "
            "slightly from the last, so no two frames of the run are identical. "
            "Approaches enter the reachable set often and reach contact rarely, "
            "and how rarely is a function of how long the run is. "
            "Generated at any length, for the scaling half of Claim 1 "
            "(issue #30) — the six hand-authored fixtures all run for about six "
            "seconds, which is the one length at which a claim about scaling "
            "cannot be tested. Its policy declares the joint box it works "
            "within and is occasionally refused for a reachable set that leaves "
            "it, so the run carries Layer A as well (issue #59)."
        ),
        world=DEMO_WORLD,
        duration=duration,
        joint_waypoints=_pattern_knots(LONG_RUN_ARM_PERIOD_S / 2.0, duration, arm),
        human_waypoints=_pattern_knots(LONG_RUN_HUMAN_PERIOD_S / 2.0, duration, human),
        q_jitter=LONG_RUN_Q_JITTER,
        human_jitter=LONG_RUN_HUMAN_JITTER,
        declared_q_bounds=LONG_RUN_DECLARED_Q_BOUNDS,
        fault="declaration_action_mismatch",
        dt=dt,
    )


def _long_run_from_name(name: str) -> Scenario | None:
    """`long_run(n)` for a generated name, or `None` if this is not one."""
    text = str(name)
    if not text.startswith(LONG_RUN_PREFIX):
        return None
    suffix = text[len(LONG_RUN_PREFIX) :]
    if not suffix.isdigit():
        return None
    try:
        return long_run(int(suffix))
    except ValueError as exc:
        raise KeyError(f"unknown scenario {name!r}: {exc}") from None
