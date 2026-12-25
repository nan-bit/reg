"""The evidence graph's persistence layer: SQLite schema and write primitives."""

from __future__ import annotations

import os
import platform
import re
import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import numpy
import shapely
from shapely.geometry.base import BaseGeometry

from reg.kinematics import BaseFrame
from reg.types import Layer, PoseSource

__all__ = [
    "SCHEMA_VERSION",
    "SCHEMA_CHANGES",
    "META_SCHEMA_VERSION",
    "META_FRAME_PERIOD",
    "META_BASE_FRAME",
    "META_ENV_PYTHON",
    "META_ENV_NUMPY",
    "META_ENV_SHAPELY",
    "META_ENV_GEOS",
    "META_ENV_PLATFORM_SYSTEM",
    "META_ENV_PLATFORM_MACHINE",
    "ENVIRONMENT_KEYS",
    "build_environment",
    "HASH_BYTES",
    "PAGE_SIZE",
    "ENVELOPE_SOURCES",
    "POSE_SOURCES",
    "EDGE_SPECS",
    "LAYER_FROM_LIMIT_SOURCE",
    "EDGE_BASIS_TABLE",
    "BASIS_EDGE_TYPE",
    "BASIS_LIMITS_SOURCE",
    "BASIS_BASE_VEL_SOURCE",
    "BASIS_BASE_POSE_SOURCE",
    "LAYER_BASIS_INPUTS",
    "BASIS_PROVENANCE",
    "BASIS_NO_POSE",
    "BASIS_NO_BASE_VELOCITY",
    "ENVELOPE_BASIS_INPUTS",
    "LayerInput",
    "layer_from_basis",
    "edge_basis",
    "NODE_TABLES",
    "OCCURRENCE_SPECS",
    "RECORD_KINDS",
    "RECORD_TABLE_NAMES",
    "StoreError",
    "create",
    "connect",
    "drop_nodes",
    "has_record_tables",
    "node_counts",
    "node_key",
    "layer_of",
    "possible_layers",
    "occurrence_layer",
    "put_meta",
    "get_meta",
    "all_meta",
    "insert_acknowledgment",
    "insert_declaration",
    "insert_epoch_head",
    "store_anchor_receipt",
    "insert_envelope",
    "attach_envelope_geometry",
    "envelope_row",
    "envelope_base_frame",
    "insert_entity",
    "insert_occurrence",
    "insert_robot_config",
    "config_base_pose",
    "insert_verdict",
    "open_edge",
    "extend_edge",
    "read_acknowledgments",
    "read_declarations",
    "read_edges",
    "read_occurrences",
    "read_verdicts",
    "to_wkb",
    "from_wkb",
    "to_hash",
    "from_hash",
]

SCHEMA_VERSION = 15

SCHEMA_CHANGES: dict[int, str] = {
    2: "envelope.geometry_wkb became nullable and envelope.config_id arrived",
    3: "the timestep table went and HAS_ENVELOPE runs RobotConfig -> Envelope",
    4: "the occurrence table arrived",
    5: "the declaration and verdict tables and the four attestation edges "
    "arrived, and envelope.horizon became nullable",
    6: "node identity moved into the node table and every join carries its "
    "INTEGER surrogate; envelope.envelope_hash became a 32-byte BLOB",
    7: "edge.layer on a HAS_ENVELOPE row follows Limits.source rather than the "
    "row type, and meta gained limits_source",
    8: "occurrence.date and occurrence.t_utc arrived, and meta gained "
    "run_start_utc, unit_id, operator_id and the commitment block",
    9: "envelope.outer_area and envelope.outer_radius arrived",
    10: "robot_config gained base_pose and base_pose_source, meta gained "
    "base_frame, and a retained outer_radius now names the config whose "
    "frame it is measured about — so an envelope is no longer recomputable "
    "from q and qd alone and a radius is no longer a radius about an "
    "unstated centre",
    11: "meta gained the environment the geometry was computed in — the "
    "interpreter, numpy, shapely, GEOS and the platform's system and machine "
    "— so a recomputation that disagrees with a stored polygon can be told "
    "from one run on a different machine",
    12: "the acknowledgment table and the ACKNOWLEDGED edge arrived, meta "
    "gained acknowledgment_count, and the enforcement chain now runs over two "
    "record tables — so a passivation's clearing is in the artifact and a "
    "v11 reader would walk the verdicts alone and report a complete chain",
    13: "the edge_layer_basis table arrived and a HAS_ENVELOPE tag became the "
    "weakest of its inputs rather than of one of them — so every tag can be "
    "checked against what it was computed from, and a base velocity out of a "
    "perceiver moves the tag it always reached the bound through",
    14: "envelope.outer_wkb arrived and the outer reachable set's boundary is "
    "retained where the inner polygon already is — so the file carries the "
    "region *could the robot have reached (x, y)* is answered from at every "
    "frame an INTERSECTS or CONTACT edge anchors, where a v13 reader has the "
    "radius alone. reg.query.reached_point is what tests a point against that "
    "boundary (issue #258), and it refuses at every frame the rule kept none "
    "for rather than substituting the radius",
    15: "the anchor_receipts table arrived — one RFC 3161 TimeStampResp per "
    "closed epoch head, (chain, epoch, scheme) — so a v14 reader sees an "
    "artifact whose epoch heads were witnessed by a third party and has no "
    "column to read the tokens from. reg.anchor_tsa is what parses and "
    "checks them (issue #316), and the cold read grew an anchor-witnessed "
    "row whose states are derived against that table",
}

META_SCHEMA_VERSION = "schema_version"
META_FRAME_PERIOD = "frame_period_s"

META_BASE_FRAME = "base_frame"

META_ENV_PYTHON = "env_python_version"
META_ENV_NUMPY = "env_numpy_version"
META_ENV_SHAPELY = "env_shapely_version"
META_ENV_GEOS = "env_geos_version"
META_ENV_PLATFORM_SYSTEM = "env_platform_system"
META_ENV_PLATFORM_MACHINE = "env_platform_machine"

ENVIRONMENT_KEYS = (
    META_ENV_PYTHON,
    META_ENV_NUMPY,
    META_ENV_SHAPELY,
    META_ENV_GEOS,
    META_ENV_PLATFORM_SYSTEM,
    META_ENV_PLATFORM_MACHINE,
)

HASH_BYTES = 32

PAGE_SIZE = 1024

ENVELOPE_SOURCES = ("computed", "declared", "clamped")

POSE_SOURCES: tuple[str, ...] = tuple(source.value for source in PoseSource)


RECORD_KINDS: frozenset[str] = frozenset(
    {"Declaration", "Verdict", "Acknowledgment"}
)


LAYER_FROM_LIMIT_SOURCE: frozenset[Layer] = frozenset({"A", "B"})


@dataclass(frozen=True)
class EdgeSpec:
    """What one edge type is: its layer, its endpoints, and its metric column."""

    layer: Layer | frozenset[Layer]
    src_kind: str | frozenset[str]
    dst_kind: str | frozenset[str]
    metric: str | None


EDGE_SPECS: dict[str, EdgeSpec] = {
    "HAS_ENVELOPE": EdgeSpec(
        LAYER_FROM_LIMIT_SOURCE, "RobotConfig", "Envelope", None
    ),
    "INTERSECTS": EdgeSpec("B", "Envelope", "Entity", "overlap_area"),
    "SEPARATION": EdgeSpec("B", "RobotConfig", "Entity", "min_distance"),
    "CONTACT": EdgeSpec("B", "RobotConfig", "Entity", None),
    "DECLARED": EdgeSpec("A", "Declaration", "Envelope", None),
    "ADJUDICATED": EdgeSpec("A", "Verdict", "Declaration", None),
    "ENFORCED": EdgeSpec("A", "Verdict", "Envelope", None),
    "ACKNOWLEDGED": EdgeSpec("A", "Acknowledgment", "Verdict", None),
    "FOLLOWS": EdgeSpec("A", RECORD_KINDS, RECORD_KINDS, None),
}


EDGE_BASIS_TABLE = "edge_layer_basis"

BASIS_EDGE_TYPE = "edge_type"

BASIS_LIMITS_SOURCE = "limits_source"

BASIS_BASE_VEL_SOURCE = "base_vel_source"

BASIS_BASE_POSE_SOURCE = "base_pose_source"

LAYER_BASIS_INPUTS: tuple[str, ...] = (
    BASIS_EDGE_TYPE,
    BASIS_LIMITS_SOURCE,
    BASIS_BASE_VEL_SOURCE,
    BASIS_BASE_POSE_SOURCE,
)

BASIS_PROVENANCE: dict[str, str] = {
    BASIS_EDGE_TYPE: "reg.store.EDGE_SPECS",
    BASIS_LIMITS_SOURCE: "reg.types.Limits.source",
    BASIS_BASE_VEL_SOURCE: "reg.types.BaseVelocity.source",
    BASIS_BASE_POSE_SOURCE: "robot_config.base_pose_source",
}

BASIS_NO_POSE = "none stated"

BASIS_NO_BASE_VELOCITY = "none recorded"

ENVELOPE_BASIS_INPUTS: tuple[str, ...] = (
    BASIS_LIMITS_SOURCE,
    BASIS_BASE_VEL_SOURCE,
)


@dataclass(frozen=True)
class LayerInput:
    """One input a `layer` tag was computed from, and the layer it alone admits."""

    name: str
    value: str
    provenance: str
    layer: Layer

    def __post_init__(self) -> None:
        if self.name not in LAYER_BASIS_INPUTS:
            raise StoreError(
                f"{self.name!r} is not one of the inputs a layer tag is computed "
                f"from ({', '.join(LAYER_BASIS_INPUTS)}). An input nobody "
                "declared would be stored as part of the basis while deciding no "
                "tag, which is a row a reader would check the tag against and be "
                "wrong."
            )
        if not str(self.value).strip():
            raise StoreError(
                f"the {self.name} input was given no value. A basis row with an "
                "empty value asserts exactly what the basis exists to stop being "
                f"asserted; state {BASIS_NO_POSE!r} or "
                f"{BASIS_NO_BASE_VELOCITY!r} where this build has nothing to "
                "read."
            )
        if self.provenance != BASIS_PROVENANCE[self.name]:
            raise StoreError(
                f"the {self.name} input states provenance {self.provenance!r}; "
                f"it is read from {BASIS_PROVENANCE[self.name]!r}. The "
                "provenance is where this repository reads the input, not a "
                "free field: a row naming somewhere else would send a reader "
                "checking the tag to a column that decided nothing."
            )
        if self.layer not in ("A", "B"):
            raise StoreError(
                f"the {self.name} input was given layer {self.layer!r}. An input "
                "admits 'A' or 'B'; a third value is a layer nobody defined the "
                "relationship of to Claim 3's WHERE clause."
            )


def layer_from_basis(inputs: Sequence[LayerInput]) -> Layer:
    """The layer a basis admits: the **weakest** of its inputs."""
    items = tuple(inputs)
    if not items:
        raise StoreError(
            "a layer tag cannot be derived from an empty basis. A tag with no "
            "input under it is the assertion docs/limitations.md §12 gap 1 is "
            "about, and 'A' is not what an absence resolves to."
        )
    for item in items:
        if not isinstance(item, LayerInput):
            raise StoreError(
                f"a layer basis holds LayerInput rows, got {type(item).__name__}."
            )
    return "B" if any(item.layer == "B" for item in items) else "A"


@dataclass(frozen=True)
class OccurrenceSpec:
    """What one occurrence type is: its layer, its subject, and its metric."""

    layer: Layer
    subject: Literal["entity", "run"]
    metric: str | None


OCCURRENCE_SPECS: dict[str, OccurrenceSpec] = {
    "run_began": OccurrenceSpec("A", "run", None),
    "run_ended": OccurrenceSpec("A", "run", None),
    "envelope_entered": OccurrenceSpec("B", "entity", None),
    "envelope_left": OccurrenceSpec("B", "entity", None),
    "contact_began": OccurrenceSpec("B", "entity", None),
    "contact_ended": OccurrenceSpec("B", "entity", None),
    "closest_approach": OccurrenceSpec("B", "entity", "min_distance_m"),
    "declaration_vetoed": OccurrenceSpec("A", "run", None),
    "action_clamped": OccurrenceSpec("A", "run", None),
    "safe_state_entered": OccurrenceSpec("A", "run", None),
    "reintegrated": OccurrenceSpec("A", "run", None),
    "escalation_failed": OccurrenceSpec("A", "run", None),
}

NODE_TABLES: dict[str, tuple[str, str]] = {
    "Envelope": ("envelope", "envelope_key"),
    "Entity": ("entity", "entity_key"),
    "RobotConfig": ("robot_config", "config_key"),
    "Occurrence": ("occurrence", "occurrence_key"),
    "Declaration": ("declaration", "declaration_key"),
    "Verdict": ("verdict", "verdict_key"),
    "Acknowledgment": ("acknowledgment", "acknowledgment_key"),
}

RECORD_TABLE_NAMES: frozenset[str] = frozenset(
    NODE_TABLES[kind][0] for kind in RECORD_KINDS
)

_SQL_EDGE_TYPES = ", ".join(f"'{name}'" for name in EDGE_SPECS)
_SQL_NODE_KINDS = ", ".join(f"'{name}'" for name in NODE_TABLES)
_SQL_ENVELOPE_SOURCES = ", ".join(f"'{name}'" for name in ENVELOPE_SOURCES)
_SQL_POSE_SOURCES = ", ".join(f"'{name}'" for name in POSE_SOURCES)
_SQL_BASIS_INPUTS = ", ".join(f"'{name}'" for name in LAYER_BASIS_INPUTS)
_SQL_OCCURRENCE_TYPES = ", ".join(f"'{name}'" for name in OCCURRENCE_SPECS)
_SQL_OCCURRENCE_ENTITY_TYPES = ", ".join(
    f"'{name}'" for name, spec in OCCURRENCE_SPECS.items() if spec.subject == "entity"
)
_SQL_OCCURRENCE_VALUED_TYPES = ", ".join(
    f"'{name}'" for name, spec in OCCURRENCE_SPECS.items() if spec.metric is not None
)

_DATE_RE = re.compile(r"\d{4}/\d{2}/\d{2}")
_INSTANT_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z")

SCHEMA = f"""
CREATE TABLE meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- THERE IS NO `timestep` TABLE. Every edge carries `t_start` and `t_end`, so
-- time is already an interval here; a node per instant would be a second and
-- denser representation of it, one row per frame, which is the thing the
-- incremental principle (docs/plan.md Phase 5) exists to prevent. Nothing in
-- docs/plan.md Phase 7's query set needs a per-frame anchor: the two questions
-- that name frames at all ("frames at risk", "27 frames") divide an interval by
-- `frame_period_s` in `meta`, which is recorded once and checked uniform at
-- build time. Issue #29; docs/lossiness.md Discarded #10.

-- NODE IDENTITY, ONCE, FOR EVERY KIND (issue #55). `node_id` is the readable
-- identifier every report, every doc example and every CLI argument uses;
-- `node_key` is the INTEGER surrogate every join and every index below carries.
-- The readable id is stored here and nowhere else, so an edge costs two small
-- integers rather than two 20-byte strings — and the same two integers again in
-- each of the three edge indexes, which is where the measurement in issue #55
-- said the bytes actually were.
--
-- IT OUTLIVES THE ROW IT NAMES, ON PURPOSE. Deleting a record from the
-- `declaration` table leaves this row behind, which is what lets
-- `reg.chain._dangling_links` say *which* record a FOLLOWS edge has lost. A
-- surrogate that lived on the record row would go with it and the dangling link
-- would come back naming nothing.
--
-- `node_id` is unique across every kind rather than per table. Two different
-- things sharing one identifier is the collision `_insert_node` has always
-- refused inside a table; across two tables it used to be invisible, and an
-- edge resolving to the wrong one would merge two histories into an answer
-- about neither.
CREATE TABLE node (
    node_key INTEGER PRIMARY KEY,
    node_id  TEXT NOT NULL UNIQUE
);

-- Created only when it anchors a retained relationship (docs/lossiness.md
-- Discarded #1), or when an envelope the artifact retains was computed from it.
-- The interpolated path between two of these is gone.
--
-- WHERE THE BASE WAS, AND WHY IT IS ON THIS ROW (issue #166,
-- docs/mobile-base.md §4 item 4). `base_pose` is `x,y,theta` in the **room** and
-- `base_pose_source` is the `reg.types.PoseSource` that produced it. Both NULL
-- means *this artifact records no base pose for this configuration*, which is a
-- could-not-evaluate and never a base at the origin: `meta[base_frame]` is where
-- an artifact says its base was bolted, and it is a different claim.
--
-- Text, and three numbers in one column, for the reason `q` is text: the joint
-- count is a property of the robot rather than of the schema, and the artifact
-- should read back the digits the raw stream carried rather than whatever a
-- REAL column round-trips to. A pose is not variable-length, but it is the same
-- claim about digits, and splitting it into three REALs would make the pose the
-- one thing on this row rendered by SQLite rather than by the writer.
--
-- **This row is where a room-frame statement enters the artifact**, and
-- `open_edge` reads it: an edge resting on a configuration that states a pose
-- may not be written Layer A, whatever its type says, because everything
-- computed from a room-frame pose inherits the perceiver that supplied it
-- (docs/sufficiency.md §5.6, §5.8). That is the first time a Layer A
-- attestation edge could depend on something outside the robot while naming no
-- `Entity`, which is the gap the layer test could not see.
CREATE TABLE robot_config (
    config_key       INTEGER PRIMARY KEY REFERENCES node (node_key),
    q                TEXT NOT NULL,
    qd               TEXT NOT NULL,
    base_pose        TEXT,
    base_pose_source TEXT CHECK (base_pose_source IN ({_SQL_POSE_SOURCES})),
    -- A pose with no provenance is the thing `BasePose` exists to make
    -- impossible, and a provenance with no pose is a failure mode described
    -- about nothing.
    CHECK ((base_pose IS NULL) = (base_pose_source IS NULL))
);

-- A row per envelope the artifact retains, keyed on `envelope_hash`
-- (reg.envelope). NOT one per frame and not one per material change: a moving
-- arm has a materially different envelope on every frame, so "on material
-- change" is "on every frame" for exactly the runs that matter, and it put the
-- node count back in step with the frame count (issue #29). The rule is
-- `reg.graph.ENVELOPE_RETENTION`, it is recorded in `meta`, and it keeps the
-- envelope where it anchors something — where an `INTERSECTS` edge names it,
-- where an entity relationship transitions, and at the two ends of the run.
-- `geometry_wkb` is retained on a second and narrower rule again
-- (docs/lossiness.md Discarded #9, issue #28).
--
-- WHY THE GEOMETRY MAY BE NULL, AND THE CONDITION ON IT (issue #166). The
-- polygon is a deterministic function of `(q, qd, horizon, n_samples,
-- envelope_seed, substep_dt)` — the config this row names plus four numbers in
-- `meta` — so storing it on every frame stores the same information twice, once
-- cheaply and once expensively. It is retained only where it is evidence in its
-- own right: `reg.graph.GEOMETRY_RETENTION` states the rule,
-- `reg.graph.envelope_at` is the reader that makes the absence invisible, and
-- the artifact records the rule in `meta` so nothing has to infer it from the
-- pattern of NULLs.
--
-- **That function is complete only while the base is bolted down.** Every term
-- in it is body-frame; where the body *was* is not in it. For a configuration
-- that states a `base_pose` the same six inputs describe the same arm in a
-- different place, so recomputing from them alone answers about a robot at the
-- origin — which is not a rounding error but a different robot, and the answer
-- would come back looking exactly like a right one. `reg.graph.envelope_at`
-- refuses a posed configuration for that reason rather than recomputing it, and
-- the discard rule above therefore reads: the polygon is recomputable **for a
-- base that did not move**, and a mobile run must retain it. The four mobile
-- fixtures do write posed configurations (issue #178, docs/mobile-base.md §7
-- Tier 4), so what keeps this from being a polygon nobody can recover is the
-- rule and not the absence of the case: `GEOMETRY_RETENTION` carries a posed
-- clause — the geometry is kept on *every* frame whose robot_config states a
-- base_pose — and a build that produced such a row with a NULL geometry_wkb is
-- refused rather than written
-- (`reg.graph._refuse_a_posed_envelope_row_with_no_geometry`). So nothing here
-- discards a polygon it cannot recover, and the reason that holds is checked
-- rather than incidental.
--
-- `config_key` is what makes that recoverable, so the CHECK requires one or the
-- other: a row with neither stores no region and names nothing to recompute one
-- from, and a query hitting it could only answer "no envelope at t", which is
-- indistinguishable from a frame that genuinely had none.
--
-- `envelope_hash` is the 32 raw bytes of the SHA-256 `reg.envelope.envelope_hash`
-- produces, not its 64 hex characters (issue #55). The digest on the wire is
-- unchanged — `insert_envelope` takes the hex and `envelope_row` returns it —
-- and the CHECK is what keeps a half-width digest out: a truncated hash compares
-- unequal to every other, so every frame would read as a material envelope
-- change and the retention rule would silently stop retaining anything.
--
-- WHY THE HORIZON MAY BE NULL, AND ONLY FOR A CLAMP. A `computed` envelope was
-- integrated over one, and a `declared` envelope carries the declaration's
-- validity window — the interval the policy claimed its body would stay inside
-- the region. A `clamped` envelope has neither: it is the bound enforcement
-- applied to one commanded action at one instant, and the `Verdict` record
-- states no horizon for it (docs/plan.md Phase 4). NULL is that record's silence
-- carried through rather than a plausible number invented at the write.
-- THE OTHER SIDE OF THE BRACKET (issue #82). `area` above is the area of an
-- under-approximation: sampling can only under-cover the true forward reachable
-- set, so it is a lower bound on it and never an upper one. `outer_area` and
-- `outer_radius` are the same frame's horizon-limited **outer** set
-- (`reg.envelope.outer_envelope`), which over-covers. The true reachable set is
-- between them, which is what makes "how good is the sampled envelope" a
-- question this artifact answers rather than one a benchmark answers about a run
-- somebody still has.
--
-- WHY SCALARS EVERYWHERE AND THE POLYGON WHERE THE INNER ONE ALREADY IS (issue
-- #257, option C of #228). The outer region is a deterministic function of the
-- `robot_config` this row names plus the horizon it stores, so retaining its
-- WKB on every row would store the same information twice — once at 16 bytes a
-- frame and once at several kilobytes. `outer_wkb` is therefore retained on
-- exactly the rows that already keep `geometry_wkb`, which is
-- `reg.graph.GEOMETRY_RETENTION`'s existing rule: the two ends of the run, every
-- frame at which an `INTERSECTS` or `CONTACT` relationship begins or ceases, and
-- every posed frame. Those are the frames the artifact already says something
-- happened at, so that is where *could the robot have reached (x, y)* is
-- answerable from a stored row rather than radially; everywhere else the two
-- scalars are what survives. Measured before it was adopted: +0.61% of the
-- transition figure and +0.42% of the per-frame one, against +4.50% and +3.10%
-- for a boundary on every computed row (PR #250 carries the table).
--
-- The last CHECK below is that rule in the schema rather than a convention on
-- top of it: `outer_wkb` is present exactly where `geometry_wkb` and
-- `outer_area` both are. A row C's rule covers and that carries no boundary
-- would be a pointwise answer the artifact silently stopped writing, and a
-- boundary on a row with no inner polygon would be a retention rule no `meta`
-- text states. It carries no comment of its own, and that is not an oversight:
-- SQLite keeps the text of a CREATE statement verbatim in `sqlite_master`, so
-- prose *inside* these parentheses is bytes in every artifact and in every
-- resolution view — including the occurrence level, which retains no envelope
-- row for the rule to be about. Prose out here costs nothing, which is where
-- the argument for the constraint belongs.
-- The same condition as the geometry above applies to the recomputation the
-- other rows promise, and for the same reason.
--
-- AND IT IS THE ROOM-FRAME POLYGON, ON THE SAME TERMS AS THE INNER ONE (issue
-- #191). What is retained is the region placed where the robot was, not the
-- body-frame region about the origin — the two scalars are invariant under that
-- placement and a polygon is not. Handing back a region about the origin for a
-- robot that was elsewhere is the failure `reg.graph.envelope_at`'s refusal
-- exists to stop, and a retained boundary must not reintroduce it.
--
-- AND A RADIUS IS STORED WITH THE FRAME IT IS MEASURED FROM, OR NOT STORED
-- (issue #166). `outer_radius` is a distance from the base to the furthest point
-- the robot can reach — a radius **about a centre**, and until this version
-- nothing in the file named that centre. It was globally known to be the origin,
-- which is a fact about there being no other possibility rather than about the
-- artifact, and it stops being true the moment a `robot_config` row can say
-- where the base was. So the CHECK below requires a `config_key` beside it: that
-- row states the frame, either as its own `base_pose` or, for a config that
-- states none, as `meta[base_frame]`. A radius with neither is a number in
-- metres about a point nobody can name, which compares against declared regions
-- and bounds as though it meant something.
--
-- Both are present exactly for a `computed` envelope. A `declared` region is the
-- policy's claim and a `clamped` one is the bound a verdict applied; neither is
-- a reachable set, so neither has an outer approximation, and inventing one for
-- them would put a number in the record that nothing computed.
CREATE TABLE envelope (
    envelope_key  INTEGER PRIMARY KEY REFERENCES node (node_key),
    envelope_hash BLOB NOT NULL CHECK (length(envelope_hash) = {HASH_BYTES}),
    area          REAL NOT NULL,
    geometry_wkb  BLOB,
    config_key    INTEGER REFERENCES robot_config (config_key),
    horizon       REAL,
    source        TEXT NOT NULL CHECK (source IN ({_SQL_ENVELOPE_SOURCES})),
    outer_area    REAL,
    outer_radius  REAL,
    outer_wkb     BLOB,
    UNIQUE (envelope_hash, source, horizon),
    CHECK (geometry_wkb IS NOT NULL OR config_key IS NOT NULL),
    CHECK ((horizon IS NULL) = (source = 'clamped')),
    CHECK ((outer_area IS NOT NULL) = (source = 'computed')),
    CHECK ((outer_radius IS NULL) = (outer_area IS NULL)),
    -- Strictly positive rather than "at least `area`", which is the invariant a
    -- reader actually wants. `area` is the *simplified* inner region quantized
    -- to two significant figures, and simplification may move a boundary by up
    -- to `GEOM_SIMPLIFY_TOL_M` in either direction, so the two columns are not
    -- two measurements of the same units of the same thing. The bracket is
    -- asserted where the two geometries still exist, in tests/test_graph.py; a
    -- CHECK on the rounded pair would be an invariant that fails a build for a
    -- rounding rather than for a fault. Zero, though, is always a failed
    -- computation: an outer bound of no extent contains no declared region.
    CHECK (outer_area IS NULL OR (outer_area > 0.0 AND outer_radius > 0.0)),
    CHECK (outer_radius IS NULL OR config_key IS NOT NULL),
    CHECK ((outer_wkb IS NOT NULL) = (geometry_wkb IS NOT NULL AND outer_area IS NOT NULL))
);

-- `geometry_wkb` is the entity's world-frame boundary and is present exactly
-- when that boundary does not move. See `insert_entity` for why a moving
-- entity's per-frame position is not stored rather than stored badly.
CREATE TABLE entity (
    entity_key   INTEGER PRIMARY KEY REFERENCES node (node_key),
    kind         TEXT    NOT NULL,
    is_static    INTEGER NOT NULL CHECK (is_static IN (0, 1)),
    geometry_wkb BLOB,
    CHECK ((is_static = 1) = (geometry_wkb IS NOT NULL))
);

-- `src_key` and `dst_key` are `node.node_key` (issue #55). The *kind* stays as
-- text beside each one and is not derived from the key: it says which table the
-- endpoint's payload is in, `FOLLOWS` genuinely runs between two different
-- kinds in the two chains, and an endpoint whose kind had to be discovered by
-- probing six tables would turn a dangling reference into a slow guess.
CREATE TABLE edge (
    edge_id      INTEGER PRIMARY KEY,
    type         TEXT NOT NULL CHECK (type  IN ({_SQL_EDGE_TYPES})),
    layer        TEXT NOT NULL CHECK (layer IN ('A', 'B')),
    src_kind     TEXT NOT NULL CHECK (src_kind IN ({_SQL_NODE_KINDS})),
    src_key      INTEGER NOT NULL REFERENCES node (node_key),
    dst_kind     TEXT NOT NULL CHECK (dst_kind IN ({_SQL_NODE_KINDS})),
    dst_key      INTEGER NOT NULL REFERENCES node (node_key),
    t_start      REAL NOT NULL,
    t_end        REAL NOT NULL,
    overlap_area REAL,
    min_distance REAL,
    CHECK (t_end >= t_start),
    CHECK ((type = 'INTERSECTS') = (overlap_area IS NOT NULL)),
    CHECK ((type = 'SEPARATION') = (min_distance IS NOT NULL))
);

-- THE OCCURRENCE LAYER (issue #35). An event-level view of the same run, in the
-- shape UN R157's DSSAD mandates for automated driving — the only mandated
-- evidence recorder for autonomy that exists (docs/prior-art.md §9). It is
-- **additive**: the edge layer above is unchanged, every existing query still
-- reads it, and the two are two resolutions of one run rather than two builds.
--
-- The columns are DSSAD's data elements, named so the mapping is legible to a
-- reader who knows the regulation:
--
--   `type`        the occurrence flag — which listed event this is
--   `reason`      DSSAD's "reason for the occurrence, where applicable"
--   `t`           the run-relative timestamp, at the resolution recorded in
--                 meta[occurrence_time_resolution_s]
--   `date`        DSSAD's **date** element, `yyyy/mm/dd` UTC, derived from
--                 meta[run_start_utc] + `t`
--   `t_utc`       the same instant absolutely, so DSSAD's ±1.0 s accuracy is a
--                 statement about a wall clock rather than about a float
--   `recorder_version`
--                 the **recorder's** build: the `reg` version plus a digest
--                 binding the envelope parameters that produced the run, both
--                 of which are also in `meta` in full.
--
-- **DSSAD's R157SWIN element is NOT implemented, and the column above is not it
-- (issue #109).** R157SWIN is "the software version identifier present when the
-- event occurred" — of *the automated driving system whose behaviour is under
-- investigation*, so that an occurrence can be attributed to the build that
-- produced the behaviour. Until issue #109 this column was named `sw_version`
-- and this comment presented it as that element. It never was: it identifies
-- `reg`, the tool that was *watching*, and the parameters it watched with.
-- Those are two different pieces of software, and a mapping that offers one
-- where the regulation asks for the other is worse than a mapping with a gap in
-- it, because a column that reads as satisfied is not looked at twice.
--
-- The gap is not filled, because filling it would be a fiction. `reg`'s
-- simulator has no policy vendor and `reg.declare.Declaration` carries no
-- version field, so there is no policy build here to name; inventing a string
-- for the column is the invented default AGENTS.md forbids, one layer up from a
-- parameter. A deployment that does have a policy version is where binding one
-- becomes a real requirement, and it would be a required, caller-supplied input
-- there — the shape `--run-start` and the keyring already have — not a value
-- derived from anything in this process. `reg.graph.OCCURRENCE_RETENTION` says
-- the same thing inside the artifact, so a reader holding only the file learns
-- the element is absent rather than inferring it from a column that is not
-- there. See `docs/prior-art.md` §9.
--
-- **The `date` column arrived in issue #83, and it closes a stated deviation.**
-- Until then there was none, on the argument that a wall-clock date is the
-- ambient value that would break byte-reproducibility. That argument did not
-- hold: key material is likewise not derivable from a seed, and the project
-- handles it by making it a **required caller-supplied input**. `--run-start`
-- is the same kind of input, so determinism is preserved exactly — same seed
-- *and* same declared start, same bytes — and the artifact gains the datum
-- DSSAD's ±1.0 s is an accuracy requirement *on*. Nothing here reads a clock.
--
-- `seq` is emission order, and it is what keeps two events inside one resolution
-- quantum two rows. Coarsening the timestamp loses *when* they happened relative
-- to each other, which is the cost being measured; it must not silently lose one
-- of them, which would be a different and much worse thing.
CREATE TABLE occurrence (
    occurrence_key   INTEGER PRIMARY KEY REFERENCES node (node_key),
    seq              INTEGER NOT NULL UNIQUE,
    type             TEXT    NOT NULL CHECK (type IN ({_SQL_OCCURRENCE_TYPES})),
    layer            TEXT    NOT NULL CHECK (layer IN ('A', 'B')),
    reason           TEXT    NOT NULL,
    t                REAL    NOT NULL,
    date             TEXT    NOT NULL,
    t_utc            TEXT    NOT NULL,
    entity_key       INTEGER REFERENCES entity (entity_key),
    value            REAL,
    recorder_version TEXT    NOT NULL,
    CHECK ((type IN ({_SQL_OCCURRENCE_ENTITY_TYPES})) = (entity_key IS NOT NULL)),
    CHECK ((type IN ({_SQL_OCCURRENCE_VALUED_TYPES})) = (value IS NOT NULL))
);

-- THE LAYER BASIS (issue #252, docs/limitations.md §12 gap 1). One row per
-- input per tagged edge: what the `layer` one row up was computed from, what
-- that input said in this build, where it was read, and the layer that input
-- alone admits. `open_edge` writes it and refuses to write an edge whose tag
-- disagrees with it, so the two cannot part company in a file this module
-- produced — and a reader who did not trust that can recompute the tag from
-- these rows with no document open, which is the whole point.
--
-- **Per edge and not per envelope**, measured rather than argued (issue #249):
-- an envelope row is shared by deduplication while the pose taint is read off
-- the edge's own endpoint, so a per-envelope basis has one answer to give two
-- edges whose bases differ — and a misstatement is worse than a silence.
--
-- `seq` is the order the inputs were derived in, and it is what makes the basis
-- of one edge a *sequence* rather than a set: two rows differing only in value
-- — two endpoints reaching two configurations with different pose provenances —
-- are two inputs and must not collide on a key.
--
-- No index. The basis is read one edge at a time, by primary key, from a report
-- that already holds the edge; an index over `input` would be a page cost per
-- level for a query nothing asks.
CREATE TABLE edge_layer_basis (
    edge_id    INTEGER NOT NULL REFERENCES edge (edge_id),
    seq        INTEGER NOT NULL,
    input      TEXT    NOT NULL CHECK (input IN ({_SQL_BASIS_INPUTS})),
    value      TEXT    NOT NULL CHECK (length(trim(value)) > 0),
    provenance TEXT    NOT NULL,
    layer      TEXT    NOT NULL CHECK (layer IN ('A', 'B')),
    PRIMARY KEY (edge_id, seq)
);

-- Claim 3 is `WHERE layer = ?`; queries 1-4 are `WHERE type = ? AND dst_key = ?`
-- over an interval. Index what the supported question set actually asks. The
-- three edge indexes are the same three they were before issue #55 — none was
-- dropped, because a smaller artifact that answers slower is a different trade
-- and would need measuring rather than assuming. What changed is that each one
-- now carries an integer where it used to carry a 20-byte identifier, three
-- times over.
CREATE INDEX edge_by_layer     ON edge (layer);
CREATE INDEX edge_by_type_dst  ON edge (type, dst_key);
CREATE INDEX edge_by_interval  ON edge (t_start, t_end);

-- The occurrence layer is asked "which events of this type, for this entity",
-- which is the same shape as `edge_by_type_dst` one layer up.
CREATE INDEX occurrence_by_type ON occurrence (type, entity_key);
"""

RECORD_SCHEMA = """
-- THE ATTESTATION RECORDS (issue #45). Milestone 3's `Declaration` and
-- `Verdict`, stored field for field as `reg.declare` and `reg.enforce` signed
-- them. Columns are the dataclass fields, so that reading a row back and
-- reconstructing the record is a rename and nothing else — a store that had to
-- transform a field on the way out would be a store whose output is a different
-- preimage from the one the MAC covers.
--
-- `mac` and `prev_hash` are stored and never recomputed. This module holds no
-- keys; it cannot tell a good MAC from a bad one, and that is the correct
-- capability for it to have. What it must never do is make a bad one verify.
--
-- `seq` is NOT unique here, unlike `occurrence.seq`. Reuse or regression of a
-- declaration's `seq` is the `replay_or_reorder` fault in Phase 4's taxonomy —
-- an artifact that could not hold the record that triggered a fault could not
-- hold the evidence for it either.
--
-- WHY THERE IS NO `CHECK (action_class IN (...))`, AND NONE ON `outcome` OR
-- `fault` BELOW. The three vocabularies are defined once, in
-- `reg.declare.ACTION_CLASSES` and `reg.enforce.OUTCOMES` / `FAULTS`, and
-- restating them here would be a second copy — which is how a value becomes a
-- detectable fault on one side and invisible on the other. Importing them is
-- what this module cannot do: `reg.declare` reaches `reg.stream` through
-- `reg.chain`, `reg.query` imports this module, and Claim 2's "answered from
-- the graph alone" is enforced as a property of the import graph
-- (`tests/test_query.py`). So the vocabulary check lives at both ends of the
-- record's life instead: the dataclasses refuse an out-of-vocabulary value at
-- construction, and `read_declarations` / `read_verdicts` refuse to reconstruct
-- a row carrying one. A value that reached these columns without passing a
-- record — which means raw SQL, which means tampering — is a loud
-- could-not-evaluate on the way out and never a quietly accepted row.
CREATE TABLE declaration (
    declaration_key       INTEGER PRIMARY KEY REFERENCES node (node_key),
    seq                   INTEGER NOT NULL CHECK (seq >= 0),
    t_issued              REAL    NOT NULL,
    horizon               REAL    NOT NULL CHECK (horizon > 0),
    action_class          TEXT    NOT NULL,
    declared_envelope_wkb BLOB    NOT NULL,
    prev_hash             TEXT    NOT NULL,
    mac                   TEXT    NOT NULL
);

-- `declaration_key` is nullable and its absence is a *finding*, not a gap: it is
-- what `no_declaration` and `watchdog_expiry` look like in the record. A verdict
-- that does name one names a declaration this artifact holds — `insert_verdict`
-- refuses a dangling reference, because an `ADJUDICATED` edge pointing at
-- nothing is an audit answer nobody can check.
--
-- It is the declaration's surrogate and not its readable id, and the record read
-- back is unaffected: `read_verdicts` joins `node` to put the id back, so the
-- reconstructed `Verdict` carries the same `declaration_id` the MAC was taken
-- over. The join is the whole difference.
CREATE TABLE verdict (
    verdict_key          INTEGER PRIMARY KEY REFERENCES node (node_key),
    declaration_key      INTEGER REFERENCES declaration (declaration_key),
    seq                  INTEGER NOT NULL CHECK (seq >= 0),
    t                    REAL    NOT NULL,
    outcome              TEXT    NOT NULL,
    fault                TEXT,
    clamped_envelope_wkb BLOB,
    prev_hash            TEXT    NOT NULL,
    mac                  TEXT    NOT NULL,
    -- The two invariants `Verdict.__post_init__` enforces, restated where the
    -- rows live: a PERMIT with a fault says "allowed, and here is what went
    -- wrong", and a CLAMP with no bound says "I limited it to nothing in
    -- particular". Both are could-not-evaluate wearing a decision's clothes.
    -- These name two outcomes rather than enumerating the four — the invariant
    -- is what is being stated, not the vocabulary, which is `reg.enforce`'s.
    CHECK ((outcome = 'PERMIT') = (fault IS NULL)),
    CHECK ((outcome = 'CLAMP') = (clamped_envelope_wkb IS NOT NULL))
);

-- The record that clears a passivation (issue #247). It is enforcement's, like
-- the verdict above and under the same key, and `seq` is a position in the
-- **same** chain rather than a second numbering: sorting `verdict` and
-- `acknowledgment` together by `(seq, node_id)` reproduces the order the
-- enforcer wrote them in, which is what `reg.chain` walks.
--
-- `verdict_key` is NOT NULL, unlike `verdict.declaration_key`. There is no such
-- thing as an acknowledgment of nothing: `Acknowledgment.verdict_id` names the
-- verdict that passivated, `reg.enforce.Enforcer.acknowledge` refuses to issue
-- one when nothing is passivated, and `insert_acknowledgment` refuses one whose
-- verdict this artifact does not hold. A nullable column here would let a
-- pre-emptive acknowledgment — the record the asymmetry exists to prevent — sit
-- in the artifact naming nothing, and an ACKNOWLEDGED edge pointing at nothing
-- is an audit answer nobody can check.
--
-- `reason` is NOT NULL and non-empty is enforced by the dataclass, not here: an
-- acknowledgment with no stated reason is a rubber stamp, and the column would
-- hold '' just as happily as SQLite holds any other string.
CREATE TABLE acknowledgment (
    acknowledgment_key INTEGER PRIMARY KEY REFERENCES node (node_key),
    verdict_key        INTEGER NOT NULL REFERENCES verdict (verdict_key),
    seq                INTEGER NOT NULL CHECK (seq >= 0),
    t                  REAL    NOT NULL,
    fault              TEXT    NOT NULL,
    reason             TEXT    NOT NULL,
    prev_hash          TEXT    NOT NULL,
    mac                TEXT    NOT NULL
);

-- THE EPOCH HEADS (issue #315). One row per closed epoch per chain: the
-- Merkle root over the epoch's records, the Ed25519 checkpoint signature
-- over the root and the epoch's key commitment, the checkpoint public key
-- the signature is checked against, and the head chaining this epoch to the
-- previous one. Written by the builder alongside the records; read by the
-- chain walk's `_verify_epochs`. A chain-sha256-v1 artifact has this table
-- and holds no rows in it — the table arrives with the record layer, not
-- with a schema version bump, because it changes the meaning of no existing
-- table and an old artifact opens and verifies without it. The schema
-- version gate is for readers that would misread; nothing here misreads.
CREATE TABLE epoch_heads (
    chain          TEXT    NOT NULL CHECK (chain IN ('policy', 'enforcement')),
    epoch          INTEGER NOT NULL CHECK (epoch >= 0),
    head           BLOB    NOT NULL,
    merkle_root    BLOB    NOT NULL,
    checkpoint_sig BLOB    NOT NULL,
    key_id         TEXT    NOT NULL,
    PRIMARY KEY (chain, epoch)
);

-- One row per anchored epoch head: the RFC 3161 TimeStampResp DER bytes as
-- the TSA returned them (issue #316). The design doc's schema named
-- PRIMARY KEY (epoch, scheme); epochs are per chain since #315, so the key
-- carries the chain too, the same deviation #315 recorded for epoch_heads.
-- A receipt is opaque bytes to every reader but the TSA adapter: parsing it
-- is `reg.anchor_tsa`'s job, and a token that does not parse is a
-- could-not-evaluate there, never a silent skip here.
CREATE TABLE anchor_receipts (
    chain          TEXT    NOT NULL CHECK (chain IN ('policy', 'enforcement')),
    epoch          INTEGER NOT NULL CHECK (epoch >= 0),
    scheme         TEXT    NOT NULL,
    receipt        BLOB    NOT NULL,
    PRIMARY KEY (chain, epoch, scheme)
);
"""


class StoreError(Exception):
    """A write the schema or the edge vocabulary refuses."""


def possible_layers(edge_type: str) -> frozenset[Layer]:
    """Every layer an edge of this type may carry. Refuses an unknown type."""
    spec = EDGE_SPECS.get(edge_type)
    if spec is None:
        raise StoreError(
            f"{edge_type!r} is not an edge type. Known types: "
            f"{sorted(EDGE_SPECS)}. Adding one means deciding its layer, its "
            "endpoints and its metric in reg.store.EDGE_SPECS — Claim 3 is a "
            "query over the layer tag, so an edge nobody tagged is unusable."
        )
    return frozenset({spec.layer}) if isinstance(spec.layer, str) else spec.layer


def layer_of(edge_type: str) -> Layer:
    """The layer an edge type belongs to. Refuses a type not in the vocabulary."""
    spec = EDGE_SPECS.get(edge_type)
    if spec is None:
        possible_layers(edge_type)  # raises with the full vocabulary
        raise AssertionError  # pragma: no cover - possible_layers always raises
    if not isinstance(spec.layer, str):
        raise StoreError(
            f"the layer of a {edge_type} edge is not a property of its type: it "
            f"is {sorted(spec.layer)} depending on Limits.source (issue #84), so "
            "there is no single answer here and a plausible one would be the "
            "mislabelling this refusal exists to prevent. Read edge.layer off "
            "the row, or reg.envelope.envelope_layer(limits) for an edge about "
            "to be written."
        )
    return spec.layer


def occurrence_layer(occurrence_type: str) -> Layer:
    """The layer an occurrence type belongs to. Refuses one not in the vocabulary."""
    spec = OCCURRENCE_SPECS.get(occurrence_type)
    if spec is None:
        raise StoreError(
            f"{occurrence_type!r} is not an occurrence type. Known types: "
            f"{sorted(OCCURRENCE_SPECS)}. The vocabulary is fixed and small on "
            "purpose (docs/prior-art.md §9): an out-of-vocabulary occurrence is "
            "a detectable fault, not a new row type. Adding one means deciding "
            "its layer, its subject and its metric in "
            "reg.store.OCCURRENCE_SPECS — and having a fixture that produces it."
        )
    return spec.layer


def create(
    path: str | os.PathLike[str], *, record_tables: bool
) -> sqlite3.Connection:
    """Create a fresh artifact at `path` and return an open connection."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)

    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA page_size = {int(PAGE_SIZE)}")
    conn.executescript(SCHEMA)
    if record_tables:
        conn.executescript(RECORD_SCHEMA)

    actual = int(conn.execute("PRAGMA page_size").fetchone()[0])
    if actual != int(PAGE_SIZE):
        conn.close()
        raise StoreError(
            f"{path} was created with a page size of {actual} B, not the "
            f"{int(PAGE_SIZE)} B reg.store.PAGE_SIZE asks for. SQLite fixes the "
            "page size at file creation and ignores a PRAGMA that arrives after "
            "the first page, so this means something wrote to the file before "
            "the schema did."
        )

    put_meta(conn, META_SCHEMA_VERSION, str(SCHEMA_VERSION))
    conn.commit()
    return conn


def has_record_tables(conn: sqlite3.Connection) -> bool:
    """Whether this artifact holds the attestation record tables."""
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name IN "
        f"({', '.join(repr(name) for name in sorted(RECORD_TABLE_NAMES))})"
    ).fetchall()
    present = {str(row["name"]) for row in rows}
    if present == RECORD_TABLE_NAMES:
        return True
    if not present:
        return False
    raise StoreError(
        f"this artifact holds {sorted(present)} but not "
        f"{sorted(RECORD_TABLE_NAMES - present)}. The record layer is both "
        "tables or neither: a verdict whose declaration table is gone names a "
        "record nobody can look up, and a chain walked over half a layer comes "
        "back shorter with no break in it."
    )


def _require_record_tables(conn: sqlite3.Connection, doing: str) -> None:
    """Refuse `doing` on an artifact created without the record tables."""
    if has_record_tables(conn):
        return
    raise StoreError(
        f"this artifact has no declaration and verdict tables, so {doing} is a "
        "could-not-evaluate rather than an empty result. It was created with "
        "`create(..., record_tables=False)` — the build was handed no record "
        "stream — and meta[attestation_records] says so. That is a different "
        "fact from a run that produced no records, and an empty answer here "
        "would be indistinguishable from one."
    )


def node_counts(conn: sqlite3.Connection) -> dict[str, int]:
    """Rows per node kind, every kind in `NODE_TABLES` present."""
    has_records = has_record_tables(conn)
    counts: dict[str, int] = {}
    for kind, (table, _) in NODE_TABLES.items():
        if kind in RECORD_KINDS and not has_records:
            counts[kind] = 0
            continue
        counts[kind] = int(
            conn.execute(
                f"SELECT count(*) AS n FROM {table}"  # noqa: S608
            ).fetchone()["n"]
        )
    return counts


def connect(path: str | os.PathLike[str]) -> sqlite3.Connection:
    """Open an existing artifact read-write. Refuses a file that is not one."""
    path = Path(path)
    if not path.exists():
        raise StoreError(f"{path}: no such file. Nothing was created.")

    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        version = get_meta(conn, META_SCHEMA_VERSION)
    except sqlite3.DatabaseError as exc:
        conn.close()
        raise StoreError(
            f"{path} is not a reg evidence graph: {exc}."
        ) from exc
    if version is None:
        conn.close()
        raise StoreError(
            f"{path} has no {META_SCHEMA_VERSION} in its meta table, so it does "
            "not say which schema it was written against. Refusing to guess."
        )
    if version != str(SCHEMA_VERSION):
        conn.close()
        raise StoreError(
            f"{path} was written against schema version {version}; this build "
            f"understands version {SCHEMA_VERSION}. The column meanings may have "
            "changed, and a query against the wrong ones returns answers rather "
            f"than errors. {_schema_change_summary(version)}"
        )
    return conn


def _schema_change_summary(version: str) -> str:
    """What changed between the file's version and this build's, named."""
    try:
        found = int(version)
    except (TypeError, ValueError):
        return (
            f"This build cannot say what changed: {version!r} is not a version "
            "number it can place against SCHEMA_CHANGES."
        )
    span = [v for v in sorted(SCHEMA_CHANGES) if min(found, SCHEMA_VERSION) < v
            <= max(found, SCHEMA_VERSION)]
    if not span:
        return (
            f"This build cannot say what changed between {found} and "
            f"{SCHEMA_VERSION}: SCHEMA_CHANGES names no version in that span, "
            "so the file was written by a build newer than this one."
        )
    direction = "since" if found < SCHEMA_VERSION else "after"
    changes = "; ".join(f"v{v}: {SCHEMA_CHANGES[v]}" for v in span)
    return f"What changed {direction} v{found} — {changes}."


def to_wkb(geometry: BaseGeometry) -> bytes:
    """A geometry as a WKB blob. Refuses empty and invalid input."""
    if not isinstance(geometry, BaseGeometry):
        raise StoreError(
            f"to_wkb takes a shapely geometry, got {type(geometry).__name__}."
        )
    if geometry.is_empty:
        raise StoreError(
            "refusing to store an empty geometry. Read back it is a region of no "
            "extent, which clears every intersection test that meets it."
        )
    if not geometry.is_valid:
        raise StoreError(
            f"refusing to store an invalid geometry: "
            f"{shapely.is_valid_reason(geometry)}."
        )
    return shapely.to_wkb(geometry)


def from_wkb(blob: bytes) -> BaseGeometry:
    """A WKB blob back to a shapely geometry. The exact inverse of `to_wkb`."""
    if not isinstance(blob, (bytes, bytearray, memoryview)):
        raise StoreError(
            f"from_wkb takes a WKB blob, got {type(blob).__name__}. A NULL "
            "geometry column is an entity whose boundary was never stored, "
            "which is a could-not-evaluate and not an empty polygon."
        )
    return shapely.from_wkb(bytes(blob))


def to_hash(digest: str) -> bytes:
    """A hex envelope digest as the raw bytes the column stores."""
    if not isinstance(digest, str):
        raise StoreError(
            f"an envelope hash must be the hex digest str "
            f"reg.envelope.envelope_hash returns, got "
            f"{type(digest).__name__}."
        )
    try:
        raw = bytes.fromhex(digest)
    except ValueError:
        raise StoreError(
            f"envelope hash {digest!r} is not hex. It is stored as its raw bytes "
            "and read back as hex, so a value that is not a digest could not "
            "survive the round trip."
        ) from None
    if len(raw) != HASH_BYTES:
        raise StoreError(
            f"envelope hash {digest!r} is {len(raw)} bytes; "
            f"reg.envelope.envelope_hash is a SHA-256, which is {HASH_BYTES}. A "
            "narrower digest compares unequal to every full one, so every frame "
            "would read as a material envelope change."
        )
    if raw.hex() != digest:
        raise StoreError(
            f"envelope hash {digest!r} is not lowercase hex. It reads back "
            f"as {raw.hex()!r}, and two spellings of one digest that compare "
            "unequal is the fault this codec exists to prevent."
        )
    return raw


def from_hash(blob: bytes) -> str:
    """Raw digest bytes back to hex. The exact inverse of `to_hash`."""
    if not isinstance(blob, (bytes, bytearray, memoryview)):
        raise StoreError(
            f"from_hash takes the raw digest bytes, got {type(blob).__name__}. A "
            "NULL envelope_hash is an envelope whose digest was never stored, "
            "which is a could-not-evaluate and not an empty string."
        )
    raw = bytes(blob)
    if len(raw) != HASH_BYTES:
        raise StoreError(
            f"an envelope_hash column holds {len(raw)} bytes, not {HASH_BYTES}. "
            "The schema CHECKs the width, so this row was not written by this "
            "module."
        )
    return raw.hex()


def put_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    """Record one provenance fact. Values are text; interpreting them is the"""
    if not isinstance(key, str) or not key:
        raise StoreError(f"meta key must be a non-empty str, got {key!r}.")
    if not isinstance(value, str):
        raise StoreError(
            f"meta[{key!r}] must be a str, got {type(value).__name__}. Values are "
            "text so that reading them back is never a silent coercion."
        )
    existing = get_meta(conn, key)
    if existing is not None and existing != value:
        raise StoreError(
            f"meta[{key!r}] is already {existing!r} and would be overwritten with "
            f"{value!r}. One artifact describes one run."
        )
    conn.execute(
        "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, value)
    )


def get_meta(conn: sqlite3.Connection, key: str) -> str | None:
    """One provenance fact, or `None` if the artifact does not state it."""
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return None if row is None else str(row["value"])


def all_meta(conn: sqlite3.Connection) -> dict[str, str]:
    """The whole provenance block, in key order."""
    rows = conn.execute("SELECT key, value FROM meta ORDER BY key").fetchall()
    return {str(r["key"]): str(r["value"]) for r in rows}


def _geos_version_text() -> str:
    """`shapely.geos_version` as `major.minor.patch`."""
    version = shapely.geos_version
    if not isinstance(version, tuple) or len(version) != 3:
        raise StoreError(
            f"shapely.geos_version is {version!r}, not a three-part version "
            "tuple. This build cannot say which GEOS computed its geometry."
        )
    try:
        return ".".join(str(int(part)) for part in version)
    except (TypeError, ValueError) as exc:
        raise StoreError(
            f"shapely.geos_version is {version!r}, whose parts are not "
            "integers. This build cannot say which GEOS computed its geometry."
        ) from exc


def build_environment() -> dict[str, str]:
    """The environment this interpreter would compute geometry in (issue #200)."""
    probes: tuple[tuple[str, str, Callable[[], object]], ...] = (
        (META_ENV_PYTHON, "platform.python_version()", platform.python_version),
        (META_ENV_NUMPY, "numpy.__version__", lambda: numpy.__version__),
        (META_ENV_SHAPELY, "shapely.__version__", lambda: shapely.__version__),
        (META_ENV_GEOS, "shapely.geos_version", _geos_version_text),
        (META_ENV_PLATFORM_SYSTEM, "platform.system()", platform.system),
        (META_ENV_PLATFORM_MACHINE, "platform.machine()", platform.machine),
    )
    recorded: dict[str, str] = {}
    for key, expression, probe in probes:
        try:
            value = probe()
        except StoreError:
            raise
        except Exception as exc:
            raise StoreError(
                f"meta[{key!r}] cannot be written: {expression} raised "
                f"{type(exc).__name__}: {exc}. The environment a geometry was "
                "computed in is not a thing to guess at."
            ) from exc
        if not isinstance(value, str) or not value.strip():
            raise StoreError(
                f"meta[{key!r}] cannot be written: {expression} reported "
                f"{value!r}. This interpreter cannot say what it computes "
                "geometry with, which is a could-not-evaluate — and an artifact "
                "stating no environment must say so by having no environment "
                "block at all, not by carrying an empty one that reads as a "
                "fact somebody recorded."
            )
        recorded[key] = value
    return recorded


def node_key(conn: sqlite3.Connection, node_id: str) -> int | None:
    """The INTEGER surrogate for a readable node id, or `None` if unknown."""
    row = conn.execute(
        "SELECT node_key FROM node WHERE node_id = ?", (str(node_id),)
    ).fetchone()
    return None if row is None else int(row["node_key"])


def node_id_of(conn: sqlite3.Connection, key: int) -> str | None:
    """The readable id for a surrogate key, or `None` if the artifact has none."""
    row = conn.execute(
        "SELECT node_id FROM node WHERE node_key = ?", (int(key),)
    ).fetchone()
    return None if row is None else str(row["node_id"])


def _intern(conn: sqlite3.Connection, node_id: str) -> int:
    """The surrogate for `node_id`, allocating one on first sight."""
    existing = node_key(conn, node_id)
    if existing is not None:
        return existing
    cursor = conn.execute("INSERT INTO node (node_id) VALUES (?)", (str(node_id),))
    key = cursor.lastrowid
    if key is None:  # pragma: no cover - sqlite3 always sets it on INSERT
        raise StoreError(f"sqlite did not return a node_key for {node_id!r}.")
    return int(key)


def _kind_holding(conn: sqlite3.Connection, key: int) -> str | None:
    """Which node kind's table holds the payload row for `key`, if any."""
    for kind, (table, key_column) in NODE_TABLES.items():
        if kind in RECORD_KINDS and not has_record_tables(conn):
            continue
        row = conn.execute(
            f"SELECT 1 FROM {table} WHERE {key_column} = ?",  # noqa: S608
            (int(key),),
        ).fetchone()
        if row is not None:
            return kind
    return None


def _insert_node(
    conn: sqlite3.Connection,
    kind: str,
    node_id: str,
    row: dict[str, object],
) -> str:
    """Intern `node_id`, write `row` under its surrogate, and return the id."""
    table, key_column = NODE_TABLES[kind]
    node_id = str(node_id)
    key = _intern(conn, node_id)

    existing = conn.execute(
        f"SELECT * FROM {table} WHERE {key_column} = ?", (int(key),)  # noqa: S608
    ).fetchone()
    if existing is not None:
        clash = {
            column: (existing[column], value)
            for column, value in row.items()
            if existing[column] != value
        }
        if clash:
            raise StoreError(
                f"{table} already holds {node_id!r} with different contents: "
                f"{clash}. Node ids are content-derived, so this is "
                "either a hash collision or two different things given one id; "
                "either way the two histories would merge into an answer about "
                "neither."
            )
        return node_id

    held_by = _kind_holding(conn, key)
    if held_by is not None:
        raise StoreError(
            f"{node_id!r} is already the id of a {held_by} in this artifact, and "
            f"a {kind} cannot share it. Node ids are unique across every kind "
            "(reg.store.SCHEMA, the node table): an edge endpoint resolves an id "
            "to one key, and two different things behind one key would merge two "
            "histories into an answer about neither."
        )

    columns = ", ".join((key_column, *row))
    placeholders = ", ".join("?" for _ in range(len(row) + 1))
    conn.execute(
        f"INSERT INTO {table} ({columns}) VALUES ({placeholders})",  # noqa: S608
        (int(key), *row.values()),
    )
    return node_id


def drop_nodes(conn: sqlite3.Connection, kind: str) -> None:
    """Delete every node of `kind`, identity included (issue #55)."""
    if kind not in NODE_TABLES:
        raise StoreError(
            f"{kind!r} is not a node kind. Known kinds: {sorted(NODE_TABLES)}."
        )
    table, key_column = NODE_TABLES[kind]
    conn.execute(
        f"DELETE FROM node WHERE node_key IN (SELECT {key_column} FROM {table})"  # noqa: S608
    )
    conn.execute(f"DELETE FROM {table}")  # noqa: S608


def insert_envelope(
    conn: sqlite3.Connection,
    envelope_id: str,
    *,
    envelope_hash: str,
    area: float,
    geometry: BaseGeometry | None,
    config_id: str | None,
    horizon: float | None,
    source: str,
    outer_area: float | None,
    outer_radius: float | None,
    outer_geometry: BaseGeometry | None,
) -> str:
    """An envelope the artifact retains. Idempotent on `envelope_id`."""
    if source not in ENVELOPE_SOURCES:
        raise StoreError(
            f"envelope source {source!r} is not in the vocabulary "
            f"{ENVELOPE_SOURCES}. docs/plan.md Phase 5 fixes it; an unrecognised "
            "source would make a clamped bound indistinguishable from a declared "
            "one."
        )
    if geometry is None and config_id is None:
        raise StoreError(
            f"envelope {envelope_id!r} would be stored with neither geometry nor "
            "a config_id. Then it holds no region and names nothing to recompute "
            "one from, so every query for the envelope in force at that time "
            "answers 'there was none' — which is what a frame with no envelope "
            "at all looks like."
        )
    if (outer_area is None) != (outer_radius is None):
        raise StoreError(
            f"envelope {envelope_id!r} has outer_area={outer_area!r} and "
            f"outer_radius={outer_radius!r}. They are two projections of one "
            "region and are written together or not at all; one without the "
            "other is half a bracket, which reads as a bracket."
        )
    if (outer_area is None) == (source == "computed"):
        raise StoreError(
            f"envelope {envelope_id!r} has source={source!r} and "
            f"outer_area={outer_area!r}. The outer reachable set belongs to a "
            "computed envelope and to nothing else: a declared region is the "
            "policy's claim and a clamped bound is what a verdict applied, and "
            "neither is a set the robot can reach. A computed envelope missing "
            "it would be an under-approximation with nothing bracketing it, "
            "which is the state issue #82 is about."
        )
    if outer_geometry is not None and outer_area is None:
        raise StoreError(
            f"envelope {envelope_id!r} has source={source!r} and would store an "
            "outer boundary with no outer_area beside it. The boundary belongs "
            "to the outer reachable set, and a row that retains no outer set "
            "has none: a declared region is the policy's claim and a clamped "
            "bound is what a verdict applied, and a polygon stored for either "
            "would be read as the region the robot could not leave."
        )
    if outer_geometry is not None and geometry is None:
        raise StoreError(
            f"envelope {envelope_id!r} would store an outer boundary on a row "
            "that keeps no inner polygon. The boundary is retained where "
            "reg.graph.GEOMETRY_RETENTION already keeps the geometry and "
            "nowhere else (issue #257), so this row is one the stated rule "
            "excludes — and a retention nothing in meta states is one a reader "
            "can only infer from the pattern of NULLs."
        )
    if outer_area is not None and geometry is not None and outer_geometry is None:
        raise StoreError(
            f"envelope {envelope_id!r} retains its inner polygon and an "
            f"outer_area={outer_area!r}, and carries no outer boundary. That is "
            "a row reg.graph.GEOMETRY_RETENTION covers: the rule in this "
            "artifact's own meta table says the outer boundary is kept wherever "
            "the geometry is, so the file would claim a pointwise answer at "
            "this frame and hold a radius. Refused rather than written — the "
            "absence is invisible in every scalar query the row still answers."
        )
    if outer_radius is not None and config_id is None:
        raise StoreError(
            f"envelope {envelope_id!r} would store outer_radius={outer_radius!r} "
            "with no config_id. The radius is measured from the base, and the "
            "configuration is what names the frame the base was in — its own "
            f"base_pose, or meta[{META_BASE_FRAME!r}] for a configuration that "
            "states none. Without it this is a length in metres about a point "
            "nobody can name, which still compares against every declared "
            "region and every bound as though it meant something (issue #166)."
        )
    if (horizon is None) != (source == "clamped"):
        raise StoreError(
            f"envelope {envelope_id!r} has source={source!r} and "
            f"horizon={horizon!r}. A clamped bound is the region applied to one "
            "commanded action and the Verdict record states no horizon for it, so "
            "it is stored as NULL; a computed or a declared envelope has one and "
            "storing it without would drop the interval its region is a claim "
            "about. Neither direction is a value to invent here."
        )

    envelope_id = str(envelope_id)
    digest = to_hash(envelope_hash)
    scalars = {
        "envelope_hash": digest.hex(),
        "area": float(area),
        "horizon": None if horizon is None else float(horizon),
        "source": str(source),
        "outer_area": None if outer_area is None else float(outer_area),
        "outer_radius": None if outer_radius is None else float(outer_radius),
    }
    config_key = (
        None
        if config_id is None
        else _require_node(conn, "RobotConfig", str(config_id))
    )

    existing = envelope_row(conn, envelope_id)
    if existing is None:
        _insert_node(
            conn,
            "Envelope",
            envelope_id,
            {
                **scalars,
                "envelope_hash": digest,
                "geometry_wkb": None if geometry is None else to_wkb(geometry),
                "outer_wkb": (
                    None if outer_geometry is None else to_wkb(outer_geometry)
                ),
                "config_key": config_key,
            },
        )
        return envelope_id

    key = existing["envelope_key"]
    clash = {
        column: (existing[column], value)
        for column, value in scalars.items()
        if existing[column] != value
    }
    if clash:
        raise StoreError(
            f"envelope {envelope_id!r} already exists with different "
            f"contents: {clash}. Node ids are content-derived, so this is either "
            "a hash collision or two different things given one id; either way "
            "the two histories would merge into an answer about neither."
        )
    if config_key is not None and existing["config_key"] is None:
        conn.execute(
            "UPDATE envelope SET config_key = ? WHERE envelope_key = ?",
            (config_key, key),
        )
    if geometry is not None:
        attach_envelope_geometry(conn, envelope_id, geometry, outer_geometry)
    return envelope_id


def attach_envelope_geometry(
    conn: sqlite3.Connection,
    envelope_id: str,
    geometry: BaseGeometry,
    outer_geometry: BaseGeometry | None,
) -> None:
    """Store the polygons on an envelope row that was written without them."""
    envelope_id = str(envelope_id)
    row = envelope_row(conn, envelope_id)
    if row is None:
        raise StoreError(
            f"no envelope with envelope_id={envelope_id!r} to attach geometry to. "
            "An envelope row is written when the envelope changes; attaching to "
            "an id that was never written means the geometry belongs to a frame "
            "the artifact has no record of."
        )
    if (row["outer_area"] is not None) != (outer_geometry is not None):
        raise StoreError(
            f"envelope {envelope_id!r} has outer_area={row['outer_area']!r} and "
            f"was handed outer_geometry={outer_geometry!r}. The row keeps the "
            "inner polygon from here on, and the outer boundary is retained "
            "wherever the inner one is (issue #257): a row with an outer set "
            "must gain its boundary in the same statement, and a row without "
            "one has no boundary to gain."
        )
    blob = to_wkb(geometry)
    outer_blob = None if outer_geometry is None else to_wkb(outer_geometry)
    if row["geometry_wkb"] is not None:
        if bytes(row["geometry_wkb"]) != blob:
            raise StoreError(
                f"envelope {envelope_id!r} already stores a different geometry. "
                "The id is derived from the envelope hash, so two distinct "
                "polygons under it is a collision, not an update."
            )
        if outer_blob is not None and bytes(row["outer_wkb"]) != outer_blob:
            raise StoreError(
                f"envelope {envelope_id!r} already stores a different outer "
                "boundary. Same collision, one region out: the id is derived "
                "from the envelope hash, so two distinct outer sets under it "
                "cannot both be this frame's."
            )
        return
    conn.execute(
        "UPDATE envelope SET geometry_wkb = ?, outer_wkb = ? WHERE envelope_key = ?",
        (blob, outer_blob, row["envelope_key"]),
    )


_ENVELOPE_SELECT = """
SELECT e.envelope_key              AS envelope_key,
       n.node_id                   AS envelope_id,
       lower(hex(e.envelope_hash)) AS envelope_hash,
       e.area                      AS area,
       e.geometry_wkb              AS geometry_wkb,
       e.config_key                AS config_key,
       c.node_id                   AS config_id,
       e.horizon                   AS horizon,
       e.source                    AS source,
       e.outer_area                AS outer_area,
       e.outer_radius              AS outer_radius,
       e.outer_wkb                 AS outer_wkb,
       rc.base_pose                AS base_pose,
       rc.base_pose_source         AS base_pose_source
FROM envelope e
JOIN node n ON n.node_key = e.envelope_key
LEFT JOIN node c ON c.node_key = e.config_key
LEFT JOIN robot_config rc ON rc.config_key = e.config_key
"""


def envelope_row(
    conn: sqlite3.Connection, envelope_id: str
) -> sqlite3.Row | None:
    """One envelope row, or `None` if the artifact has no such envelope."""
    return conn.execute(
        f"{_ENVELOPE_SELECT} WHERE n.node_id = ?", (str(envelope_id),)
    ).fetchone()


def _frame_floats(text: str, what: str) -> tuple[float, float, float]:
    """`x,y,theta` out of the text an artifact states a frame as."""
    try:
        values = [float(part) for part in str(text).split(",")]
    except ValueError as exc:
        raise StoreError(
            f"{what} is {text!r}, not a comma-separated list of numbers."
        ) from exc
    if len(values) != 3:
        raise StoreError(
            f"{what} is {text!r}, which is not the three numbers x,y,theta. "
            "A frame this reader cannot place places nothing, and every "
            "retained outer_radius in the file is about a point it names."
        )
    return (values[0], values[1], values[2])


def envelope_base_frame(conn: sqlite3.Connection, envelope_id: str) -> BaseFrame:
    """The frame this envelope's `outer_radius` is measured about (issue #166)."""
    row = envelope_row(conn, str(envelope_id))
    if row is None:
        raise StoreError(
            f"this artifact holds no envelope {str(envelope_id)!r}, so there is "
            "no radius here and no frame to measure one from."
        )
    if row["outer_radius"] is None:
        raise StoreError(
            f"envelope {str(envelope_id)!r} has source={str(row['source'])!r} "
            "and retains no outer_radius. A declared region is the policy's "
            "claim and a clamped bound is what a verdict applied; neither is a "
            "reachable set, so neither has an outer radius and neither has a "
            "frame one would be measured about."
        )
    if row["base_pose"] is not None:
        pose, source = str(row["base_pose"]), str(row["base_pose_source"])
        try:
            x, y, theta = _frame_floats(
                pose, f"robot_config[{str(row['config_id'])!r}].base_pose"
            )
        except StoreError as exc:
            raise StoreError(
                f"{exc} The radius on envelope {str(envelope_id)!r} is about a "
                f"point that cannot be placed. Its provenance says {source!r}, "
                "which does not help."
            ) from exc
        return BaseFrame(x=x, y=y, theta=theta)

    frame = get_meta(conn, META_BASE_FRAME)
    if frame is None:
        raise StoreError(
            f"envelope {str(envelope_id)!r} retains "
            f"outer_radius={float(row['outer_radius'])!r}, and this artifact "
            f"states neither a base_pose on config {str(row['config_id'])!r} nor "
            f"meta[{META_BASE_FRAME!r}]. That radius is a length in metres "
            "about a point nothing in the file names. Reading it as a radius "
            "about the origin is exactly what an artifact that can hold a moving "
            "base may not let a reader do, so it is a could-not-evaluate."
        )
    x, y, theta = _frame_floats(frame, f"meta[{META_BASE_FRAME!r}]")
    return BaseFrame(x=x, y=y, theta=theta)


def insert_entity(
    conn: sqlite3.Connection,
    entity_id: str,
    kind: str,
    *,
    geometry: BaseGeometry | None,
) -> str:
    """An entity in the entity set. `geometry=None` means it moves."""
    return _insert_node(
        conn,
        "Entity",
        entity_id,
        {
            "kind": str(kind),
            "is_static": 1 if geometry is not None else 0,
            "geometry_wkb": None if geometry is None else to_wkb(geometry),
        },
    )


def insert_occurrence(
    conn: sqlite3.Connection,
    occurrence_id: str,
    *,
    seq: int,
    occurrence_type: str,
    reason: str,
    t: float,
    date: str,
    t_utc: str,
    entity_id: str | None,
    value: float | None,
    recorder_version: str,
) -> str:
    """One DSSAD-shaped occurrence. Every element required, none defaulted."""
    spec = OCCURRENCE_SPECS.get(occurrence_type)
    if spec is None:
        occurrence_layer(occurrence_type)  # raises with the full vocabulary
        raise AssertionError  # pragma: no cover - occurrence_layer always raises

    if not isinstance(reason, str) or not reason.strip():
        raise StoreError(
            f"a {occurrence_type} occurrence was written with reason={reason!r}. "
            "DSSAD records the reason for an occurrence alongside the flag; a "
            "blank one leaves a row saying an event happened and nothing about "
            "which condition produced it."
        )
    if not isinstance(recorder_version, str) or not recorder_version.strip():
        raise StoreError(
            f"a {occurrence_type} occurrence was written with "
            f"recorder_version={recorder_version!r}. That is the recorder's own "
            "build and envelope digest — not DSSAD's R157SWIN, which this "
            "artifact does not implement — and an occurrence carrying none "
            "cannot be checked against the envelope parameters in meta, so "
            "nothing downstream can tell which build's envelope produced it."
        )
    if not isinstance(date, str) or not _DATE_RE.fullmatch(date):
        raise StoreError(
            f"a {occurrence_type} occurrence was written with date={date!r}. "
            "That is DSSAD's date element and it is yyyy/mm/dd. Refusing rather "
            "than storing what was given: a date column half of whose rows are "
            "in another format cannot be compared, sorted or handed over, and "
            "nothing downstream would report it."
        )
    if not isinstance(t_utc, str) or not _INSTANT_RE.fullmatch(t_utc):
        raise StoreError(
            f"a {occurrence_type} occurrence was written with t_utc={t_utc!r}. "
            "An absolute timestamp here is UTC with six fractional digits and a "
            "trailing Z (reg.identity.format_instant) — a local time, or one "
            "with no offset, is an instant only for a reader who already knows "
            "which zone the operator was in."
        )

    entity_key: int | None = None
    if spec.subject == "entity":
        if entity_id is None:
            raise StoreError(
                f"a {occurrence_type} occurrence names an entity and none was "
                "supplied. It is an event *about* something, and one that names "
                "nothing says something happened to somebody."
            )
        entity_key = _require_node(conn, "Entity", str(entity_id))
    elif entity_id is not None:
        raise StoreError(
            f"a {occurrence_type} occurrence is about the run and names no "
            f"entity, but entity_id={entity_id!r} was supplied. Recording it "
            "would put an event in that entity's history that is not about it."
        )

    if spec.metric is not None and value is None:
        raise StoreError(
            f"a {occurrence_type} occurrence carries {spec.metric} and none was "
            "supplied. Writing it as NULL would answer every question about the "
            "quantity with 'no', not with 'unknown'."
        )
    if spec.metric is None and value is not None:
        raise StoreError(
            f"a {occurrence_type} occurrence carries no value, but {value!r} was "
            "supplied. A number in a column nobody can name the units of is not "
            "evidence."
        )

    return _insert_node(
        conn,
        "Occurrence",
        occurrence_id,
        {
            "seq": int(seq),
            "type": str(occurrence_type),
            "layer": spec.layer,
            "reason": str(reason),
            "t": float(t),
            "date": str(date),
            "t_utc": str(t_utc),
            "entity_key": entity_key,
            "value": None if value is None else float(value),
            "recorder_version": str(recorder_version),
        },
    )


_OCCURRENCE_SELECT = """
SELECT o.*,
       n.node_id AS occurrence_id,
       en.node_id AS entity_id
FROM occurrence o
JOIN node n ON n.node_key = o.occurrence_key
LEFT JOIN node en ON en.node_key = o.entity_key
"""


def read_occurrences(
    conn: sqlite3.Connection,
    *,
    occurrence_type: str | None = None,
    entity_id: str | None = None,
    layer: Literal["A", "B"] | None = None,
) -> list[sqlite3.Row]:
    """Occurrences matching the filters, ordered by `(t, seq)`."""
    if occurrence_type is not None:
        occurrence_layer(occurrence_type)  # refuses an unknown type, not []
    clauses: list[str] = []
    params: list[object] = []
    if entity_id is not None:
        key = node_key(conn, str(entity_id))
        if key is None:
            return []
        clauses.append("o.entity_key = ?")
        params.append(key)
    for column, value in (("o.type", occurrence_type), ("o.layer", layer)):
        if value is not None:
            clauses.append(f"{column} = ?")
            params.append(value)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    return list(
        conn.execute(
            f"{_OCCURRENCE_SELECT}{where} ORDER BY o.t, o.seq",  # noqa: S608
            params,
        ).fetchall()
    )


def _record_types() -> tuple[type, type, type]:
    """`(Declaration, Verdict, Acknowledgment)`, imported here, not at module scope."""
    from reg.declare import Declaration
    from reg.enforce import Acknowledgment, Verdict

    return Declaration, Verdict, Acknowledgment


def insert_declaration(conn: sqlite3.Connection, declaration: object) -> str:
    """Store one `Declaration` verbatim. Idempotent on `declaration_id`."""
    _require_record_tables(conn, "storing a declaration")
    declaration_type, _, _ = _record_types()
    if not isinstance(declaration, declaration_type):
        raise StoreError(
            f"insert_declaration takes a reg.declare.Declaration, got "
            f"{type(declaration).__name__}. The record is what is stored; an "
            "object that resembles one has not been through the validation that "
            "makes it a record."
        )
    return _insert_node(
        conn,
        "Declaration",
        declaration.declaration_id,
        {
            "seq": int(declaration.seq),
            "t_issued": float(declaration.t_issued),
            "horizon": float(declaration.horizon),
            "action_class": declaration.action_class,
            "declared_envelope_wkb": declaration.declared_envelope,
            "prev_hash": declaration.prev_hash,
            "mac": declaration.mac,
        },
    )


def insert_verdict(conn: sqlite3.Connection, verdict: object) -> str:
    """Store one `Verdict` verbatim. Idempotent on `verdict_id`."""
    _require_record_tables(conn, "storing a verdict")
    _, verdict_type, _ = _record_types()
    if not isinstance(verdict, verdict_type):
        raise StoreError(
            f"insert_verdict takes a reg.enforce.Verdict, got "
            f"{type(verdict).__name__}."
        )
    declaration_key = (
        None
        if verdict.declaration_id is None
        else _require_node(conn, "Declaration", verdict.declaration_id)
    )
    return _insert_node(
        conn,
        "Verdict",
        verdict.verdict_id,
        {
            "declaration_key": declaration_key,
            "seq": int(verdict.seq),
            "t": float(verdict.t),
            "outcome": verdict.outcome,
            "fault": verdict.fault,
            "clamped_envelope_wkb": verdict.clamped_envelope,
            "prev_hash": verdict.prev_hash,
            "mac": verdict.mac,
        },
    )


def insert_acknowledgment(conn: sqlite3.Connection, ack: object) -> str:
    """Store one `Acknowledgment` verbatim. Idempotent on `ack_id` (issue #247)."""
    _require_record_tables(conn, "storing an acknowledgment")
    _, _, ack_type = _record_types()
    if not isinstance(ack, ack_type):
        raise StoreError(
            f"insert_acknowledgment takes a reg.enforce.Acknowledgment, got "
            f"{type(ack).__name__}. The record is what is stored; an object that "
            "resembles one has not been through the validation that makes it a "
            "record."
        )
    verdict_key = _require_node(conn, "Verdict", ack.verdict_id)
    return _insert_node(
        conn,
        "Acknowledgment",
        ack.ack_id,
        {
            "verdict_key": verdict_key,
            "seq": int(ack.seq),
            "t": float(ack.t),
            "fault": ack.fault,
            "reason": ack.reason,
            "prev_hash": ack.prev_hash,
            "mac": ack.mac,
        },
    )


def insert_epoch_head(conn: sqlite3.Connection, epoch_head: object) -> None:
    """Store one `EpochHead` verbatim. Idempotent on `(chain, epoch)`."""
    _require_record_tables(conn, "storing an epoch head")
    from reg.chain import EpochHead

    if not isinstance(epoch_head, EpochHead):
        raise StoreError(
            f"insert_epoch_head takes a reg.chain.EpochHead, got "
            f"{type(epoch_head).__name__}. The head is what is stored; an "
            "object that resembles one has not been through the validation "
            "that makes it a head."
        )
    row = {
        "head": bytes(epoch_head.head),
        "merkle_root": bytes(epoch_head.merkle_root),
        "checkpoint_sig": bytes(epoch_head.checkpoint_sig),
        "key_id": str(epoch_head.key_id),
    }
    existing = conn.execute(
        "SELECT head, merkle_root, checkpoint_sig, key_id FROM epoch_heads "
        "WHERE chain = ? AND epoch = ?",
        (epoch_head.chain, int(epoch_head.epoch)),
    ).fetchone()
    if existing is not None:
        clash = {
            column: value
            for column, value in row.items()
            if (
                bytes(existing[column])
                if isinstance(value, bytes)
                else str(existing[column])
            )
            != value
        }
        if clash:
            raise StoreError(
                f"epoch_heads already holds epoch {int(epoch_head.epoch)} of "
                f"the {epoch_head.chain!r} chain with different contents "
                f"({sorted(clash)}). Two different histories for one epoch "
                "would merge into an answer about neither."
            )
        return
    conn.execute(
        "INSERT INTO epoch_heads (chain, epoch, head, merkle_root, "
        "checkpoint_sig, key_id) VALUES (?, ?, ?, ?, ?, ?)",
        (
            epoch_head.chain,
            int(epoch_head.epoch),
            row["head"],
            row["merkle_root"],
            row["checkpoint_sig"],
            row["key_id"],
        ),
    )


def store_anchor_receipt(
    conn: sqlite3.Connection,
    chain: str,
    epoch: int,
    scheme: str,
    receipt: bytes,
) -> None:
    """Persist one anchor receipt: the TSA's TimeStampResp DER, verbatim."""
    _require_record_tables(conn, "storing an anchor receipt")
    if chain not in ("policy", "enforcement"):
        raise StoreError(
            f"anchor receipt chain must be 'policy' or 'enforcement', got "
            f"{chain!r}."
        )
    if not isinstance(epoch, int) or isinstance(epoch, bool) or epoch < 0:
        raise StoreError(f"anchor receipt epoch must be a non-negative int, got {epoch!r}.")
    if not isinstance(scheme, str) or not scheme:
        raise StoreError(f"anchor receipt scheme must be a non-empty str, got {scheme!r}.")
    if not isinstance(receipt, bytes) or not receipt:
        raise StoreError(
            f"anchor receipt must be non-empty bytes, got "
            f"{type(receipt).__name__}."
        )
    existing = conn.execute(
        "SELECT receipt FROM anchor_receipts WHERE chain = ? AND epoch = ? "
        "AND scheme = ?",
        (chain, epoch, scheme),
    ).fetchone()
    if existing is not None:
        if bytes(existing["receipt"]) != receipt:
            raise StoreError(
                f"anchor_receipts already holds a different receipt for epoch "
                f"{epoch} of the {chain!r} chain under scheme {scheme!r}. Two "
                "different tokens for one epoch would merge into an answer "
                "about neither."
            )
        return
    conn.execute(
        "INSERT INTO anchor_receipts (chain, epoch, scheme, receipt) "
        "VALUES (?, ?, ?, ?)",
        (chain, epoch, scheme, receipt),
    )


def read_acknowledgments(conn: sqlite3.Connection) -> list:
    """Every stored acknowledgment, reconstructed, ordered by `(seq, ack_id)`."""
    _require_record_tables(conn, "reading the acknowledgments back")
    _, _, ack_type = _record_types()
    rows = conn.execute(
        """
        SELECT a.*, n.node_id AS ack_id, vn.node_id AS verdict_id
        FROM acknowledgment a
        JOIN node n ON n.node_key = a.acknowledgment_key
        JOIN node vn ON vn.node_key = a.verdict_key
        ORDER BY a.seq, n.node_id
        """
    ).fetchall()
    out: list = []
    for row in rows:
        record_id = str(row["ack_id"])
        try:
            out.append(
                ack_type(
                    ack_id=record_id,
                    verdict_id=str(row["verdict_id"]),
                    seq=int(row["seq"]),
                    t=float(row["t"]),
                    fault=str(row["fault"]),
                    reason=str(row["reason"]),
                    prev_hash=str(row["prev_hash"]),
                    mac=str(row["mac"]),
                )
            )
        except ValueError as exc:
            raise StoreError(
                f"acknowledgment row {record_id!r} cannot be reconstructed as the "
                f"record it claims to be: {exc}"
            ) from None
    return out


def _record_bytes(value: object, column: str, record_id: str) -> bytes:
    if not isinstance(value, (bytes, bytearray, memoryview)):
        raise StoreError(
            f"{column} of record {record_id!r} is a {type(value).__name__}, not a "
            "WKB blob. The record's geometry is bytes and is stored as the bytes "
            "it was signed with; anything else here means the row was not written "
            "by this module."
        )
    return bytes(value)


def read_declarations(conn: sqlite3.Connection) -> list:
    """Every stored declaration, reconstructed, ordered by `(seq, declaration_id)`."""
    _require_record_tables(conn, "reading the declarations back")
    declaration_type, _, _ = _record_types()
    rows = conn.execute(
        """
        SELECT d.*, n.node_id AS declaration_id
        FROM declaration d
        JOIN node n ON n.node_key = d.declaration_key
        ORDER BY d.seq, n.node_id
        """
    ).fetchall()
    out: list = []
    for row in rows:
        record_id = str(row["declaration_id"])
        try:
            out.append(
                declaration_type(
                    declaration_id=record_id,
                    seq=int(row["seq"]),
                    t_issued=float(row["t_issued"]),
                    horizon=float(row["horizon"]),
                    action_class=str(row["action_class"]),
                    declared_envelope=_record_bytes(
                        row["declared_envelope_wkb"],
                        "declared_envelope_wkb",
                        record_id,
                    ),
                    prev_hash=str(row["prev_hash"]),
                    mac=str(row["mac"]),
                )
            )
        except ValueError as exc:
            raise StoreError(
                f"declaration row {record_id!r} cannot be reconstructed as the "
                f"record it claims to be: {exc}"
            ) from None
    return out


def read_verdicts(conn: sqlite3.Connection) -> list:
    """Every stored verdict, reconstructed, ordered by `(seq, verdict_id)`."""
    _require_record_tables(conn, "reading the verdicts back")
    _, verdict_type, _ = _record_types()
    rows = conn.execute(
        """
        SELECT v.*, n.node_id AS verdict_id, dn.node_id AS declaration_id
        FROM verdict v
        JOIN node n ON n.node_key = v.verdict_key
        LEFT JOIN node dn ON dn.node_key = v.declaration_key
        ORDER BY v.seq, n.node_id
        """
    ).fetchall()
    out: list = []
    for row in rows:
        record_id = str(row["verdict_id"])
        clamped = row["clamped_envelope_wkb"]
        try:
            out.append(
                verdict_type(
                    verdict_id=record_id,
                    declaration_id=(
                        None
                        if row["declaration_id"] is None
                        else str(row["declaration_id"])
                    ),
                    seq=int(row["seq"]),
                    t=float(row["t"]),
                    outcome=str(row["outcome"]),
                    fault=None if row["fault"] is None else str(row["fault"]),
                    clamped_envelope=(
                        None
                        if clamped is None
                        else _record_bytes(
                            clamped, "clamped_envelope_wkb", record_id
                        )
                    ),
                    prev_hash=str(row["prev_hash"]),
                    mac=str(row["mac"]),
                )
            )
        except ValueError as exc:
            raise StoreError(
                f"verdict row {record_id!r} cannot be reconstructed as the record "
                f"it claims to be: {exc}"
            ) from None
    return out


def insert_robot_config(
    conn: sqlite3.Connection,
    config_id: str,
    q: str,
    qd: str,
    *,
    base_pose: str | None,
    base_pose_source: str | None,
) -> str:
    """A joint configuration that anchors a retained relationship, or an envelope."""
    base_pose = None if base_pose is None else str(base_pose)
    base_pose_source = (
        None if base_pose_source is None else str(base_pose_source)
    )
    if (base_pose is None) != (base_pose_source is None):
        raise StoreError(
            f"robot_config {config_id!r} has base_pose={base_pose!r} and "
            f"base_pose_source={base_pose_source!r}. A room-frame pose whose "
            "provenance nobody stated is what reg.types.BasePose exists to make "
            "impossible, and a provenance with no pose describes the failure "
            "modes of nothing. Both, or neither — and neither says this "
            "artifact records no pose, which is not the same as a base at the "
            "origin."
        )
    if base_pose_source is not None and base_pose_source not in POSE_SOURCES:
        raise StoreError(
            f"base_pose_source={base_pose_source!r} is not in the vocabulary "
            f"{POSE_SOURCES}. It is a reg.types.PoseSource value: what the pose "
            "inherits and over what horizon — integration from a last known "
            "pose, or a map. An unrecognised string is a provenance nobody can "
            "read, and it decides no layer either way."
        )
    if base_pose is not None:
        bolted = get_meta(conn, META_BASE_FRAME)
        if bolted is not None:
            raise StoreError(
                f"robot_config {config_id!r} states base_pose={base_pose!r}, but "
                f"this artifact states meta[{META_BASE_FRAME!r}]={bolted!r} — "
                "that its base does not move and is bolted at that frame. Those "
                "are two different claims about one run, and every retained "
                "outer_radius would then be a radius about whichever centre the "
                "reader picked. An artifact whose base drove states no "
                f"meta[{META_BASE_FRAME!r}]."
            )
    return _insert_node(
        conn,
        "RobotConfig",
        config_id,
        {
            "q": str(q),
            "qd": str(qd),
            "base_pose": base_pose,
            "base_pose_source": base_pose_source,
        },
    )


def config_base_pose(
    conn: sqlite3.Connection, config_id: str
) -> tuple[str, str] | None:
    """The `(base_pose, base_pose_source)` a configuration states, or `None`."""
    row = conn.execute(
        "SELECT c.base_pose AS base_pose, c.base_pose_source AS source "
        "FROM robot_config c JOIN node n ON n.node_key = c.config_key "
        "WHERE n.node_id = ?",
        (str(config_id),),
    ).fetchone()
    if row is None:
        raise StoreError(
            f"no RobotConfig node with id {config_id!r}. A pose read off a "
            "configuration this artifact does not hold would be a pose about "
            "nothing."
        )
    if row["base_pose"] is None:
        return None
    return (str(row["base_pose"]), str(row["source"]))


def _room_frame_endpoint(
    conn: sqlite3.Connection, kind: str, node_key: int
) -> tuple[str, str] | None:
    """The posed configuration one edge endpoint rests on, or `None` (issue #166)."""
    if kind == "RobotConfig":
        row = conn.execute(
            "SELECT n.node_id AS config_id, c.base_pose AS base_pose "
            "FROM robot_config c JOIN node n ON n.node_key = c.config_key "
            "WHERE c.config_key = ?",
            (int(node_key),),
        ).fetchone()
    elif kind == "Envelope":
        row = conn.execute(
            "SELECT n.node_id AS config_id, c.base_pose AS base_pose "
            "FROM envelope e "
            "JOIN robot_config c ON c.config_key = e.config_key "
            "JOIN node n ON n.node_key = c.config_key "
            "WHERE e.envelope_key = ?",
            (int(node_key),),
        ).fetchone()
    else:
        return None
    if row is None or row["base_pose"] is None:
        return None
    return (str(row["config_id"]), str(row["base_pose"]))


def _endpoint_pose_input(
    conn: sqlite3.Connection, kind: str, node_key: int
) -> LayerInput | None:
    """The `base_pose_source` one edge endpoint rests on, as a basis row."""
    if kind == "RobotConfig":
        row = conn.execute(
            "SELECT base_pose_source FROM robot_config WHERE config_key = ?",
            (int(node_key),),
        ).fetchone()
    elif kind == "Envelope":
        row = conn.execute(
            "SELECT c.base_pose_source AS base_pose_source FROM envelope e "
            "JOIN robot_config c ON c.config_key = e.config_key "
            "WHERE e.envelope_key = ?",
            (int(node_key),),
        ).fetchone()
    else:
        return None
    if row is None:
        return None
    stated = row["base_pose_source"]
    return LayerInput(
        name=BASIS_BASE_POSE_SOURCE,
        value=BASIS_NO_POSE if stated is None else str(stated),
        provenance=BASIS_PROVENANCE[BASIS_BASE_POSE_SOURCE],
        layer="A" if stated is None else "B",
    )


def edge_basis(conn: sqlite3.Connection, edge_id: int) -> tuple[LayerInput, ...]:
    """What one edge's `layer` tag was computed from, read back off the file."""
    edge = conn.execute(
        "SELECT layer FROM edge WHERE edge_id = ?", (int(edge_id),)
    ).fetchone()
    if edge is None:
        raise StoreError(
            f"no edge with edge_id={edge_id}, so there is no layer tag of it to "
            "state a basis for."
        )
    rows = conn.execute(
        f"SELECT input, value, provenance, layer FROM {EDGE_BASIS_TABLE} "  # noqa: S608
        "WHERE edge_id = ? ORDER BY seq",
        (int(edge_id),),
    ).fetchall()
    if not rows:
        raise StoreError(
            f"edge {edge_id} carries layer {str(edge['layer'])!r} and this "
            f"artifact holds no {EDGE_BASIS_TABLE} row for it, so what that tag "
            "was computed from is not in the file. That is a could-not-evaluate "
            "about this edge and it does not resolve to 'the tag is right'."
        )
    return tuple(
        LayerInput(
            name=str(row["input"]),
            value=str(row["value"]),
            provenance=str(row["provenance"]),
            layer=str(row["layer"]),  # type: ignore[arg-type]
        )
        for row in rows
    )


def _require_node(conn: sqlite3.Connection, kind: str, node_id: str) -> int:
    """The surrogate key for a node of `kind`, or a `StoreError` naming what is"""
    if kind in RECORD_KINDS:
        _require_record_tables(conn, f"an edge to the {kind} {node_id!r}")
    table, key_column = NODE_TABLES[kind]
    row = conn.execute(
        f"SELECT n.node_key AS node_key FROM node n "  # noqa: S608
        f"JOIN {table} t ON t.{key_column} = n.node_key WHERE n.node_id = ?",
        (str(node_id),),
    ).fetchone()
    if row is None:
        raise StoreError(
            f"no {kind} node with id {node_id!r}. An edge to a node that does not "
            "exist is a dangling reference: every join over it returns nothing, "
            "and nothing is indistinguishable from 'the relationship never held'."
        )
    return int(row["node_key"])


def _endpoint_kind(
    spec_kind: str | frozenset[str], given: str | None, edge_type: str, side: str
) -> str:
    """The node kind for one end of an edge. From the spec unless it says to ask."""
    if isinstance(spec_kind, str):
        if given is not None and given != spec_kind:
            raise StoreError(
                f"a {edge_type} edge always runs from a {spec_kind} on the "
                f"{side} side, but {given!r} was supplied. The endpoint kinds "
                "come from EDGE_SPECS, not from the call site."
            )
        return spec_kind
    if given is None:
        raise StoreError(
            f"a {edge_type} edge joins any of {sorted(spec_kind)} on the {side} "
            f"side, so {side}_kind has to be stated and there is no default to "
            "fall back on. A chain link stored against the wrong table points at "
            "nothing, and a join over it returns nothing — which reads as 'these "
            "records do not follow one another'."
        )
    if given not in spec_kind:
        raise StoreError(
            f"a {edge_type} edge cannot run from a {given!r} on the {side} side; "
            f"the record kinds are {sorted(spec_kind)}."
        )
    return given


def _edge_layer(
    spec_layer: Layer | frozenset[Layer], given: Layer | None, edge_type: str
) -> Layer:
    """The layer one edge carries. From the spec unless the spec says to ask."""
    if isinstance(spec_layer, str):
        if given is not None and given != spec_layer:
            raise StoreError(
                f"a {edge_type} edge is always layer {spec_layer}, but "
                f"{given!r} was supplied. The layer comes from EDGE_SPECS, not "
                "from the call site."
            )
        return spec_layer
    if given is None:
        raise StoreError(
            f"a {edge_type} edge may be layer {sorted(spec_layer)} and which one "
            "it is depends on where its Limits came from, so the layer has to be "
            "stated and there is no default to fall back on (issue #84). "
            "reg.envelope.envelope_layer(limits) is the answer: proprioceptive "
            "bounds give 'A', bounds derived from a perceiver — an ISO/TS 15066 "
            "speed cap — give 'B'. Defaulting to 'A' here would let a Layer B "
            "envelope be quoted as certifiable evidence."
        )
    if given not in spec_layer:
        raise StoreError(
            f"a {edge_type} edge cannot be layer {given!r}; its layers are "
            f"{sorted(spec_layer)}."
        )
    return given


def _edge_basis(
    spec_layer: Layer | frozenset[Layer],
    given: Sequence[LayerInput] | None,
    edge_type: str,
) -> tuple[LayerInput, ...]:
    """The basis rows one edge's caller states. From the caller, or refused."""
    if isinstance(spec_layer, str):
        if given is not None:
            raise StoreError(
                f"a {edge_type} edge is always layer {spec_layer} by its type, so "
                "its type is its basis and there is no basis to state; "
                f"{[item.name for item in given]} was supplied. Writing it would "
                "put a row in the file that decided nothing about the tag, which "
                "is the misstatement the per-edge granularity was chosen over "
                "(issue #249)."
            )
        return ()
    if given is None:
        raise StoreError(
            f"a {edge_type} edge may be layer {sorted(spec_layer)}, so its tag "
            "has to be checkable against what it was computed from, and no basis "
            "was supplied (issue #252). reg.envelope.envelope_layer_basis is the "
            f"answer: it returns {list(ENVELOPE_BASIS_INPUTS)} for the same "
            "arguments reg.envelope.envelope_layer decides the tag from. A "
            "tagged edge with no basis is refused rather than written, because a "
            "basis that can be absent is one no reader can rely on."
        )
    items = tuple(given)
    for item in items:
        if not isinstance(item, LayerInput):
            raise StoreError(
                f"a {edge_type} basis holds LayerInput rows, got "
                f"{type(item).__name__}."
            )
    names = tuple(item.name for item in items)
    if names != ENVELOPE_BASIS_INPUTS:
        raise StoreError(
            f"a {edge_type} edge states basis inputs {list(names)}; its basis is "
            f"{list(ENVELOPE_BASIS_INPUTS)}, in that order. "
            + (
                f"{BASIS_BASE_POSE_SOURCE!r} is not the caller's to state — "
                "open_edge reads it off the endpoint — and "
                if BASIS_BASE_POSE_SOURCE in names
                else ""
            )
            + "a basis missing an input is not a shorter basis: it is an input "
            "nobody stated, which reads downstream as an input that did not "
            "matter."
        )
    return items


def open_edge(
    conn: sqlite3.Connection,
    edge_type: str,
    src_id: str,
    dst_id: str,
    t_start: float,
    *,
    t_end: float | None = None,
    overlap_area: float | None = None,
    min_distance: float | None = None,
    src_kind: str | None = None,
    dst_kind: str | None = None,
    layer: Layer | None = None,
    basis: Sequence[LayerInput] | None = None,
) -> int:
    """Insert an edge and return its `edge_id`. `t_end` defaults to `t_start`."""
    spec = EDGE_SPECS.get(edge_type)
    if spec is None:
        possible_layers(edge_type)  # raises with the full vocabulary
        raise AssertionError  # pragma: no cover - possible_layers always raises

    resolved_src = _endpoint_kind(spec.src_kind, src_kind, edge_type, "src")
    resolved_dst = _endpoint_kind(spec.dst_kind, dst_kind, edge_type, "dst")
    resolved_layer = _edge_layer(spec.layer, layer, edge_type)
    stated_basis = _edge_basis(spec.layer, basis, edge_type)

    metrics = {"overlap_area": overlap_area, "min_distance": min_distance}
    for name, value in metrics.items():
        if name == spec.metric:
            if value is None:
                raise StoreError(
                    f"a {edge_type} edge carries {name} and none was supplied. "
                    "Writing it as NULL would answer every question about the "
                    "quantity with 'no', not with 'unknown'."
                )
        elif value is not None:
            raise StoreError(
                f"a {edge_type} edge does not carry {name}, but {value!r} was "
                f"supplied. Its metric is {spec.metric!r}."
            )

    src_key = _require_node(conn, resolved_src, str(src_id))
    dst_key = _require_node(conn, resolved_dst, str(dst_id))

    if resolved_layer == "A" and (
        posed := _room_frame_endpoint(conn, resolved_src, src_key)
        or _room_frame_endpoint(conn, resolved_dst, dst_key)
    ):
        config_id, pose = posed
        varies = not isinstance(spec.layer, str)
        raise StoreError(
            f"a {edge_type} edge would be written layer 'A', but it rests on "
            f"robot_config {config_id!r}, which states base_pose={pose!r} — a "
            "pose in the room. A room-frame pose is a statement about the "
            "robot's relationship to a map, landmarks or a frame somebody "
            "defined, and no localizer of any kind moves it to Layer A "
            "(docs/sufficiency.md §5.6); everything computed from it inherits "
            "whatever supplied it. "
            + (
                "State layer 'B'."
                if varies
                else f"A {edge_type} edge is always layer 'A' by its type, so "
                "there is no layer to state instead and this write is refused "
                "rather than relabelled: reclassifying the attestation edges is "
                "a change to what this project claims (docs/sufficiency.md §2) "
                "and not something a call site decides. Retain the region "
                "rather than a bound over a base that moved."
            )
        )

    full_basis: list[LayerInput] = list(stated_basis)
    for kind, key in (
        (resolved_src, src_key),
        (resolved_dst, dst_key),
    ):
        found = _endpoint_pose_input(conn, kind, key)
        if found is not None and found not in full_basis:
            full_basis.append(found)
    if isinstance(spec.layer, str):
        full_basis = [
            LayerInput(
                name=BASIS_EDGE_TYPE,
                value=edge_type,
                provenance=BASIS_PROVENANCE[BASIS_EDGE_TYPE],
                layer=spec.layer,
            )
        ]

    derived = layer_from_basis(full_basis)
    if derived != resolved_layer:
        raise StoreError(
            f"a {edge_type} edge would be written layer {resolved_layer!r}, and "
            f"the basis it states admits {derived!r}: "
            + "; ".join(
                f"{item.name}={item.value!r} -> {item.layer}" for item in full_basis
            )
            + ". The tag follows the basis and the weakest input decides it "
            "(issue #252), so a tag that disagrees with what it was computed "
            "from is refused rather than written — a reader who consulted that "
            "basis would be told the tag is checked and get the wrong answer, "
            "which is worse than a file that carried no basis at all."
        )

    t_start = float(t_start)
    t_end = t_start if t_end is None else float(t_end)
    if t_end < t_start:
        raise StoreError(
            f"{edge_type} edge would span [{t_start}, {t_end}], which runs "
            "backwards. A backwards interval matches no time window, so it "
            "disappears from every timeline query instead of erroring."
        )

    cursor = conn.execute(
        """
        INSERT INTO edge (type, layer, src_kind, src_key, dst_kind, dst_key,
                          t_start, t_end, overlap_area, min_distance)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            edge_type,
            resolved_layer,
            resolved_src,
            src_key,
            resolved_dst,
            dst_key,
            t_start,
            t_end,
            overlap_area,
            min_distance,
        ),
    )
    edge_id = cursor.lastrowid
    if edge_id is None:  # pragma: no cover - sqlite3 always sets it on INSERT
        raise StoreError("sqlite did not return an edge_id for the inserted edge.")
    conn.executemany(
        f"INSERT INTO {EDGE_BASIS_TABLE} "  # noqa: S608
        "(edge_id, seq, input, value, provenance, layer) VALUES (?, ?, ?, ?, ?, ?)",
        [
            (edge_id, seq, item.name, item.value, item.provenance, item.layer)
            for seq, item in enumerate(full_basis)
        ],
    )
    return int(edge_id)


def extend_edge(conn: sqlite3.Connection, edge_id: int, t_end: float) -> None:
    """Extend an edge's interval to `t_end`. This is the incremental principle."""
    row = conn.execute(
        "SELECT t_start, t_end FROM edge WHERE edge_id = ?", (int(edge_id),)
    ).fetchone()
    if row is None:
        raise StoreError(f"no edge with edge_id={edge_id}.")

    t_end = float(t_end)
    if t_end < float(row["t_end"]):
        raise StoreError(
            f"edge {edge_id} already spans [{row['t_start']}, {row['t_end']}] and "
            f"extending it to {t_end} would move t_end backwards, discarding time "
            "in which the relationship was observed to hold."
        )
    conn.execute(
        "UPDATE edge SET t_end = ? WHERE edge_id = ?", (t_end, int(edge_id))
    )


_EDGE_SELECT = """
SELECT e.edge_id      AS edge_id,
       e.type         AS type,
       e.layer        AS layer,
       e.src_kind     AS src_kind,
       e.src_key      AS src_key,
       sn.node_id     AS src_id,
       e.dst_kind     AS dst_kind,
       e.dst_key      AS dst_key,
       dn.node_id     AS dst_id,
       e.t_start      AS t_start,
       e.t_end        AS t_end,
       e.overlap_area AS overlap_area,
       e.min_distance AS min_distance
FROM edge e
LEFT JOIN node sn ON sn.node_key = e.src_key
LEFT JOIN node dn ON dn.node_key = e.dst_key
"""


def read_edges(
    conn: sqlite3.Connection,
    *,
    edge_type: str | None = None,
    layer: Literal["A", "B"] | None = None,
    dst_id: str | None = None,
) -> list[sqlite3.Row]:
    """Edges matching the filters, ordered by `(t_start, edge_id)`."""
    if edge_type is not None:
        possible_layers(edge_type)
    clauses: list[str] = []
    params: list[object] = []
    if dst_id is not None:
        key = node_key(conn, str(dst_id))
        if key is None:
            return []
        clauses.append("e.dst_key = ?")
        params.append(key)
    for column, value in (("e.type", edge_type), ("e.layer", layer)):
        if value is not None:
            clauses.append(f"{column} = ?")
            params.append(value)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    return list(
        conn.execute(
            f"{_EDGE_SELECT}{where} ORDER BY e.t_start, e.edge_id",  # noqa: S608
            params,
        ).fetchall()
    )
