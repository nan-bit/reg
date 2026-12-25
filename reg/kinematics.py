"""Planar arm forward kinematics. Layer A."""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np
from shapely.geometry import LineString, Polygon

from reg.types import Limits, ProprioState

__all__ = [
    "BaseFrame",
    "ORIGIN_FRAME",
    "forward_kinematics",
    "link_polygons",
    "clamp_to_limits",
]


@dataclass(frozen=True)
class BaseFrame:
    """The frame the arm's links are measured from. Layer A, and it is a *frame*."""

    x: float
    y: float
    theta: float

    def __post_init__(self) -> None:
        for name in ("x", "y", "theta"):
            raw = getattr(self, name)
            if isinstance(raw, (str, bytes)):
                raise TypeError(
                    f"BaseFrame.{name} must be a number, got {raw!r}. A string "
                    "that happens to parse as one is not a coordinate somebody "
                    "stated."
                )
            try:
                value = float(raw)
            except (TypeError, ValueError) as exc:
                raise TypeError(
                    f"BaseFrame.{name} must be a number, got {raw!r}. It places "
                    "the whole arm, and something that is not a number does not "
                    "place anything."
                ) from exc
            if not math.isfinite(value):
                raise ValueError(
                    f"BaseFrame.{name} is {raw!r}, which is not finite. A "
                    "non-finite base frame propagates into every link segment "
                    "and every polygon downstream as an empty or invalid "
                    "geometry, which reads as 'no reachable area' rather than "
                    "as the fault it is."
                )
            object.__setattr__(self, name, value)


ORIGIN_FRAME = BaseFrame(x=0.0, y=0.0, theta=0.0)


def _base_frame(base: BaseFrame, argname: str = "base") -> BaseFrame:
    """Accept a `BaseFrame` and nothing else — in particular not a `BasePose`."""
    if not isinstance(base, BaseFrame):
        raise TypeError(
            f"{argname} must be a BaseFrame, got {type(base).__name__}. "
            "Kinematics is Layer A: the frame it measures the links from is one "
            "the caller states, not a pose read from anywhere. A "
            "`reg.types.BasePose` is refused here even though it has the same "
            "three fields — it is a room-frame pose and therefore Layer B "
            "(docs/sufficiency.md §5.6), and transforming the arm by one would "
            "produce a room-frame region wearing a Layer A tag. A bolted-down "
            "arm passes `reg.kinematics.ORIGIN_FRAME`."
        )
    return base


def _vector(value: ProprioState | np.ndarray, field: str, n: int, argname: str) -> np.ndarray:
    """Coerce a Layer A joint vector, or refuse."""
    if isinstance(value, ProprioState):
        arr = np.asarray(getattr(value, field), dtype=float)
    elif isinstance(value, (np.ndarray, list, tuple)):
        arr = np.asarray(value, dtype=float)
    else:
        raise TypeError(
            f"{argname} must be a ProprioState or an array of joint values, got "
            f"{type(value).__name__}. Kinematics is Layer A: it takes "
            "proprioception and actuation limits and nothing that names the "
            "world. If you are holding a StateFrame, call .proprio() first — "
            "that narrowing is the enforcement mechanism, not a formality."
        )

    if arr.ndim != 1:
        raise ValueError(
            f"{argname} must be one-dimensional, got shape {arr.shape}."
        )
    if arr.shape[0] != n:
        raise ValueError(
            f"{argname} has {arr.shape[0]} entries but there are {n} links. "
            "A mismatch here would be silently broadcast by numpy into a "
            "configuration nobody wrote."
        )
    if not np.all(np.isfinite(arr)):
        raise ValueError(
            f"{argname} contains a non-finite value: {arr!r}. Non-finite joint "
            "state propagates into every polygon downstream as an empty or "
            "invalid geometry, which reads as 'no reachable area' rather than "
            "as the fault it is."
        )
    return arr


def _link_lengths(limits: Limits) -> np.ndarray:
    """The link lengths, checked. Zero-length links are a fault, not a corner."""
    lengths = np.asarray(limits.link_lengths, dtype=float)
    if lengths.ndim != 1 or lengths.shape[0] == 0:
        raise ValueError(
            f"limits.link_lengths must be a non-empty 1-D array, got shape "
            f"{lengths.shape}."
        )
    if not np.all(np.isfinite(lengths)) or np.any(lengths <= 0.0):
        raise ValueError(
            f"limits.link_lengths must all be finite and strictly positive, got "
            f"{lengths!r}. A zero-length link buffers to an empty polygon, which "
            "would silently remove a piece of the robot's body from every "
            "separation and envelope computation built on this."
        )
    return lengths


def forward_kinematics(
    q: ProprioState | np.ndarray, limits: Limits, base: BaseFrame
) -> list[tuple[np.ndarray, np.ndarray]]:
    """Link segments for configuration `q`, measured from `base`."""
    lengths = _link_lengths(limits)
    base = _base_frame(base)
    angles = base.theta + np.cumsum(_vector(q, "q", lengths.shape[0], "q"))

    xs = np.concatenate(([base.x], base.x + np.cumsum(lengths * np.cos(angles))))
    ys = np.concatenate(([base.y], base.y + np.cumsum(lengths * np.sin(angles))))

    return [
        (np.array([xs[i], ys[i]]), np.array([xs[i + 1], ys[i + 1]]))
        for i in range(lengths.shape[0])
    ]


def link_polygons(
    q: ProprioState | np.ndarray, limits: Limits, base: BaseFrame
) -> list[Polygon]:
    """The robot's body in configuration `q`, measured from `base`: one polygon"""
    radius = float(limits.link_radius)
    if not np.isfinite(radius) or radius <= 0.0:
        raise ValueError(
            f"limits.link_radius must be finite and strictly positive, got "
            f"{limits.link_radius!r}. A non-positive radius buffers each link to "
            "an empty polygon — a robot with no body, which every intersection "
            "test downstream would report as clear."
        )
    return [
        LineString([start, end]).buffer(radius, cap_style="flat")
        for start, end in forward_kinematics(q, limits, base)
    ]


def clamp_to_limits(
    q: ProprioState | np.ndarray,
    qd: ProprioState | np.ndarray,
    limits: Limits,
) -> tuple[np.ndarray, np.ndarray]:
    """Clip `(q, qd)` into the box the robot is actually capable of."""
    n = _link_lengths(limits).shape[0]
    q_arr = _vector(q, "q", n, "q")
    qd_arr = _vector(qd, "qd", n, "qd")

    q_min = np.asarray(limits.q_min, dtype=float)
    q_max = np.asarray(limits.q_max, dtype=float)
    qd_max = np.asarray(limits.qd_max, dtype=float)

    if np.any(q_min > q_max):
        raise ValueError(
            f"limits.q_min exceeds limits.q_max at joint(s) "
            f"{np.flatnonzero(q_min > q_max).tolist()}. np.clip would silently "
            "return q_max for those joints, i.e. a bound nobody stated."
        )
    if np.any(qd_max < 0.0):
        raise ValueError(
            f"limits.qd_max must be a non-negative magnitude bound, got "
            f"{qd_max!r}. A negative bound has no clipped value that satisfies it."
        )

    return np.clip(q_arr, q_min, q_max), np.clip(qd_arr, -qd_max, qd_max)
