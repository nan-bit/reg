"""Single-frame rendering: the robot, its computed envelope, and the scene."""

from __future__ import annotations

import os
from pathlib import Path as FilePath

import numpy as np
from matplotlib.axes import Axes
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure
from matplotlib.patches import Circle, PathPatch
from matplotlib.path import Path as MplPath
from shapely.geometry import MultiPolygon, Polygon
from shapely.geometry.polygon import orient

from reg.kinematics import ORIGIN_FRAME, link_polygons
from reg.types import Limits, StateFrame
from reg.world import World

__all__ = [
    "COLOR_ROOM",
    "COLOR_OBSTACLE",
    "COLOR_HUMAN",
    "COLOR_ROBOT",
    "COLOR_ENVELOPE",
    "COLOR_ENVELOPE_DECLARED",
    "COLOR_CLAMP",
    "COLOR_NOTE",
    "PALETTE",
    "ELEMENT_LAYER",
    "LAYER_A_LINESTYLE",
    "LAYER_B_LINESTYLE",
    "NOT_DRAWN_PREFIX",
    "FIGURE_SIZE_INCHES",
    "FIGURE_DPI",
    "PLOT_MARGIN_M",
    "draw_frame",
    "render_frame",
]


COLOR_ROOM = "#5c5c5c"

COLOR_OBSTACLE = "#8c6d31"

COLOR_HUMAN = "#d95f02"

COLOR_ROBOT = "#1a1a1a"

COLOR_ENVELOPE = "#1f78b4"

COLOR_ENVELOPE_DECLARED = "#6a3d9a"

COLOR_CLAMP = "#e31a1c"

COLOR_NOTE = "#8b0000"

PALETTE: dict[str, str] = {
    "room": COLOR_ROOM,
    "obstacle": COLOR_OBSTACLE,
    "human": COLOR_HUMAN,
    "robot": COLOR_ROBOT,
    "envelope": COLOR_ENVELOPE,
    "envelope_declared": COLOR_ENVELOPE_DECLARED,
    "clamp": COLOR_CLAMP,
    "note": COLOR_NOTE,
}

ELEMENT_LAYER: dict[str, str] = {
    "room": "B",
    "obstacle": "B",
    "human": "B",
    "robot": "A",
    "envelope": "A",
    "envelope_declared": "A",
    "clamp": "A",
}

ELEMENT_LABEL: dict[str, str] = {
    "room": "room bounds",
    "obstacle": "static obstacle",
    "human": "human",
    "robot": "robot body",
    "envelope": "computed envelope, under-approx.",
    "envelope_declared": "declared envelope",
    "clamp": "CLAMP",
}

LAYER_A_LINESTYLE = "-"
LAYER_B_LINESTYLE = "--"

ENVELOPE_ALPHA = 0.30
HUMAN_ALPHA = 0.35
OBSTACLE_ALPHA = 0.30

NOT_DRAWN_PREFIX = "not drawn: "

FIGURE_SIZE_INCHES: tuple[float, float] = (7.0, 5.0)
FIGURE_DPI = 150

PLOT_MARGIN_M = 0.15

_PNG_METADATA: dict[str, None] = {"Software": None}


def _legend_label(element: str) -> str:
    """`"<name> (Layer X)"`. Every legend entry states the layer it came from."""
    return f"{ELEMENT_LABEL[element]} (Layer {ELEMENT_LAYER[element]})"


def _linestyle(element: str) -> str:
    return LAYER_A_LINESTYLE if ELEMENT_LAYER[element] == "A" else LAYER_B_LINESTYLE


def _checked_envelope(envelope: object) -> tuple[Polygon, ...]:
    """The polygons to shade, or a loud refusal. `None` is handled by the caller."""
    if isinstance(envelope, Polygon):
        parts: tuple[Polygon, ...] = (envelope,)
    elif isinstance(envelope, MultiPolygon):
        parts = tuple(envelope.geoms)
    else:
        raise TypeError(
            f"envelope must be a shapely Polygon or MultiPolygon, got "
            f"{type(envelope).__name__}. `reg.envelope.compute_envelope` returns "
            "a Polygon; pass None to state that no envelope was supplied."
        )
    if envelope.is_empty:
        raise ValueError(
            "the envelope is empty. Rendering it as a picture with no overlay "
            "would be indistinguishable from envelope=None — a failed "
            "computation shown as 'nothing was asked for'."
        )
    if not envelope.is_valid:
        raise ValueError(
            "the envelope is not a valid geometry; its rendered area would not "
            "correspond to any region. Fix it upstream rather than shading it."
        )
    return parts


def _polygon_patch(poly: Polygon, **kwargs: object) -> PathPatch:
    """A patch for one shapely polygon, holes included."""
    poly = orient(poly, sign=1.0)
    vertices: list[np.ndarray] = []
    codes: list[int] = []
    for ring in (poly.exterior, *poly.interiors):
        coords = np.asarray(ring.coords, dtype=float)
        vertices.append(coords)
        codes.append(MplPath.MOVETO)
        codes.extend([MplPath.LINETO] * (len(coords) - 2))
        codes.append(MplPath.CLOSEPOLY)
    return PathPatch(MplPath(np.concatenate(vertices), codes), **kwargs)


def draw_frame(
    ax: Axes,
    frame: StateFrame,
    envelope: Polygon | MultiPolygon | None = None,
    limits: Limits | None = None,
    world: World | None = None,
) -> tuple[str, ...]:
    """Draw one frame onto `ax`. Returns what it could not draw."""
    if not isinstance(ax, Axes):
        raise TypeError(f"ax must be a matplotlib Axes, got {type(ax).__name__}.")
    if not isinstance(frame, StateFrame):
        raise TypeError(
            f"draw_frame takes a StateFrame, got {type(frame).__name__}. The "
            "scene is Layer B — the human and the objects live on the frame — so "
            "a ProprioState cannot be drawn as one; it would render as a room "
            "with nobody in it."
        )
    if limits is not None and not isinstance(limits, Limits):
        raise TypeError(f"limits must be a Limits, got {type(limits).__name__}.")
    if world is not None and not isinstance(world, World):
        raise TypeError(f"world must be a World, got {type(world).__name__}.")

    parts = _checked_envelope(envelope) if envelope is not None else ()

    omissions: list[str] = []
    handles: list[object] = []

    # Room, first and underneath: it is the frame everything else sits in.
    if world is not None:
        room = world.room
        handles.append(
            ax.add_patch(
                _rectangle_patch(
                    room.x_min,
                    room.y_min,
                    room.x_max,
                    room.y_max,
                    element="room",
                    zorder=1,
                )
            )
        )
        ax.set_xlim(room.x_min - PLOT_MARGIN_M, room.x_max + PLOT_MARGIN_M)
        ax.set_ylim(room.y_min - PLOT_MARGIN_M, room.y_max + PLOT_MARGIN_M)
    else:
        omissions.append("room bounds (no World supplied)")

    for i, part in enumerate(parts):
        patch = _polygon_patch(
            part,
            facecolor=COLOR_ENVELOPE,
            edgecolor=COLOR_ENVELOPE,
            alpha=ENVELOPE_ALPHA,
            linestyle=_linestyle("envelope"),
            linewidth=1.5,
            zorder=2,
            label=_legend_label("envelope") if i == 0 else None,
        )
        ax.add_patch(patch)
        if i == 0:
            handles.append(patch)
    if envelope is None:
        omissions.append("computed envelope (none supplied)")

    for i, obs in enumerate(frame.objects):
        patch = Circle(
            (obs.cx, obs.cy),
            obs.radius,
            facecolor=COLOR_OBSTACLE,
            edgecolor=COLOR_OBSTACLE,
            alpha=OBSTACLE_ALPHA,
            linestyle=_linestyle("obstacle"),
            linewidth=1.2,
            zorder=3,
            label=_legend_label("obstacle") if i == 0 else None,
        )
        ax.add_patch(patch)
        if i == 0:
            handles.append(patch)

    if world is not None:
        patch = _polygon_patch(
            world.human_polygon(np.asarray(frame.human_pos, dtype=float)),
            facecolor=COLOR_HUMAN,
            edgecolor=COLOR_HUMAN,
            alpha=HUMAN_ALPHA,
            linestyle=_linestyle("human"),
            linewidth=1.5,
            zorder=4,
            label=_legend_label("human"),
        )
        ax.add_patch(patch)
        handles.append(patch)
    else:
        omissions.append("human (no World supplied: no radius)")

    # The robot, on top and opaque.
    if limits is not None:
        bodies = link_polygons(
            np.asarray(frame.q, dtype=float), limits, ORIGIN_FRAME
        )
        for i, body in enumerate(bodies):
            patch = _polygon_patch(
                body,
                facecolor=COLOR_ROBOT,
                edgecolor=COLOR_ROBOT,
                linestyle=_linestyle("robot"),
                linewidth=1.0,
                zorder=5,
                label=_legend_label("robot") if i == 0 else None,
            )
            ax.add_patch(patch)
            if i == 0:
                handles.append(patch)
    else:
        omissions.append("robot body (no Limits supplied: no link lengths)")

    ax.set_aspect("equal", adjustable="box")
    ax.set_xlabel("x (m)")
    ax.set_ylabel("y (m)")
    ax.text(
        0.02,
        0.98,
        f"t = {frame.t:.3f} s",
        transform=ax.transAxes,
        ha="left",
        va="top",
        fontsize=9,
        zorder=6,
        bbox={"facecolor": "white", "edgecolor": "none", "alpha": 0.8, "pad": 2},
    )
    if handles:
        ax.legend(handles=handles, loc="upper right", fontsize=8, framealpha=0.9)
    if omissions:
        ax.text(
            0.5,
            0.02,
            NOT_DRAWN_PREFIX + "; ".join(omissions),
            transform=ax.transAxes,
            ha="center",
            va="bottom",
            fontsize=8,
            color=COLOR_NOTE,
            zorder=6,
        )
    return tuple(omissions)


def _rectangle_patch(
    x_min: float, y_min: float, x_max: float, y_max: float, element: str, zorder: int
) -> PathPatch:
    """The room outline: unfilled, so nothing sits on top of the whole scene."""
    ring = np.array(
        [
            [x_min, y_min],
            [x_max, y_min],
            [x_max, y_max],
            [x_min, y_max],
            [x_min, y_min],
        ],
        dtype=float,
    )
    codes = [MplPath.MOVETO, MplPath.LINETO, MplPath.LINETO, MplPath.LINETO, MplPath.CLOSEPOLY]
    return PathPatch(
        MplPath(ring, codes),
        facecolor="none",
        edgecolor=PALETTE[element],
        linestyle=_linestyle(element),
        linewidth=1.2,
        zorder=zorder,
        label=_legend_label(element),
    )


def render_frame(
    frame: StateFrame,
    envelope: Polygon | MultiPolygon | None,
    limits: Limits | None,
    out_path: str | os.PathLike[str],
    world: World | None = None,
    title: str | None = None,
) -> FilePath:
    """Render one frame to a PNG at `out_path`. Returns the path written."""
    if out_path is None:
        raise TypeError(
            "out_path is required and has no default. A rendered frame written "
            "to a path nobody named is how figures get lost."
        )
    if title is not None and not isinstance(title, str):
        raise TypeError(f"title must be a string or None, got {type(title).__name__}.")

    fig = Figure(figsize=FIGURE_SIZE_INCHES, dpi=FIGURE_DPI)
    FigureCanvasAgg(fig)
    ax = fig.add_subplot(1, 1, 1)
    draw_frame(ax, frame, envelope=envelope, limits=limits, world=world)
    if title is not None:
        ax.set_title(title)
    fig.tight_layout()

    path = FilePath(out_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, format="png", metadata=_PNG_METADATA)
    return path
