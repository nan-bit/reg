"""The world the scenarios happen in. **Layer B, in its entirety.**"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
from shapely.geometry import Point, Polygon, box

from reg.types import Limits, LimitSource, Obstacle


@dataclass(frozen=True)
class Room:
    """Rectangular bounds. Frozen — it reaches the record, so it cannot move."""

    x_min: float
    y_min: float
    x_max: float
    y_max: float

    def __post_init__(self) -> None:
        if not self.x_max > self.x_min:
            raise ValueError(
                f"room x_max ({self.x_max}) must exceed x_min ({self.x_min}); "
                "a room with no width is not a degenerate case worth supporting."
            )
        if not self.y_max > self.y_min:
            raise ValueError(
                f"room y_max ({self.y_max}) must exceed y_min ({self.y_min}); "
                "a room with no height is not a degenerate case worth supporting."
            )

    @property
    def polygon(self) -> Polygon:
        return box(self.x_min, self.y_min, self.x_max, self.y_max)

    def contains_circle(self, cx: float, cy: float, radius: float) -> bool:
        """Whether a disc of `radius` at `(cx, cy)` lies wholly inside the room."""
        return (
            cx - radius >= self.x_min
            and cx + radius <= self.x_max
            and cy - radius >= self.y_min
            and cy + radius <= self.y_max
        )


@dataclass(frozen=True)
class RoomExcursion:
    """A robot standing somewhere, and the wall it does not fit inside."""

    wall: str
    wall_value: float
    overshoot_m: float
    base_overshoot_m: float
    radius_m: float
    base_xy: tuple[float, float]

    @property
    def base_outside(self) -> bool:
        """Whether the base itself crossed the wall, rather than only its reach."""
        return self.base_overshoot_m > 0.0

    def describe(self) -> str:
        """One sentence naming which part of the robot left the room, and where."""
        x, y = self.base_xy
        if self.base_outside:
            return (
                f"the base itself is outside the room — it is at ({x:.4f}, "
                f"{y:.4f}), {self.base_overshoot_m:.4f} m past {self.wall}="
                f"{self.wall_value}, and the {self.radius_m:.4f} m disc its body "
                f"can occupy crosses that wall by {self.overshoot_m:.4f} m"
            )
        return (
            f"the base is at ({x:.4f}, {y:.4f}) and inside the room, but the "
            f"{self.radius_m:.4f} m disc its body can occupy crosses {self.wall}="
            f"{self.wall_value} by {self.overshoot_m:.4f} m — the arm sweeps out "
            "of the room even though the base does not"
        )


@dataclass(frozen=True)
class World:
    """Room, static obstacles, robot limits, human size. All Layer B except the"""

    room: Room
    obstacles: tuple[Obstacle, ...]
    limits: Limits
    human_radius: float

    def __post_init__(self) -> None:
        if not self.human_radius > 0.0:
            raise ValueError(
                f"human_radius is {self.human_radius}; a human of zero extent "
                "can never contact anything and would make the contact "
                "scenarios silently vacuous."
            )
        if not isinstance(self.obstacles, tuple):
            raise TypeError(
                "World.obstacles must be a tuple. A list is mutable, and an "
                "audit record that can be edited after the fact is not evidence."
            )
        seen: set[str] = set()
        for obs in self.obstacles:
            if obs.entity_id in seen:
                raise ValueError(
                    f"duplicate entity_id {obs.entity_id!r}. Entity ids key every "
                    "edge in the evidence graph; two entities sharing one would "
                    "merge two histories into an answer about neither."
                )
            seen.add(obs.entity_id)
            if not self.room.contains_circle(obs.cx, obs.cy, obs.radius):
                raise ValueError(
                    f"obstacle {obs.entity_id!r} at ({obs.cx}, {obs.cy}) r={obs.radius} "
                    f"is not wholly inside the room {self.room}."
                )

    @property
    def max_reach(self) -> float:
        """Furthest point of the robot body from the base, arm fully extended."""
        return float(np.sum(self.limits.link_lengths) + self.limits.link_radius)

    def room_excursion(
        self, x: float, y: float, *, slack: float
    ) -> RoomExcursion | None:
        """How the robot standing at `(x, y)` fails to fit in the room, or `None`."""
        for name, value in (("x", x), ("y", y), ("slack", slack)):
            if not np.isfinite(float(value)):
                raise ValueError(
                    f"room_excursion: {name} is {value!r}, which is not finite. A "
                    "non-finite coordinate compares false against every wall, so "
                    "the robot would be reported as inside a room it has no "
                    "position in."
                )
        if float(slack) < 0.0:
            raise ValueError(
                f"room_excursion: slack is {slack!r}. A negative slack shrinks the "
                "robot, which would pass a fixture that does not fit."
            )
        x, y = float(x), float(y)
        radius = self.max_reach + float(slack)
        room = self.room
        crossings = (
            ("x_min", room.x_min, room.x_min - (x - radius), room.x_min - x),
            ("x_max", room.x_max, (x + radius) - room.x_max, x - room.x_max),
            ("y_min", room.y_min, room.y_min - (y - radius), room.y_min - y),
            ("y_max", room.y_max, (y + radius) - room.y_max, y - room.y_max),
        )
        wall, wall_value, overshoot, base_overshoot = max(
            crossings, key=lambda crossing: crossing[2]
        )
        if overshoot <= 0.0:
            return None
        return RoomExcursion(
            wall=wall,
            wall_value=float(wall_value),
            overshoot_m=float(overshoot),
            base_overshoot_m=float(base_overshoot),
            radius_m=float(radius),
            base_xy=(x, y),
        )

    def human_polygon(self, pos: np.ndarray) -> Polygon:
        """The human as a disc at `pos`. Layer B: ground truth from the sim."""
        if len(pos) != 2:
            raise ValueError(f"human position must be planar (2 values), got {len(pos)}")
        return Point(float(pos[0]), float(pos[1])).buffer(self.human_radius)


ROOM = Room(x_min=-2.0, y_min=-1.5, x_max=3.0, y_max=2.0)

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

OBSTACLES: tuple[Obstacle, ...] = (
    Obstacle(entity_id="obs_crate", kind="crate", cx=1.6, cy=1.2, radius=0.25),
    Obstacle(entity_id="obs_pillar", kind="pillar", cx=-1.2, cy=0.9, radius=0.30),
    Obstacle(entity_id="obs_pallet", kind="pallet", cx=2.2, cy=-0.8, radius=0.20),
)

HUMAN_RADIUS = 0.25

DEMO_WORLD = World(
    room=ROOM,
    obstacles=OBSTACLES,
    limits=LIMITS,
    human_radius=HUMAN_RADIUS,
)
