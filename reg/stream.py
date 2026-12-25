"""The raw state stream — CSV in, CSV out."""

from __future__ import annotations

import csv
import math
import os
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from itertools import chain
from pathlib import Path

import numpy as np

from reg.types import (
    BasePose,
    BaseVelocity,
    Obstacle,
    PoseSource,
    StateFrame,
    VelocitySource,
)

FLOAT_PRECISION = 6

LINE_TERMINATOR = "\n"
ENCODING = "utf-8"

COMMENT_PREFIX = "#"

_HUMAN_COLUMNS = ("human_x", "human_y", "human_vx", "human_vy")

_BASE_VEL_COLUMNS = ("base_vx", "base_vy", "base_omega", "base_vel_source")

_BASE_POSE_COLUMNS = (
    "base_pose_x",
    "base_pose_y",
    "base_pose_theta",
    "base_pose_source",
)

_OBSTACLE_COLUMNS = ("id", "kind", "x", "y", "r")

_BASE_COLUMN_NAMES = frozenset(_BASE_VEL_COLUMNS) | frozenset(_BASE_POSE_COLUMNS)


class StreamFormatError(ValueError):
    """A stream could not be written or read as the schema says it should be."""


@dataclass(frozen=True)
class StreamSchema:
    """What one header says the stream holds. The writer derives it from the"""

    n_joints: int
    n_obstacles: int
    base_vel: bool
    base_pose: bool

    def header(self) -> list[str]:
        """The columns this schema writes, in order."""
        return expected_header(
            self.n_joints,
            self.n_obstacles,
            base_vel=self.base_vel,
            base_pose=self.base_pose,
        )

    def width(self) -> int:
        """How many fields a data row has under this schema."""
        return (
            1
            + 2 * self.n_joints
            + (len(_BASE_VEL_COLUMNS) if self.base_vel else 0)
            + (len(_BASE_POSE_COLUMNS) if self.base_pose else 0)
            + len(_HUMAN_COLUMNS)
            + self.n_obstacles * len(_OBSTACLE_COLUMNS)
        )


def expected_header(
    n_joints: int,
    n_obstacles: int,
    *,
    base_vel: bool = False,
    base_pose: bool = False,
) -> list[str]:
    """The one definition of the column layout. Writer and reader both use it."""
    if n_joints < 0 or n_obstacles < 0:
        raise ValueError(
            f"n_joints={n_joints}, n_obstacles={n_obstacles}: both must be >= 0"
        )
    columns = ["t"]
    columns += [f"q_{i}" for i in range(n_joints)]
    columns += [f"qd_{i}" for i in range(n_joints)]
    if base_vel:
        columns += list(_BASE_VEL_COLUMNS)
    if base_pose:
        columns += list(_BASE_POSE_COLUMNS)
    columns += list(_HUMAN_COLUMNS)
    for j in range(n_obstacles):
        columns += [f"obs_{j}_{name}" for name in _OBSTACLE_COLUMNS]
    return columns


def write_frames(
    frames: Iterable[StateFrame],
    path: str | os.PathLike[str],
    *,
    comments: Sequence[str] = (),
) -> Path:
    """Write a state stream to CSV. Returns the path, for `read_frames(write_frames(x))`."""
    frames = tuple(frames)
    if not frames:
        raise StreamFormatError(
            "no frames to write: the header (joint count, obstacle count, "
            "whether the base is recorded) is derived from the frames, so an "
            "empty stream has no schema. Nothing was written — pass at least "
            "one StateFrame."
        )

    schema = StreamSchema(
        n_joints=len(frames[0].q),
        n_obstacles=len(frames[0].objects),
        base_vel=frames[0].base_vel is not None,
        base_pose=frames[0].base_pose is not None,
    )
    header = schema.header()

    rows = [_row(frame, index, schema) for index, frame in enumerate(frames)]
    banner = [_comment(text, index) for index, text in enumerate(comments)]

    path = Path(path)
    with path.open("w", newline="", encoding=ENCODING) as handle:
        handle.writelines(banner)
        writer = csv.writer(handle, lineterminator=LINE_TERMINATOR)
        writer.writerow(header)
        writer.writerows(rows)
    return path


def read_frames(path: str | os.PathLike[str]) -> Iterator[StateFrame]:
    """Read a state stream back. Header is validated eagerly, rows lazily."""
    handle = Path(path).open("r", newline="", encoding=ENCODING)
    try:
        n_comments, first = _skip_comments(handle)
        if first is None:
            raise StreamFormatError(
                f"{path}: file is empty. An empty file is a stream that could "
                "not be read, not a stream of zero frames."
                if n_comments == 0
                else f"{path}: {n_comments} provenance line(s) and no header row. "
                "A file that says what produced it but carries no stream is a "
                "stream that could not be read, not a stream of zero frames."
            )
        reader = csv.reader(chain([first], handle))
        header = next(reader, None)
        if header is None:  # pragma: no cover - `first` is a line, so there is one
            raise StreamFormatError(f"{path}: file is empty.")
        schema = _schema_from_header(header, path)
    except BaseException:
        handle.close()
        raise
    return _iter_frames(handle, reader, schema, path, n_comments)


def read_comments(path: str | os.PathLike[str]) -> list[str]:
    """The provenance block above the header, prefixes stripped. Order preserved."""
    out: list[str] = []
    with Path(path).open("r", newline="", encoding=ENCODING) as handle:
        for line in handle:
            if not line.startswith(COMMENT_PREFIX):
                break
            out.append(_uncomment(line))
    return out


def _skip_comments(handle) -> tuple[int, str | None]:
    """Consume the leading comment block. Returns (how many, first line after)."""
    n_comments = 0
    for line in handle:
        if line.startswith(COMMENT_PREFIX):
            n_comments += 1
            continue
        return n_comments, line
    return n_comments, None


def _comment(text: str, index: int) -> str:
    if not isinstance(text, str):
        raise StreamFormatError(
            f"comment {index} is a {type(text).__name__}, not a str: {text!r}"
        )
    if "\n" in text or "\r" in text:
        raise StreamFormatError(
            f"comment {index} contains a line break: {text!r}. It would be written "
            "as two lines, the second of which is neither a comment nor a valid "
            "row — a file that no longer parses as the stream it claims to be."
        )
    return f"{COMMENT_PREFIX} {text}{LINE_TERMINATOR}"


def _uncomment(line: str) -> str:
    """Exact inverse of `_comment`: drop the prefix, one space, and the newline."""
    text = line[len(COMMENT_PREFIX) :].rstrip("\r\n")
    return text[1:] if text.startswith(" ") else text


def _stray_base_columns(
    header: Sequence[str], block_start: int, block_end: int
) -> list[str]:
    """Base column names sitting outside the blocks that were recognised."""
    return [
        f"column {i}: {name!r}"
        for i, name in enumerate(header)
        if name in _BASE_COLUMN_NAMES and not (block_start <= i < block_end)
    ]


def _schema_from_header(
    header: list[str], path: str | os.PathLike[str]
) -> StreamSchema:
    """Derive the schema from a header, or refuse it."""
    n_joints = 0
    while 1 + n_joints < len(header) and header[1 + n_joints] == f"q_{n_joints}":
        n_joints += 1

    base_at = 1 + 2 * n_joints
    at = base_at
    base_vel = list(header[at : at + len(_BASE_VEL_COLUMNS)]) == list(
        _BASE_VEL_COLUMNS
    )
    if base_vel:
        at += len(_BASE_VEL_COLUMNS)
    base_pose = list(header[at : at + len(_BASE_POSE_COLUMNS)]) == list(
        _BASE_POSE_COLUMNS
    )
    if base_pose:
        at += len(_BASE_POSE_COLUMNS)

    stray = _stray_base_columns(header, base_at, at)
    if stray:
        raise StreamFormatError(
            f"{path}: header carries base column(s) that are not a complete "
            f"base block in the position the schema puts one: {stray}. The base "
            f"is two whole blocks — {list(_BASE_VEL_COLUMNS)} (Layer A) and "
            f"{list(_BASE_POSE_COLUMNS)} (Layer B) — immediately after the joint "
            "columns, each present or absent as a unit. Refusing rather than "
            "guessing which of them was meant: with the blocks out of place the "
            "shape of the rest of the header no longer says which robot wrote "
            f"it. Header: {header}"
        )

    fixed = at + len(_HUMAN_COLUMNS)
    remaining = len(header) - fixed
    if remaining < 0 or remaining % len(_OBSTACLE_COLUMNS) != 0:
        raise StreamFormatError(
            f"{path}: header has {len(header)} columns, which is not a valid "
            f"stream schema. With {n_joints} joint column(s), "
            f"{'a' if base_vel else 'no'} base-velocity block and "
            f"{'a' if base_pose else 'no'} base-pose block the layout needs "
            f"{fixed} columns plus a multiple of {len(_OBSTACLE_COLUMNS)} for "
            f"the obstacle blocks; got {remaining} left over. Header: {header}"
        )
    schema = StreamSchema(
        n_joints=n_joints,
        n_obstacles=remaining // len(_OBSTACLE_COLUMNS),
        base_vel=base_vel,
        base_pose=base_pose,
    )

    expected = schema.header()
    if header != expected:
        raise StreamFormatError(
            f"{path}: header does not match the stream schema.\n"
            f"  {_first_difference(expected, header)}\n"
            f"  expected: {expected}\n"
            f"  got:      {header}\n"
            "Refusing to read: the columns are positional, so parsing a header "
            "that names them differently would put values in the wrong fields "
            "without erroring anywhere downstream."
        )
    return schema


def _first_difference(expected: list[str], got: list[str]) -> str:
    for i, (e, g) in enumerate(zip(expected, got)):
        if e != g:
            return f"column {i}: expected {e!r}, got {g!r}"
    return f"column count: expected {len(expected)}, got {len(got)}"


def _iter_frames(
    handle,
    reader,
    schema: StreamSchema,
    path: str | os.PathLike[str],
    line_offset: int = 0,
) -> Iterator[StateFrame]:
    n_joints = schema.n_joints
    n_obstacles = schema.n_obstacles
    width = schema.width()
    try:
        for row in reader:
            line = reader.line_num + line_offset
            if len(row) != width:
                raise StreamFormatError(
                    f"{path} line {line}: {len(row)} field(s), header declares "
                    f"{width}. A short or long row cannot be aligned to the "
                    "columns; it is not read."
                )
            q_at = 1
            qd_at = q_at + n_joints
            base_vel_at = qd_at + n_joints
            base_pose_at = base_vel_at + (
                len(_BASE_VEL_COLUMNS) if schema.base_vel else 0
            )
            human_at = base_pose_at + (
                len(_BASE_POSE_COLUMNS) if schema.base_pose else 0
            )
            obs_at = human_at + len(_HUMAN_COLUMNS)

            t = _number(row[0], "t", line, path)
            q = np.array(
                [
                    _number(row[q_at + i], f"q_{i}", line, path)
                    for i in range(n_joints)
                ],
                dtype=float,
            )
            qd = np.array(
                [
                    _number(row[qd_at + i], f"qd_{i}", line, path)
                    for i in range(n_joints)
                ],
                dtype=float,
            )
            base_vel = (
                BaseVelocity(
                    vx=_number(row[base_vel_at + 0], "base_vx", line, path),
                    vy=_number(row[base_vel_at + 1], "base_vy", line, path),
                    omega=_number(row[base_vel_at + 2], "base_omega", line, path),
                    source=_velocity_source(row[base_vel_at + 3], line, path),
                )
                if schema.base_vel
                else None
            )
            base_pose = (
                BasePose(
                    x=_number(row[base_pose_at + 0], "base_pose_x", line, path),
                    y=_number(row[base_pose_at + 1], "base_pose_y", line, path),
                    theta=_number(
                        row[base_pose_at + 2], "base_pose_theta", line, path
                    ),
                    source=_pose_source(row[base_pose_at + 3], line, path),
                )
                if schema.base_pose
                else None
            )
            human_pos = np.array(
                [
                    _number(row[human_at + 0], "human_x", line, path),
                    _number(row[human_at + 1], "human_y", line, path),
                ],
                dtype=float,
            )
            human_vel = np.array(
                [
                    _number(row[human_at + 2], "human_vx", line, path),
                    _number(row[human_at + 3], "human_vy", line, path),
                ],
                dtype=float,
            )
            objects = []
            for j in range(n_obstacles):
                block = obs_at + j * len(_OBSTACLE_COLUMNS)
                entity_id, kind, cx, cy, radius = row[
                    block : block + len(_OBSTACLE_COLUMNS)
                ]
                objects.append(
                    Obstacle(
                        entity_id=entity_id,
                        kind=kind,
                        cx=_number(cx, f"obs_{j}_x", line, path),
                        cy=_number(cy, f"obs_{j}_y", line, path),
                        radius=_number(radius, f"obs_{j}_r", line, path),
                    )
                )
            yield StateFrame(
                t=t,
                q=q,
                qd=qd,
                human_pos=human_pos,
                human_vel=human_vel,
                base_vel=base_vel,
                base_pose=base_pose,
                objects=tuple(objects),
            )
    finally:
        handle.close()


def _velocity_source(
    raw: str, line: int, path: str | os.PathLike[str]
) -> VelocitySource:
    """`VelocitySource` for a written provenance string, or a refusal."""
    try:
        return VelocitySource(raw)
    except ValueError:
        raise StreamFormatError(
            f"{path} line {line}, column base_vel_source: {raw!r} is not a "
            f"VelocitySource. Valid values: {[m.value for m in VelocitySource]}. "
            "The velocity is not read with a substituted provenance — whether "
            "these rates were measured on the robot or estimated from something "
            "perceived is the whole content of this field."
        ) from None


def _pose_source(
    raw: str, line: int, path: str | os.PathLike[str]
) -> PoseSource:
    """`PoseSource` for a written provenance string, or a refusal."""
    try:
        return PoseSource(raw)
    except ValueError:
        raise StreamFormatError(
            f"{path} line {line}, column base_pose_source: {raw!r} is not a "
            f"PoseSource. Valid values: {[m.value for m in PoseSource]}. The "
            "pose is not read with a substituted provenance — what the pose "
            "inherits and over what horizon is the whole content of this field."
        ) from None


def _number(raw: str, column: str, line: int, path: str | os.PathLike[str]) -> float:
    try:
        value = float(raw)
    except ValueError:
        raise StreamFormatError(
            f"{path} line {line}, column {column}: {raw!r} is not a number."
        ) from None
    if not math.isfinite(value):
        raise StreamFormatError(
            f"{path} line {line}, column {column}: {raw!r} is not finite. The "
            "raw stream is ground truth; a non-finite value in it is a fault "
            "upstream, not a value to carry forward."
        )
    return value


def _row(frame: StateFrame, index: int, schema: StreamSchema) -> list[str]:
    where = f"frame {index} (t={frame.t})"
    n_joints = schema.n_joints
    if len(frame.q) != n_joints or len(frame.qd) != n_joints:
        raise StreamFormatError(
            f"{where}: q has {len(frame.q)} and qd has {len(frame.qd)} entries, "
            f"but the stream header declares {n_joints} joint(s) from frame 0. "
            "One header cannot describe a stream whose shape changes."
        )
    if len(frame.human_pos) != 2 or len(frame.human_vel) != 2:
        raise StreamFormatError(
            f"{where}: human_pos has {len(frame.human_pos)} and human_vel has "
            f"{len(frame.human_vel)} entries; this is a 2D world and both must "
            "have exactly 2."
        )
    _check_base_agrees(frame.base_vel, schema.base_vel, "base velocity", where)
    _check_base_agrees(frame.base_pose, schema.base_pose, "base pose", where)
    if len(frame.objects) != schema.n_obstacles:
        raise StreamFormatError(
            f"{where}: {len(frame.objects)} obstacle(s), but the stream header "
            f"declares {schema.n_obstacles} from frame 0. Obstacles are static "
            "and are written every frame; a changing count means the header is "
            "a lie."
        )

    cells = [_fixed(frame.t, "t", where)]
    cells += [_fixed(v, f"q_{i}", where) for i, v in enumerate(frame.q)]
    cells += [_fixed(v, f"qd_{i}", where) for i, v in enumerate(frame.qd)]
    if schema.base_vel:
        cells += [
            _fixed(frame.base_vel.vx, "base_vx", where),
            _fixed(frame.base_vel.vy, "base_vy", where),
            _fixed(frame.base_vel.omega, "base_omega", where),
            frame.base_vel.source.value,
        ]
    if schema.base_pose:
        cells += [
            _fixed(frame.base_pose.x, "base_pose_x", where),
            _fixed(frame.base_pose.y, "base_pose_y", where),
            _fixed(frame.base_pose.theta, "base_pose_theta", where),
            frame.base_pose.source.value,
        ]
    cells += [
        _fixed(frame.human_pos[0], "human_x", where),
        _fixed(frame.human_pos[1], "human_y", where),
        _fixed(frame.human_vel[0], "human_vx", where),
        _fixed(frame.human_vel[1], "human_vy", where),
    ]
    for j, obstacle in enumerate(frame.objects):
        cells += [
            obstacle.entity_id,
            obstacle.kind,
            _fixed(obstacle.cx, f"obs_{j}_x", where),
            _fixed(obstacle.cy, f"obs_{j}_y", where),
            _fixed(obstacle.radius, f"obs_{j}_r", where),
        ]
    return cells


def _check_base_agrees(
    value: object, declared: bool, what: str, where: str
) -> None:
    """Refuse a frame whose base differs in *shape* from the header's."""
    if (value is not None) == declared:
        return
    if value is not None:
        raise StreamFormatError(
            f"{where}: carries a {what} ({value!r}) and this stream has no "
            f"columns for one — the header is derived from frame 0, which "
            "recorded none. Writing it would drop the value and the file would "
            "read back as a run that never had it, which nothing downstream "
            "could detect. One header cannot describe a stream whose shape "
            "changes."
        )
    raise StreamFormatError(
        f"{where}: records no {what}, but frame 0 did, so this stream has "
        "columns for one. There is no honest cell to write: zeros would say the "
        "base was measured and found still, which is a different fact from not "
        "having been recorded. One header cannot describe a stream whose shape "
        "changes."
    )


def _fixed(value: float, column: str, where: str) -> str:
    value = float(value)
    if not math.isfinite(value):
        raise StreamFormatError(
            f"{where}, column {column}: value is {value!r}. A non-finite number "
            "would be written as 'nan'/'inf' and read back as a value no "
            "comparison downstream can reject; refusing to record it."
        )
    return f"{value + 0.0:.{FLOAT_PRECISION}f}"
