"""The four quantization constants — and the only place any of them is assigned."""

from __future__ import annotations

import math
from collections.abc import Sequence

import shapely
from shapely.geometry.base import BaseGeometry

__all__ = [
    "DISTANCE_TOL_M",
    "AREA_QUANT_SIGFIGS",
    "TIME_TOL_S",
    "GEOM_SIMPLIFY_TOL_M",
    "TIME_BASE_MAX_RATE_HZ",
    "addressable_instants",
    "distance_bucket",
    "quantize_distance",
    "time_bucket",
    "quantize_time",
    "quantize_area",
    "simplify_geometry",
    "time_base_resolves_frames",
]

DISTANCE_TOL_M: float = 0.01

AREA_QUANT_SIGFIGS: int = 2

TIME_TOL_S: float = 0.010

GEOM_SIMPLIFY_TOL_M: float = 0.005

TIME_BASE_MAX_RATE_HZ: float = 1.0 / TIME_TOL_S


class ToleranceError(ValueError):
    """A value could not be quantized, so no quantized value is returned."""


def _finite(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ToleranceError(f"{name} must be a number, got {value!r}.")
    out = float(value)
    if not math.isfinite(out):
        raise ToleranceError(
            f"{name} is {out!r}. A non-finite value has no quantum; quantizing it "
            "would produce a number no comparison downstream can reject."
        )
    return out


def _bucket(value: float, quantum: float, name: str) -> int:
    """Index of the nearest multiple of `quantum`. Integer, so `==` is exact."""
    out = _finite(value, name)
    return int(round(out / quantum))


def distance_bucket(distance: float) -> int:
    """Which `DISTANCE_TOL_M` bucket a distance falls in. Refuses a negative one."""
    out = _finite(distance, "distance")
    if out < 0.0:
        raise ToleranceError(
            f"distance is {out!r}. Distances between geometries are non-negative; "
            "a negative one means the caller computed something else (a signed "
            "clearance, say) and it must not be recorded as a separation."
        )
    return _bucket(out, DISTANCE_TOL_M, "distance")


def quantize_distance(distance: float) -> float:
    """A distance rounded to the nearest `DISTANCE_TOL_M`. The stored value."""
    return distance_bucket(distance) * DISTANCE_TOL_M


def time_bucket(t: float) -> int:
    """Which `TIME_TOL_S` bucket an instant falls in. Negative times are allowed."""
    return _bucket(t, TIME_TOL_S, "t")


def quantize_time(t: float) -> float:
    """An instant rounded to the nearest `TIME_TOL_S`. What `t_start`/`t_end` hold."""
    return time_bucket(t) * TIME_TOL_S


def addressable_instants(times: Sequence[float]) -> int:
    """How many **distinct** instants `quantize_time` can place `times` at."""
    if len(times) == 0:
        raise ToleranceError(
            "addressable_instants was given no frame times. A run of no frames "
            "has no time base to size, and reporting zero instants for zero "
            "frames would read as 'every frame is addressable'."
        )
    return len({time_bucket(t) for t in times})


def time_base_resolves_frames(times: Sequence[float]) -> bool:
    """Whether every frame of a run sampled at `times` has its own address."""
    return addressable_instants(times) == len(times)


def quantize_area(area: float) -> float:
    """An area kept to `AREA_QUANT_SIGFIGS` significant figures."""
    out = _finite(area, "area")
    if out < 0.0:
        raise ToleranceError(
            f"area is {out!r}. shapely areas are non-negative; a negative one "
            "means a ring orientation was lost somewhere upstream, and rounding "
            "it here would bury that."
        )
    if out == 0.0:
        return 0.0
    exponent = math.floor(math.log10(out))
    scale = 10.0 ** (AREA_QUANT_SIGFIGS - 1 - exponent)
    return round(out * scale) / scale


def simplify_geometry(geometry: BaseGeometry) -> BaseGeometry:
    """Douglas–Peucker at `GEOM_SIMPLIFY_TOL_M`, topology preserved."""
    if not isinstance(geometry, BaseGeometry):
        raise ToleranceError(
            f"simplify_geometry takes a shapely geometry, got "
            f"{type(geometry).__name__}."
        )
    if geometry.is_empty:
        raise ToleranceError(
            "simplify_geometry was given an empty geometry. That is a "
            "could-not-evaluate, not a region of zero extent: stored as one it "
            "reads as 'nothing was there'."
        )
    if not geometry.is_valid:
        raise ToleranceError(
            f"simplify_geometry was given an invalid geometry: "
            f"{shapely.is_valid_reason(geometry)}."
        )

    out = shapely.simplify(geometry, GEOM_SIMPLIFY_TOL_M)

    if out.is_empty:
        raise ToleranceError(
            f"simplifying at {GEOM_SIMPLIFY_TOL_M} m emptied a geometry whose "
            f"area was {geometry.area}. The tolerance is larger than the feature; "
            "recording the empty result would delete a region that existed."
        )
    if not out.is_valid:
        raise ToleranceError(
            f"simplifying at {GEOM_SIMPLIFY_TOL_M} m produced an invalid "
            f"geometry: {shapely.is_valid_reason(out)}. Its area is not the area "
            "of any region and must not be stored as one."
        )
    return out
