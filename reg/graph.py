"""Build the evidence graph from a raw state stream. **The incremental rule.**"""

from __future__ import annotations

import argparse
import hashlib
import os
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from shapely.affinity import affine_transform
from shapely.geometry import Point
from shapely.geometry.base import BaseGeometry
from shapely.ops import unary_union

from reg import __version__, store
from reg.anchor_rekor import RekorClient, RekorV2Committer
from reg.anchor_tsa import Rfc3161Committer, TsaClient
from reg.chain import (
    CHAIN_FORMAT_V1,
    CHAIN_FORMAT_V2,
    EPOCH_RECORDS,
    GENESIS_HASH,
    META_CHAIN_FORMAT,
    META_EPOCH_RECORDS,
    EpochHead,
    KeyringError,
    chain_hash,
    load_keyring,
)
from reg.commit import (
    COMMITMENT_NONE,
    META_COMMITMENT,
    META_COMMITMENT_DECLARATION_HEAD,
    META_COMMITMENT_SIGNATURE,
    META_COMMITMENT_STATEMENT,
    META_COMMITMENT_VERDICT_HEAD,
    META_COMMITMENT_WITNESS,
    SCHEMES,
    ChainHeads,
    Commitment,
    CommitmentError,
    WitnessCommitter,
    chain_heads,
    check_witness_is_independent,
    commitment_statement,
    load_witness,
)
from reg.declare import Declaration, DeclarationError
from reg.enforce import (
    PASSIVATING_FAULTS,
    Acknowledgment,
    EnforcementError,
    Verdict,
)
from reg.envelope import (
    SUBSTEP_DT,
    compute_envelope,
    envelope_hash,
    envelope_layer,
    envelope_layer_basis,
    outer_envelope,
    outer_radius,
)
from reg.identity import (
    DPIA_NONE,
    Disclosures,
    IdentityError,
    OperatorIdKind,
    RunIdentity,
    WorkerNoticeStatus,
)
from reg.kinematics import ORIGIN_FRAME, BaseFrame, link_polygons
from reg.stream import FLOAT_PRECISION, read_comments, read_frames
from reg.tolerances import (
    AREA_QUANT_SIGFIGS,
    DISTANCE_TOL_M,
    GEOM_SIMPLIFY_TOL_M,
    TIME_BASE_MAX_RATE_HZ,
    TIME_TOL_S,
    addressable_instants,
    distance_bucket,
    quantize_area,
    quantize_distance,
    quantize_time,
    simplify_geometry,
)
from reg.types import (
    BasePose,
    Limits,
    LimitSource,
    Obstacle,
    PoseSource,
    ProprioState,
    StateFrame,
    VelocitySource,
)

__all__ = [
    "ATTESTATION_RETENTION",
    "CLAMPED_ENVELOPE_SOURCE",
    "DECLARED_ENVELOPE_SOURCE",
    "ENVELOPE_HORIZON",
    "ENVELOPE_N_SAMPLES",
    "ENVELOPE_RETENTION",
    "ENVELOPE_SEED",
    "ENVELOPE_SOURCE",
    "GEOMETRY_EVIDENCE_EDGES",
    "GEOMETRY_RETENTION",
    "HUMAN_ENTITY_ID",
    "HUMAN_KIND",
    "META_ACKNOWLEDGMENT_COUNT",
    "META_ATTESTATION_RECORDS",
    "META_ATTESTATION_RETENTION",
    "META_DECLARATION_COUNT",
    "META_DPIA_REFERENCE",
    "META_ENVELOPE_RETENTION",
    "META_GEOMETRY_RETENTION",
    "META_OCCURRENCE_RECORDER_VERSION",
    "META_OCCURRENCE_RESOLUTION",
    "META_OCCURRENCE_RETENTION",
    "META_OPERATOR_ID",
    "META_OPERATOR_ID_KIND",
    "META_RUN_START",
    "META_TIME_BASE_DOMAIN",
    "META_TIME_BASE_INSTANTS",
    "META_TIME_BASE_RESOLVES",
    "META_UNIT_ID",
    "META_VERDICT_COUNT",
    "META_WORKER_NOTICE",
    "OCCURRENCE_MATERIAL_EDGES",
    "OCCURRENCE_RETENTION",
    "OCCURRENCE_TIME_RESOLUTION_S",
    "OCCURRENCE_VERDICT_EVENTS",
    "RECOMPUTE_ENVIRONMENT_KEYS",
    "RECORDED_ONLY_ENVIRONMENT_KEYS",
    "TIME_BASE_COLLAPSED",
    "TIME_BASE_DOMAIN",
    "TIME_BASE_RESOLVED",
    "AttestationRecords",
    "BuildResult",
    "GraphBuildError",
    "GraphQueryError",
    "attestation_from_stream",
    "build",
    "envelope_at",
    "envelope_frame",
    "main",
    "quantize_occurrence_time",
    "recompute_environment_differences",
    "recorded_environment",
    "recorder_version",
]

EXIT_OK = 0
EXIT_USAGE = 2

HUMAN_ENTITY_ID = "human"
HUMAN_KIND = "human"

ENVELOPE_SOURCE = "computed"

DECLARED_ENVELOPE_SOURCE = "declared"

CLAMPED_ENVELOPE_SOURCE = "clamped"


ENVELOPE_HORIZON: float = 0.2

ENVELOPE_N_SAMPLES: int = 512

ENVELOPE_SEED: int = 0


GEOMETRY_EVIDENCE_EDGES: frozenset[str] = frozenset({"INTERSECTS", "CONTACT"})


GEOMETRY_RETENTION = (
    "envelope geometry is stored on the first and last frame of the run, on "
    "every frame at which an INTERSECTS or CONTACT relationship with an entity "
    "begins or ceases to hold, and on every frame whose robot_config states a "
    "base_pose; on every other frame the envelope row carries its hash, area, "
    "horizon and source with a NULL geometry_wkb, and the polygon is recomputed "
    "from config_id and the envelope parameters in this meta table "
    "(reg.graph.envelope_at, docs/lossiness.md Discarded #9). The boundary of "
    "the outer reachable set is retained under this same rule and no other: "
    "outer_wkb is present on exactly the rows that carry a geometry_wkb and an "
    "outer_area, so at those frames the question 'could the robot have reached "
    "(x, y)' is answerable from the stored region, and on every other row it is "
    "answerable radially from outer_radius alone. A row this rule covers and "
    "that carries no outer_wkb is refused rather than written, and so is an "
    "outer_wkb on a row it excludes. The posed clause "
    "is not a preference: every term of that recomputation is body-frame, so "
    "for a configuration that states a pose it would return the region a robot "
    "at the origin could reach, and reg.graph.envelope_at refuses it. A row "
    "whose configuration states a pose and whose geometry_wkb is NULL is "
    "therefore an envelope this artifact cannot produce, and the build refuses "
    "to write one. Exact recomputation assumes the same code and the same "
    "shapely version — docs/limitations.md."
)

META_GEOMETRY_RETENTION = "envelope_geometry_retention"


ENVELOPE_RETENTION = (
    "an envelope row is stored on the first and last frame of the run, on every "
    "frame at which an INTERSECTS or CONTACT relationship with an entity begins "
    "or ceases to hold, and on every frame at which an INTERSECTS edge opens. On "
    "every other frame no envelope and no robot_config row is written, and the "
    "frame is addressed by the intervals that span it; there is no per-frame "
    "node in this schema. A frame the HAS_ENVELOPE intervals do not cover is a "
    "frame whose envelope this artifact does not retain, and reg.graph."
    "envelope_at refuses it rather than returning a neighbouring frame's polygon "
    "(docs/lossiness.md Discarded #10, Unanswerable #1). A HAS_ENVELOPE interval "
    "that spans several frames asserts the envelope was unchanged across all of "
    "them: the builder computes it at every frame and compares the hash, and "
    "only extends where the hash held."
)

META_ENVELOPE_RETENTION = "envelope_row_retention"


OCCURRENCE_TIME_RESOLUTION_S: float = 1.0

OCCURRENCE_MATERIAL_EDGES: dict[str, tuple[str, str]] = {
    "INTERSECTS": ("envelope_entered", "envelope_left"),
    "CONTACT": ("contact_began", "contact_ended"),
}

OCCURRENCE_VERDICT_EVENTS: dict[str, str] = {
    "VETO": "declaration_vetoed",
    "CLAMP": "action_clamped",
    "SAFE_STATE": "safe_state_entered",
}

OCCURRENCE_REASONS: dict[str, str] = {
    "run_began": "the first frame of the recorded run",
    "run_ended": "the last frame of the recorded run",
    "envelope_entered": (
        "the entity began to intersect the robot's computed reachable envelope"
    ),
    "envelope_left": (
        "the entity ceased to intersect the robot's computed reachable envelope"
    ),
    "contact_began": "the robot body and the entity began to intersect",
    "contact_ended": "the robot body and the entity ceased to intersect",
    "closest_approach": (
        "the smallest robot-to-entity separation observed in the run, at the "
        "earliest frame it was observed at"
    ),
    "declaration_vetoed": (
        "enforcement refused a declaration outright; the verdict of the same "
        "instant names which of the nine faults it was refused for"
    ),
    "action_clamped": (
        "a commanded action lay outside the declared envelope and was bounded to "
        "it rather than permitted as issued"
    ),
    "safe_state_entered": (
        "enforcement passivated the robot; recovery needs a fresh accepted "
        "declaration and an acknowledgment, and is not automatic"
    ),
    "reintegrated": (
        "enforcement resumed adjudicating commanded actions after a passivation"
    ),
    "escalation_failed": (
        "a declaration was issued while passivated and unacknowledged and was "
        "not an escalation, which is the one fault in the taxonomy with no "
        "transport-protocol analogue"
    ),
}

OCCURRENCE_RETENTION = (
    "an occurrence row is written for a semantically material event and for "
    "nothing else: run_began and run_ended at the two ends of the run; "
    "envelope_entered and envelope_left at the frames an INTERSECTS "
    "relationship with an entity begins and ceases to hold; contact_began and "
    "contact_ended likewise for CONTACT; one closest_approach per entity, "
    "at the earliest frame at which the run's smallest quantized separation to "
    "that entity was observed, carrying that separation in metres; and one "
    "enforcement event per verdict that decided something — declaration_vetoed "
    "per VETO, action_clamped per CLAMP, escalation_failed per SAFE_STATE "
    "raised for an escalation failure, safe_state_entered at the verdict that "
    "passivated the enforcer, and reintegrated at the first action adjudicated "
    "after a passivation ended. A PERMIT produces none: a permitted action is "
    "the run proceeding, and one row per permitted action is one row per frame. "
    "A SAFE_STATE emitted while already passivated produces none either — it "
    "reports a passivation this layer has already recorded, and repeating it "
    "would count the frames a stopped robot did not move. Nothing is "
    "written when a metric merely crosses a quantization boundary — those are "
    "the transitions the edge layer records, and recording them here would "
    "reintroduce the per-frame cost this layer exists to measure against. Every "
    "timestamp is rounded to the nearest occurrence_time_resolution_s in this "
    "meta table, so this layer locates an event only to that resolution and "
    "nothing may report finer from it. A relationship still holding at the last "
    "frame gets no envelope_left or contact_ended; run_ended bounds it. The "
    "vocabulary is fixed (reg.store.OCCURRENCE_SPECS): an occurrence type "
    "outside it is a fault, not a new kind of row, and the absence of a type "
    "from this artifact means the event did not happen rather than that this "
    "build had no name for it. Every row carries DSSAD's date element and an "
    "absolute t_utc beside the run-relative t, both derived from the "
    "run_start_utc in this meta table by adding the row's own quantized t — so "
    "the resolution above is an accuracy on a wall clock, which is what the "
    "requirement is about, and not on a float with no clock behind it. That "
    "start is declared by the caller and never read from the building host's "
    "clock, so the artifact stays byte-reproducible: same seed and same "
    "declared start, same bytes. It is a claim by whoever built this file, "
    "exactly as the records are, and it is what makes the run correlatable with "
    "the other logs in the cell. DSSAD's R157SWIN element is NOT implemented "
    "here: it identifies the system under investigation, and nothing in this "
    "prototype has a policy version to bind, so no row carries one. The "
    "recorder_version column is the evidence tool's own build and envelope "
    "digest — a different piece of software — and must not be read as it."
)

META_OCCURRENCE_RETENTION = "occurrence_retention"
META_OCCURRENCE_RESOLUTION = "occurrence_time_resolution_s"
META_OCCURRENCE_RECORDER_VERSION = "occurrence_recorder_version"


ATTESTATION_RETENTION = (
    "every Declaration, every Verdict and every Acknowledgment the run produced "
    "is stored in full and "
    "verbatim — every field, including prev_hash and mac, exactly as the record "
    "was signed. Nothing is summarised, sampled or dropped (docs/lossiness.md "
    "Retained #4 and #5), and nothing is re-signed or re-hashed on the way in: "
    "this artifact cannot repair a record and cannot launder one, and a record "
    "read back out of it verifies, or fails to, exactly as it did before it was "
    "written. A DECLARED edge runs from each declaration to the region it "
    "claimed, spanning that declaration's own validity window [t_issued, "
    "t_issued + horizon]. An ADJUDICATED edge runs from each verdict to the "
    "declaration it adjudicated, at the instant of the commanded action: there "
    "is one per verdict and NOT one per declaration, because a verdict is per "
    "commanded action and one declaration is routinely adjudicated PERMIT and "
    "later CLAMP, so a count of ADJUDICATED edges is a count of adjudications. "
    "A verdict naming no declaration — which is what no_declaration and "
    "watchdog_expiry look like in the record — has no ADJUDICATED edge, and that "
    "absence is the finding. An ENFORCED edge runs from a verdict to the bound "
    "it actually applied and exists only for a CLAMP: a PERMIT bounds nothing, "
    "and a VETO or a SAFE_STATE permits no action to bound. An ACKNOWLEDGED edge "
    "runs from each acknowledgment to the verdict whose passivation it cleared, "
    "at the instant the acknowledgment was made; there is exactly one per "
    "acknowledgment, its verdict is required rather than nullable, and a "
    "passivating verdict with no such edge pointing at it was never acknowledged "
    "in this run. A FOLLOWS edge links "
    "each record to its predecessor in its own chain; declarations chain under "
    "the policy key, and verdicts and acknowledgments interleave into one chain "
    "under the enforcement key, so this artifact "
    "holds two chains and each begins at the genesis hash. Record timestamps are "
    "stored as the record carries them and are NOT quantized to the tolerance "
    "the edge layer's endpoints use — the record commits to its own instants and "
    "the MAC covers them. Declared and clamped envelope geometry is always "
    "stored: the envelope_geometry_retention rule discards a polygon only where "
    "it can be recomputed from a robot_config in this file, and a bound that came "
    "from a policy is not a function of any configuration here. The absence of "
    "the declaration_count key from this meta table means this build was given "
    "no record stream at all, which is not the same fact as a run that produced "
    "no records, and the same holds of acknowledgment_count: absent means no "
    "stream was offered, and 0 means this run passivated nothing or nobody "
    "cleared what it passivated."
)

META_ATTESTATION_RETENTION = "attestation_retention"

META_ATTESTATION_RECORDS = "attestation_records"
META_DECLARATION_COUNT = "declaration_count"
META_VERDICT_COUNT = "verdict_count"
META_ACKNOWLEDGMENT_COUNT = "acknowledgment_count"


TIME_BASE_DOMAIN = (
    f"{TIME_BASE_MAX_RATE_HZ:g} addressable instants per second, whatever rate "
    "the stream was sampled at. The per-frame predicates of docs/lossiness.md "
    "hold exactly when time_base_addressable_instants == frame_count; "
    "docs/limitations.md \u00a75 is what a claim inherits when it does not."
)

META_TIME_BASE_DOMAIN = "time_base_domain"
META_TIME_BASE_INSTANTS = "time_base_addressable_instants"
META_TIME_BASE_RESOLVES = "time_base_resolves_frames"

TIME_BASE_RESOLVED = "yes"
TIME_BASE_COLLAPSED = "no"

META_RUN_START = "run_start_utc"
META_UNIT_ID = "unit_id"
META_OPERATOR_ID = "operator_id"

META_WORKER_NOTICE = "worker_notice"
META_DPIA_REFERENCE = "dpia_reference"
META_OPERATOR_ID_KIND = "operator_id_kind"

META_N_SAMPLES = "envelope_n_samples"
META_ENVELOPE_SEED = "envelope_seed"
META_SUBSTEP_DT = "envelope_substep_dt_s"
META_LIMITS_LINK_LENGTHS = "limits_link_lengths"
META_LIMITS_LINK_RADIUS = "limits_link_radius"
META_LIMITS_Q_MIN = "limits_q_min"
META_LIMITS_Q_MAX = "limits_q_max"
META_LIMITS_QD_MAX = "limits_qd_max"
META_LIMITS_QDD_MAX = "limits_qdd_max"

META_LIMITS_BASE_BOUNDS = "limits_base_bounds"

META_LIMITS_SOURCE = "limits_source"

RECOMPUTE_ENVIRONMENT_KEYS = (
    store.META_ENV_PLATFORM_SYSTEM,
    store.META_ENV_PLATFORM_MACHINE,
    store.META_ENV_SHAPELY,
    store.META_ENV_GEOS,
    store.META_ENV_NUMPY,
)

RECORDED_ONLY_ENVIRONMENT_KEYS = (store.META_ENV_PYTHON,)


class GraphBuildError(Exception):
    """The stream could not be turned into an evidence graph."""


class GraphQueryError(Exception):
    """A question the artifact cannot answer, named rather than approximated."""


@dataclass(frozen=True)
class AttestationRecords:
    """One run's signed record stream, as the producers emitted it."""

    declarations: tuple[Declaration, ...]
    verdicts: tuple[Verdict, ...]
    acknowledgments: tuple[Acknowledgment, ...]
    epoch_heads: tuple[EpochHead, ...] = ()
    epoch_records: int = EPOCH_RECORDS

    def __post_init__(self) -> None:
        for name, expected in (
            ("declarations", Declaration),
            ("verdicts", Verdict),
            ("acknowledgments", Acknowledgment),
        ):
            values = getattr(self, name)
            if not isinstance(values, tuple):
                raise GraphBuildError(
                    f"AttestationRecords.{name} must be a tuple, got "
                    f"{type(values).__name__}. A generator would be consumed by "
                    "the first pass over it and the second would see an empty "
                    "run."
                )
            for i, value in enumerate(values):
                if not isinstance(value, expected):
                    raise GraphBuildError(
                        f"AttestationRecords.{name}[{i}] is a "
                        f"{type(value).__name__}, not a {expected.__name__}. The "
                        "record is what is stored; an object that resembles one "
                        "has not been through the validation that makes it a "
                        "record."
                    )
        if not isinstance(self.epoch_heads, tuple):
            raise GraphBuildError(
                f"AttestationRecords.epoch_heads must be a tuple, got "
                f"{type(self.epoch_heads).__name__}."
            )
        for i, head in enumerate(self.epoch_heads):
            if not isinstance(head, EpochHead):
                raise GraphBuildError(
                    f"AttestationRecords.epoch_heads[{i}] is a "
                    f"{type(head).__name__}, not an EpochHead."
                )
        if (
            not isinstance(self.epoch_records, int)
            or isinstance(self.epoch_records, bool)
            or self.epoch_records <= 0
        ):
            raise GraphBuildError(
                f"AttestationRecords.epoch_records must be a positive int, "
                f"got {self.epoch_records!r}. It is the epoch size the "
                "signers closed epochs at, and the walk reads it back."
            )

    @property
    def enforcement_chain(self) -> tuple[Verdict | Acknowledgment, ...]:
        """The verdicts and acknowledgments in one order: the enforcer's own."""
        merged: list[Verdict | Acknowledgment] = [*self.verdicts, *self.acknowledgments]
        merged.sort(key=lambda record: (int(record.seq), _record_id(record)))
        return tuple(merged)


@dataclass(frozen=True)
class BuildResult:
    """What a build produced. Returned so callers do not re-query to find out."""

    path: Path
    frames: int
    edges: dict[str, int]
    nodes: dict[str, int]
    size_bytes: int
    addressable_instants: int

    @property
    def total_edges(self) -> int:
        return sum(self.edges.values())

    @property
    def time_base_resolves_frames(self) -> bool:
        """Whether every frame of this run has its own address in the artifact."""
        return self.addressable_instants == self.frames


@dataclass
class _Active:
    """An edge currently being extended, and the quantized value it holds at."""

    edge_id: int
    compare: object
    edge_type: str


@dataclass(frozen=True)
class _Observation:
    """One relationship observed at one frame, already quantized."""

    edge_type: str
    src: Callable[[], str]
    dst: Callable[[], str]
    compare: object
    overlap_area: float | None = None
    min_distance: float | None = None


def _joint_text(values: np.ndarray) -> str:
    """`q` or `qd` as text, at the raw stream's own precision."""
    return ",".join(f"{float(v):.{FLOAT_PRECISION}f}" for v in np.asarray(values))


def _frame_text(base: BaseFrame) -> str:
    """A base frame as `x,y,theta`, at the raw stream's own precision."""
    return ",".join(
        f"{float(v):.{FLOAT_PRECISION}f}" for v in (base.x, base.y, base.theta)
    )


def _pose_columns(
    base_pose: BasePose | None, where: str
) -> tuple[str | None, str | None]:
    """The two `robot_config` columns a frame's base pose writes (issue #191)."""
    if base_pose is None:
        return None, None
    if not isinstance(base_pose, BasePose):
        raise GraphBuildError(
            f"{where} states a base pose of type "
            f"{type(base_pose).__name__}, which is not a reg.types.BasePose. "
            "Three numbers that happen to place a base carry no provenance, and "
            "the provenance is half of what the artifact records about a "
            "room-frame pose."
        )
    source = base_pose.source
    if not isinstance(source, PoseSource):
        raise GraphBuildError(
            f"{where} states base_pose=({base_pose.x!r}, {base_pose.y!r}, "
            f"{base_pose.theta!r}) whose source is {source!r} and not a "
            "reg.types.PoseSource. A room-frame pose whose provenance nobody "
            "stated is what BasePose exists to make impossible; writing the "
            "pose with a NULL base_pose_source is refused by the schema and "
            "dropping the pose instead would make a run whose base drove "
            "indistinguishable from one that recorded none. This is a "
            "could-not-evaluate."
        )
    text = ",".join(
        f"{float(v):.{FLOAT_PRECISION}f}"
        for v in (base_pose.x, base_pose.y, base_pose.theta)
    )
    return text, source.value


def _frame_base(frame: StateFrame, where: str) -> BaseFrame:
    """The frame this run's geometry is measured in, for one stream frame."""
    if frame.base_pose is None:
        return ORIGIN_FRAME
    _pose_columns(frame.base_pose, where)  # refuse a pose with no provenance
    pose = frame.base_pose
    return BaseFrame(x=pose.x, y=pose.y, theta=pose.theta)


def _place(geometry: BaseGeometry, base: BaseFrame) -> BaseGeometry:
    """A body-frame region rigidly placed at `base`. The room-frame envelope."""
    if base == ORIGIN_FRAME:
        return geometry
    cos, sin = float(np.cos(base.theta)), float(np.sin(base.theta))
    return affine_transform(geometry, (cos, -sin, sin, cos, base.x, base.y))


def _digest(*parts: str) -> str:
    return hashlib.sha256("\x00".join(parts).encode("utf-8")).hexdigest()[:16]


def _float_text(value: float) -> str:
    """A float for the meta table. `repr` round-trips exactly; `str` may not."""
    return repr(float(value))


def _already(node_id: str) -> Callable[[], str]:
    """An `_Observation` endpoint that is already in the store."""
    return lambda: node_id


def _array_text(values: np.ndarray) -> str:
    return ",".join(_float_text(v) for v in np.asarray(values, dtype=float))


class _FrameNodes:
    """Lazily writes the nodes one frame *would* need, if an edge anchors one."""

    def __init__(
        self,
        conn,
        *,
        t: float,
        envelope: BaseGeometry,
        envelope_digest: str,
        horizon: float,
        outer: BaseGeometry,
        outer_area: float,
        outer_radius: float,
        q_text: str,
        qd_text: str,
        base_pose: BasePose | None,
    ) -> None:
        self._conn = conn
        self._t = t
        self._envelope = envelope
        self._envelope_digest = envelope_digest
        self._horizon = horizon
        self._outer = outer
        self._outer_area = outer_area
        self._outer_radius = outer_radius
        self._q_text = q_text
        self._qd_text = qd_text
        self._pose_text, self._pose_source_text = _pose_columns(
            base_pose, f"the frame at t={t}"
        )
        self._envelope_id = "env_" + _digest(
            ENVELOPE_SOURCE, f"{horizon:.9f}", envelope_digest
        )
        self._config_id = "cfg_" + _digest(
            q_text,
            qd_text,
            *(
                ()
                if self._pose_text is None
                else (self._pose_text, str(self._pose_source_text))
            ),
        )
        self._keep_geometry = self._pose_text is not None
        self._retained = False

    @property
    def t(self) -> float:
        """This frame's timestamp, already quantized to `TIME_TOL_S`."""
        return self._t

    @property
    def digest(self) -> str:
        """The envelope's identity at this frame. What `HAS_ENVELOPE` compares."""
        return self._envelope_digest

    @property
    def posed(self) -> bool:
        """Whether this frame's configuration states a room-frame base pose."""
        return self._pose_text is not None

    @property
    def retained(self) -> bool:
        """Whether this frame's `Envelope` row was written."""
        return self._retained

    def envelope_node(self) -> str:
        """The `Envelope` row for this frame, with the config it came from."""
        self._retained = True
        if self.posed and not self._keep_geometry:
            raise GraphBuildError(
                f"the envelope row for the frame at t={self._t} would be "
                f"written with a NULL geometry_wkb, and its configuration "
                f"{self._config_id!r} states base_pose={self._pose_text!r}. "
                "Every term of the recomputation that NULL promises is "
                "body-frame, so reg.graph.envelope_at refuses such a row rather "
                "than handing back the region a robot at the origin could "
                "reach — which would leave the polygon recoverable from "
                "nothing. GEOMETRY_RETENTION keeps the geometry on every frame "
                "whose configuration states a pose, and this row would break "
                "the rule this artifact's own meta table states."
            )
        config_id = self.config()
        return store.insert_envelope(
            self._conn,
            self._envelope_id,
            envelope_hash=self._envelope_digest,
            area=quantize_area(self._envelope.area),
            geometry=self._envelope if self._keep_geometry else None,
            config_id=config_id,
            horizon=self._horizon,
            source=ENVELOPE_SOURCE,
            outer_area=self._outer_area,
            outer_radius=self._outer_radius,
            outer_geometry=self._outer if self._keep_geometry else None,
        )

    def config(self) -> str:
        """The `RobotConfig` row for this frame, with the base pose it states."""
        return store.insert_robot_config(
            self._conn,
            self._config_id,
            self._q_text,
            self._qd_text,
            base_pose=self._pose_text,
            base_pose_source=self._pose_source_text,
        )

    def keep_geometry(self) -> None:
        """This frame is one `GEOMETRY_RETENTION` keeps the polygon for."""
        self._keep_geometry = True
        self.envelope_node()


def quantize_occurrence_time(t: float, resolution: float) -> float:
    """An instant rounded to the nearest multiple of `resolution`."""
    resolution = float(resolution)
    if not np.isfinite(resolution) or resolution <= 0.0:
        raise GraphBuildError(
            f"occurrence_resolution_s={resolution!r}. A timestamp resolution has "
            "to be finite and positive to have a nearest multiple. This is the "
            "parameter the resolution curve varies, so it is stated by the "
            "caller and never inferred."
        )
    t = float(t)
    if not np.isfinite(t):
        raise GraphBuildError(
            f"an occurrence at t={t!r} cannot be timestamped. A non-finite "
            "instant has no place in the run, and rounding it would produce a "
            "timestamp no comparison downstream can reject."
        )
    return round(t / resolution) * resolution


def recorder_version(
    *, horizon: float, n_samples: int, seed: int, substep_dt: float
) -> str:
    """The **recorder's** build and envelope parameters. Not DSSAD's `R157SWIN`."""
    return "reg-" + __version__ + "+env-" + _digest(
        _float_text(horizon),
        str(int(n_samples)),
        str(int(seed)),
        _float_text(substep_dt),
    )[:8]


class _OccurrenceLog:
    """Emits the occurrence layer as the build walks the stream, in order."""

    def __init__(
        self, conn, *, resolution: float, stamp: str, identity: RunIdentity
    ) -> None:
        quantize_occurrence_time(0.0, resolution)
        self._conn = conn
        self._resolution = float(resolution)
        self._stamp = stamp
        self._identity = identity
        self._seq = 0
        self._closest: dict[str, tuple[int, float, float]] = {}
        self._passivated = False

    @property
    def count(self) -> int:
        """How many occurrences have been emitted. Zero is a legitimate answer"""
        return self._seq

    def _emit(
        self,
        occurrence_type: str,
        *,
        t: float,
        entity_id: str | None = None,
        value: float | None = None,
    ) -> None:
        reason = OCCURRENCE_REASONS.get(occurrence_type)
        if reason is None:  # pragma: no cover - the vocabulary is checked in CI
            raise GraphBuildError(
                f"no reason is stated for occurrence type {occurrence_type!r}. "
                "DSSAD records a reason beside every flag, and inventing one "
                "here would put prose in the artifact that nobody wrote down."
            )
        seq = self._seq
        self._seq += 1
        t_q = quantize_occurrence_time(t, self._resolution)
        occurrence_id = "occ_" + _digest(
            str(seq),
            occurrence_type,
            "" if entity_id is None else entity_id,
            _float_text(t_q),
            "" if value is None else _float_text(value),
        )
        store.insert_occurrence(
            self._conn,
            occurrence_id,
            seq=seq,
            occurrence_type=occurrence_type,
            reason=reason,
            t=t_q,
            date=self._identity.date(t_q),
            t_utc=self._identity.timestamp_utc(t_q),
            entity_id=entity_id,
            value=value,
            recorder_version=self._stamp,
        )

    def run_began(self, t: float) -> None:
        self._emit("run_began", t=t)

    def run_ended(self, t: float) -> None:
        self._emit("run_ended", t=t)

    def relationship_began(self, edge_type: str, entity_id: str, t: float) -> None:
        """A relationship that was not holding now holds. Ignores the rest."""
        pair = OCCURRENCE_MATERIAL_EDGES.get(edge_type)
        if pair is not None:
            self._emit(pair[0], t=t, entity_id=entity_id)

    def relationship_ended(self, edge_type: str, entity_id: str, t: float) -> None:
        """A relationship that was holding no longer does."""
        pair = OCCURRENCE_MATERIAL_EDGES.get(edge_type)
        if pair is not None:
            self._emit(pair[1], t=t, entity_id=entity_id)

    def separation_observed(
        self, entity_id: str, *, bucket: int, distance: float, t: float
    ) -> None:
        """One frame's separation to one entity. Emits nothing; tracks the least."""
        current = self._closest.get(entity_id)
        if current is None or bucket < current[0]:
            self._closest[entity_id] = (int(bucket), float(distance), float(t))

    def verdict_recorded(self, verdict: Verdict) -> None:
        """One verdict's entry in the event layer, or nothing. Layer A."""
        outcome = str(verdict.outcome)
        fault = None if verdict.fault is None else str(verdict.fault)
        t = float(verdict.t)

        if self._passivated and outcome in ("PERMIT", "CLAMP"):
            self._emit("reintegrated", t=t)
            self._passivated = False

        if outcome == "SAFE_STATE" and fault == "escalation_failure":
            self._emit("escalation_failed", t=t)
        elif outcome == "SAFE_STATE":
            if not self._passivated:
                self._emit("safe_state_entered", t=t)
        else:
            event = OCCURRENCE_VERDICT_EVENTS.get(outcome)
            if event is not None:
                self._emit(event, t=t)

        if fault is not None and fault in PASSIVATING_FAULTS:
            self._passivated = True

    def closest_approaches(self) -> None:
        """One `closest_approach` per entity observed, in first-seen order."""
        for entity_id, (_, distance, t) in self._closest.items():
            self._emit("closest_approach", t=t, entity_id=entity_id, value=distance)


_RECORD_ID_FIELDS: dict[type, str] = {
    Declaration: "declaration_id",
    Verdict: "verdict_id",
    Acknowledgment: "ack_id",
}


def _record_id(record: object) -> str:
    field = _RECORD_ID_FIELDS.get(type(record))
    if field is None:
        raise GraphBuildError(
            f"a {type(record).__name__} is not one of this artifact's record "
            f"kinds {[cls.__name__ for cls in _RECORD_ID_FIELDS]}, so there is "
            "no field naming it and nothing to write a chain link between."
        )
    return str(getattr(record, field))


def _check_link(record: object, previous: object | None) -> None:
    """Refuse a record that does not link to the one before it. No repair."""
    kind = type(record).__name__
    if previous is None:
        if record.prev_hash != GENESIS_HASH:
            raise GraphBuildError(
                f"the first {kind} in the stream, {_record_id(record)!r}, links "
                f"to prev_hash={record.prev_hash!r} and not to the genesis hash. "
                "It claims a predecessor this artifact does not hold, so the "
                "chain stored here would begin mid-way with nothing saying so — "
                "and a verifier walking it would report an unbroken chain over "
                "records it never saw."
            )
        return
    expected = chain_hash(previous, previous.prev_hash)
    if record.prev_hash != expected:
        raise GraphBuildError(
            f"{kind} {_record_id(record)!r} carries prev_hash="
            f"{record.prev_hash!r}, but the chain hash of its predecessor "
            f"{_record_id(previous)!r} is {expected!r}. These two records are not "
            "consecutive links of one chain: either the stream was assembled out "
            "of order or from two runs, or a record between them is missing, or "
            "one of them has been altered since it was signed. A FOLLOWS edge "
            "written across that is an assertion nobody checked."
        )


def _attestation_envelope(
    conn,
    geometry: BaseGeometry,
    *,
    source: str,
    horizon: float | None,
) -> str:
    """The `Envelope` row for a region a record names. Returns its id."""
    digest = envelope_hash(geometry)
    envelope_id = "env_" + _digest(
        source, "" if horizon is None else f"{horizon:.9f}", digest
    )
    return store.insert_envelope(
        conn,
        envelope_id,
        envelope_hash=digest,
        area=quantize_area(geometry.area),
        geometry=geometry,
        config_id=None,
        horizon=horizon,
        source=source,
        outer_area=None,
        outer_radius=None,
        outer_geometry=None,
    )


def _write_attestation(
    conn, records: AttestationRecords, occurrences: _OccurrenceLog
) -> None:
    """The record tables, the regions they name, and the five edges."""
    previous_declaration: Declaration | None = None
    for declaration in records.declarations:
        _check_link(declaration, previous_declaration)
        store.insert_declaration(conn, declaration)
        envelope_id = _attestation_envelope(
            conn,
            declaration.envelope(),
            source=DECLARED_ENVELOPE_SOURCE,
            horizon=declaration.horizon,
        )
        store.open_edge(
            conn,
            "DECLARED",
            declaration.declaration_id,
            envelope_id,
            declaration.t_issued,
            t_end=declaration.t_issued + declaration.horizon,
        )
        if previous_declaration is not None:
            _open_follows(conn, declaration, previous_declaration, "Declaration")
        previous_declaration = declaration

    previous_record: Verdict | Acknowledgment | None = None
    for record in records.enforcement_chain:
        _check_link(record, previous_record)

        if isinstance(record, Verdict):
            store.insert_verdict(conn, record)

            if record.declaration_id is not None:
                store.open_edge(
                    conn,
                    "ADJUDICATED",
                    record.verdict_id,
                    record.declaration_id,
                    record.t,
                )

            clamped = record.envelope()
            if clamped is not None:
                store.open_edge(
                    conn,
                    "ENFORCED",
                    record.verdict_id,
                    _attestation_envelope(
                        conn,
                        clamped,
                        source=CLAMPED_ENVELOPE_SOURCE,
                        horizon=None,
                    ),
                    record.t,
                )
        else:
            store.insert_acknowledgment(conn, record)
            store.open_edge(
                conn,
                "ACKNOWLEDGED",
                record.ack_id,
                record.verdict_id,
                record.t,
            )

        if previous_record is not None:
            _open_follows(
                conn,
                record,
                previous_record,
                type(record).__name__,
                type(previous_record).__name__,
            )
        previous_record = record

        if isinstance(record, Verdict):
            occurrences.verdict_recorded(record)

    if records.epoch_heads:
        store.put_meta(conn, META_CHAIN_FORMAT, CHAIN_FORMAT_V2)
        store.put_meta(conn, META_EPOCH_RECORDS, str(records.epoch_records))
        for head in records.epoch_heads:
            store.insert_epoch_head(conn, head)
    else:
        store.put_meta(conn, META_CHAIN_FORMAT, CHAIN_FORMAT_V1)


def _open_follows(
    conn,
    record: object,
    previous: object,
    kind: str,
    previous_kind: str | None = None,
) -> None:
    """One chain link, from a record to the record it commits to."""
    a = _record_time(record)
    b = _record_time(previous)
    store.open_edge(
        conn,
        "FOLLOWS",
        _record_id(record),
        _record_id(previous),
        min(a, b),
        t_end=max(a, b),
        src_kind=kind,
        dst_kind=kind if previous_kind is None else previous_kind,
    )


def _record_time(record: object) -> float:
    return float(
        record.t_issued if isinstance(record, Declaration) else record.t
    )


def _frame_period(frames: Sequence[StateFrame], csv_path: object) -> float:
    """The stream's frame period, checked for uniformity. A refusal if it is not."""
    if len(frames) < 2:
        raise GraphBuildError(
            f"{csv_path}: {len(frames)} frame(s). A stream needs at least two "
            "for the frame period to exist, and without a frame period the "
            "artifact cannot state the resolution its interval endpoints are "
            "good to — which docs/lossiness.md requires it to record."
        )

    gaps = np.diff([float(f.t) for f in frames])
    period = float(gaps[0])
    if period <= 0.0:
        raise GraphBuildError(
            f"{csv_path}: the first two frames are {period}s apart. Time must "
            "advance; a stream that stands still or runs backwards has no "
            "interval structure to record."
        )
    worst = int(np.argmax(np.abs(gaps - period)))
    if abs(gaps[worst] - period) > TIME_TOL_S:
        raise GraphBuildError(
            f"{csv_path}: frame period is not uniform. Frames 0-1 are {period}s "
            f"apart but frames {worst}-{worst + 1} are {float(gaps[worst])}s "
            f"apart, a difference above TIME_TOL_S={TIME_TOL_S}. The artifact "
            "records one frame period and reports nothing finer than it; there "
            "is no single honest value to record here."
        )
    return period


def _entity_set(
    frames: Sequence[StateFrame], csv_path: object
) -> tuple[Obstacle, ...]:
    """The static obstacles, verified static across the whole stream."""
    first = frames[0].objects
    seen: set[str] = set()
    for obstacle in first:
        if obstacle.entity_id in seen:
            raise GraphBuildError(
                f"{csv_path}: duplicate entity_id {obstacle.entity_id!r} in frame "
                "0. Entity ids key every edge; two entities sharing one merge two "
                "histories into an answer about neither."
            )
        seen.add(obstacle.entity_id)
    if HUMAN_ENTITY_ID in seen:
        raise GraphBuildError(
            f"{csv_path}: an obstacle already uses the entity id "
            f"{HUMAN_ENTITY_ID!r}, which is the id the graph gives the human "
            "(reg.graph.HUMAN_ENTITY_ID). Their edges would merge."
        )

    for frame_id, frame in enumerate(frames[1:], start=1):
        if frame.objects != first:
            raise GraphBuildError(
                f"{csv_path}: the obstacle set changed at frame {frame_id} "
                f"(t={frame.t}). Obstacles are static by the stream's own schema "
                "and the graph stores their geometry once; a moving one would be "
                "recorded where it started and every separation measured against "
                "a place it is not."
            )
    return first


def _refuse_a_stream_whose_pose_recording_is_partial(
    frames: tuple[StateFrame, ...], csv_path: str | os.PathLike[str]
) -> bool:
    """All the frames state a base pose, or none do. Anything else is refused."""
    posed = [i for i, frame in enumerate(frames) if frame.base_pose is not None]
    if not posed:
        return False
    if len(posed) == len(frames):
        return True
    missing = next(i for i in range(len(frames)) if frames[i].base_pose is None)
    raise GraphBuildError(
        f"{csv_path}: {len(posed)} of {len(frames)} frame(s) state a base pose "
        f"(first at frame {posed[0]}, t={frames[posed[0]].t}) and the rest do "
        f"not (first at frame {missing}, t={frames[missing].t}). Where the base "
        "was is a whole-run fact in this schema: an artifact states "
        f"meta[{store.META_BASE_FRAME!r}] for a base that was bolted for the "
        "run, or a base_pose on every configuration for one that drove, and "
        "reg.store.insert_robot_config refuses a file that claims both. Building "
        "this would produce an artifact with neither, in which every unposed "
        "row's outer_radius is a radius about a centre nothing names. Refusing "
        "instead: a pose recording that stopped part way through is a "
        "could-not-evaluate about the frames it stopped on, not a run whose "
        "base went back to the origin."
    )


def _run_base_velocity_provenance(
    frames: tuple[StateFrame, ...], csv_path: str | os.PathLike[str]
) -> VelocitySource | None:
    """This run's base-velocity provenance, or a refusal if the run has two."""
    stated = [frame.base_vel.source for frame in frames if frame.base_vel is not None]
    if not stated:
        return None
    distinct = {source for source in stated}
    if len(distinct) > 1 or len(stated) != len(frames):
        counts = ", ".join(
            f"{source.value}={sum(1 for s in stated if s is source)}"
            for source in sorted(distinct, key=lambda s: s.value)
        )
        silent = len(frames) - len(stated)
        raise GraphBuildError(
            f"{csv_path}: this run's {len(frames)} frame(s) do not agree on where "
            f"the base velocity came from ({counts}"
            + (f", and {silent} frame(s) record none" if silent else "")
            + "). Since issue #252 the HAS_ENVELOPE tag is the weakest of the "
            "envelope's inputs and the base velocity's provenance is one of "
            "them, so this is a whole-run fact in the same way meta[base_frame] "
            "is: an envelope does not become certifiable halfway through a run. "
            "Building it would have to pick one answer for edges computed under "
            "two, and reading the run as its stronger half is the mislabelling "
            "the tag exists to prevent. A stream that swapped one provenance for "
            "another is two runs and is refused as one."
        )
    return stated[0]


def _refuse_a_posed_envelope_row_with_no_geometry(
    conn, csv_path: str | os.PathLike[str]
) -> None:
    """`GEOMETRY_RETENTION`'s posed clause, checked against the file it describes."""
    offending = conn.execute(
        """
        SELECT n.node_id AS envelope_id,
               c.node_id AS config_id,
               rc.base_pose AS base_pose
        FROM envelope e
        JOIN node n ON n.node_key = e.envelope_key
        JOIN robot_config rc ON rc.config_key = e.config_key
        JOIN node c ON c.node_key = rc.config_key
        WHERE e.geometry_wkb IS NULL AND rc.base_pose IS NOT NULL
        ORDER BY e.envelope_key
        """
    ).fetchall()
    if not offending:
        return
    first = offending[0]
    raise GraphBuildError(
        f"{csv_path}: {len(offending)} envelope row(s) state a base pose and "
        f"carry no geometry (first: envelope {str(first['envelope_id'])!r} over "
        f"config {str(first['config_id'])!r}, "
        f"base_pose={str(first['base_pose'])!r}). A NULL geometry_wkb is a "
        "promise that the polygon can be recomputed from the configuration and "
        "the envelope parameters in meta, and every one of those terms is "
        "body-frame: for a configuration that states a pose the recomputation "
        "would return the region a robot at the origin could reach, so "
        "reg.graph.envelope_at refuses it and the region is recoverable from "
        f"nothing. meta[{META_GEOMETRY_RETENTION!r}] states the rule this "
        "would break; the artifact is not written."
    )


def build(
    csv_path: str | os.PathLike[str],
    out_path: str | os.PathLike[str],
    limits: Limits,
    *,
    identity: RunIdentity,
    disclosures: Disclosures,
    human_radius: float,
    horizon: float = ENVELOPE_HORIZON,
    n_samples: int = ENVELOPE_N_SAMPLES,
    seed: int = ENVELOPE_SEED,
    substep_dt: float = SUBSTEP_DT,
    occurrence_resolution_s: float = OCCURRENCE_TIME_RESOLUTION_S,
    records: AttestationRecords | None = None,
    commitment: Callable[[ChainHeads], Commitment] | None = None,
    tsa_client: TsaClient | None = None,
    tsa_name: str | None = None,
    rekor_client: RekorClient | None = None,
    rekor_name: str | None = None,
) -> BuildResult:
    """Turn a raw CSV stream into a SQLite evidence graph. Overwrites `out_path`."""
    if records is not None and not isinstance(records, AttestationRecords):
        raise GraphBuildError(
            f"records must be an AttestationRecords or None, got "
            f"{type(records).__name__}. `None` means this build was given no "
            "record stream; a run that produced none is AttestationRecords((), "
            "()), and the artifact says which of the two it holds."
        )
    if not isinstance(identity, RunIdentity):
        raise GraphBuildError(
            f"identity must be a RunIdentity, got {type(identity).__name__}. "
            "The run's declared start, unit and operator have no defaults: an "
            "artifact that cannot say which robot it describes, or when, cannot "
            "be handed to anyone, and neither fact is recoverable from the file "
            "afterwards."
        )
    if not isinstance(disclosures, Disclosures):
        raise GraphBuildError(
            f"disclosures must be a Disclosures, got {type(disclosures).__name__}. "
            "The Art. 26(7) worker notice, the DPIA reference and whether "
            "`operator_id` is a pseudonym have no defaults: docs/limitations.md "
            "§8 names those obligations, and an artifact that is silent about "
            "them reads the same as one built where none of them was done. Each "
            "can say so explicitly — 'not-given', 'none', and either kind of "
            "identifier are answers."
        )
    if commitment is not None and records is None:
        raise GraphBuildError(
            "a commitment supplier was given and no record stream was. There is "
            "no chain in this build to commit to, and committing to two genesis "
            "hashes would produce a signature that verifies and says nothing."
        )
    if commitment is not None and not callable(commitment):
        raise GraphBuildError(
            f"commitment must be callable with the chain heads, got "
            f"{type(commitment).__name__}. The interface is "
            "`(ChainHeads) -> Commitment` — see reg.commit.WitnessCommitter, "
            "and the RFC 3161 and transparency-log adapters that interface "
            "exists to make cheap."
        )
    if commitment is not None and (tsa_client is not None or rekor_client is not None):
        raise GraphBuildError(
            "commitment was given with tsa_client or rekor_client. "
            "meta[commitment] names the schemes that ran, and the witness is "
            "a different kind of claim from the anchor adapters — pass the "
            "witness committer *or* the anchor clients, not both."
        )
    if tsa_client is not None and records is None:
        raise GraphBuildError(
            "a TSA client was given and no record stream was. There is no "
            "chain in this build to anchor, and anchoring two genesis hashes "
            "would produce tokens that verify and say nothing."
        )
    if tsa_client is not None and not isinstance(tsa_client, TsaClient):
        raise GraphBuildError(
            f"tsa_client must be a reg.anchor_tsa.TsaClient, got "
            f"{type(tsa_client).__name__}."
        )
    if tsa_name is not None and tsa_client is None:
        raise GraphBuildError(
            "tsa_name was given and no TSA client was. A name with nothing "
            "behind it commits nothing anybody can check."
        )
    if tsa_client is not None and (
        not isinstance(tsa_name, str) or not tsa_name.strip()
    ):
        raise GraphBuildError(
            f"a TSA-anchored build needs tsa_name, got {tsa_name!r}. The "
            "whole content of the scheme is *which third party* witnessed "
            "the heads."
        )
    if rekor_client is not None and records is None:
        raise GraphBuildError(
            "a Rekor client was given and no record stream was. There is no "
            "chain in this build to anchor, and anchoring two genesis hashes "
            "would produce proofs that verify and say nothing."
        )
    if rekor_client is not None and not isinstance(rekor_client, RekorClient):
        raise GraphBuildError(
            f"rekor_client must be a reg.anchor_rekor.RekorClient, got "
            f"{type(rekor_client).__name__}."
        )
    if rekor_name is not None and rekor_client is None:
        raise GraphBuildError(
            "rekor_name was given and no Rekor client was. A name with "
            "nothing behind it commits nothing anybody can check."
        )
    if rekor_client is not None and (
        not isinstance(rekor_name, str) or not rekor_name.strip()
    ):
        raise GraphBuildError(
            f"a Rekor-anchored build needs rekor_name, got {rekor_name!r}. "
            "The whole content of the scheme is *which transparency log* "
            "the heads were published to."
        )
    frames = tuple(read_frames(csv_path))
    drives = _refuse_a_stream_whose_pose_recording_is_partial(frames, csv_path)
    base_vel_source = _run_base_velocity_provenance(frames, csv_path)
    period = _frame_period(frames, csv_path)
    instants = addressable_instants([f.t for f in frames])
    obstacles = _entity_set(frames, csv_path)

    human_radius = float(human_radius)
    if not np.isfinite(human_radius) or human_radius <= 0.0:
        raise GraphBuildError(
            f"human_radius={human_radius!r}. A human of zero or negative extent "
            "can never contact anything, so every contact question in the "
            "artifact would answer 'no' for a reason nobody wrote down."
        )

    stamp = recorder_version(
        horizon=horizon, n_samples=n_samples, seed=seed, substep_dt=substep_dt
    )

    conn = store.create(out_path, record_tables=records is not None)
    try:
        _write_provenance(
            conn,
            csv_path=csv_path,
            frames=frames,
            period=period,
            instants=instants,
            limits=limits,
            identity=identity,
            disclosures=disclosures,
            human_radius=human_radius,
            horizon=horizon,
            n_samples=n_samples,
            seed=seed,
            substep_dt=substep_dt,
            occurrence_resolution_s=occurrence_resolution_s,
            stamp=stamp,
            records=records,
            drives=drives,
        )

        static_geoms: dict[str, BaseGeometry] = {}
        for obstacle in obstacles:
            geometry = simplify_geometry(
                Point(obstacle.cx, obstacle.cy).buffer(obstacle.radius)
            )
            store.insert_entity(
                conn, obstacle.entity_id, obstacle.kind, geometry=geometry
            )
            static_geoms[obstacle.entity_id] = geometry
        store.insert_entity(conn, HUMAN_ENTITY_ID, HUMAN_KIND, geometry=None)

        envelope_edge_layer = envelope_layer(limits, base_vel_source, posed=drives)
        envelope_edge_basis = envelope_layer_basis(limits, base_vel_source)

        active: dict[tuple[str, str], _Active] = {}
        has_envelope: _Active | None = None
        previous: _FrameNodes | None = None
        last_frame_id = len(frames) - 1

        occurrences = _OccurrenceLog(
            conn,
            resolution=occurrence_resolution_s,
            stamp=stamp,
            identity=identity,
        )
        occurrences.run_began(quantize_time(frames[0].t))

        def envelope_timeline(nodes: _FrameNodes) -> None:
            """One frame's entry in the envelope's own timeline. Layer A."""
            nonlocal has_envelope
            if has_envelope is not None and has_envelope.compare == nodes.digest:
                store.extend_edge(conn, has_envelope.edge_id, nodes.t)
                return
            has_envelope = None
            if not nodes.retained:
                return
            edge_id = store.open_edge(
                conn,
                "HAS_ENVELOPE",
                nodes.config(),
                nodes.envelope_node(),
                nodes.t,
                layer=envelope_edge_layer,
                basis=envelope_edge_basis,
            )
            has_envelope = _Active(edge_id, nodes.digest, "HAS_ENVELOPE")

        for frame_id, frame in enumerate(frames):
            t = quantize_time(frame.t)
            nodes, observations = _observe(
                conn,
                frame=frame,
                t=t,
                limits=limits,
                human_radius=human_radius,
                static_geoms=static_geoms,
                horizon=horizon,
                n_samples=n_samples,
                seed=seed,
                substep_dt=substep_dt,
            )

            if frame_id == 0 or frame_id == last_frame_id:
                nodes.keep_geometry()

            for key in [k for k in active if k not in observations]:
                cited = active[key].edge_type in GEOMETRY_EVIDENCE_EDGES
                if cited and previous is not None:
                    previous.keep_geometry()
                if previous is not None:  # pragma: no branch - see above
                    edge_type, entity_id = key
                    occurrences.relationship_ended(edge_type, entity_id, previous.t)
                del active[key]

            if previous is not None:
                envelope_timeline(previous)

            for key, observation in observations.items():
                if observation.edge_type == "SEPARATION":
                    occurrences.separation_observed(
                        key[1],
                        bucket=int(observation.compare),  # type: ignore[arg-type]
                        distance=float(observation.min_distance),  # type: ignore[arg-type]
                        t=t,
                    )

                current = active.get(key)
                if current is not None and current.compare == observation.compare:
                    store.extend_edge(conn, current.edge_id, t)
                    continue
                cited = observation.edge_type in GEOMETRY_EVIDENCE_EDGES
                if current is None and cited:
                    nodes.keep_geometry()
                if current is None:
                    occurrences.relationship_began(
                        observation.edge_type, key[1], t
                    )
                edge_id = store.open_edge(
                    conn,
                    observation.edge_type,
                    observation.src(),
                    observation.dst(),
                    t,
                    overlap_area=observation.overlap_area,
                    min_distance=observation.min_distance,
                )
                active[key] = _Active(
                    edge_id, observation.compare, observation.edge_type
                )

            previous = nodes

        if previous is not None:  # pragma: no branch - >= 2 frames, checked above
            envelope_timeline(previous)

        if records is not None:
            _write_attestation(conn, records, occurrences)

        occurrences.closest_approaches()
        occurrences.run_ended(quantize_time(frames[-1].t))

        _refuse_a_posed_envelope_row_with_no_geometry(conn, csv_path)

        suppliers: list[Callable[[ChainHeads], Commitment]] = []
        if commitment is not None:
            suppliers.append(commitment)
        if tsa_client is not None:
            assert isinstance(tsa_name, str) and tsa_name.strip()
            suppliers.append(Rfc3161Committer(tsa_client, conn, tsa_name=tsa_name))
        if rekor_client is not None:
            assert isinstance(rekor_name, str) and rekor_name.strip()
            suppliers.append(
                RekorV2Committer(rekor_client, conn, rekor_name=rekor_name)
            )
        _write_commitment(conn, suppliers)

        conn.commit()
        result = _summarize(
            conn, Path(out_path), len(frames), instants=instants
        )
    except BaseException:
        conn.close()
        Path(out_path).unlink(missing_ok=True)
        raise
    finally:
        conn.close()
    return result


def _observe(
    conn,
    *,
    frame: StateFrame,
    t: float,
    limits: Limits,
    human_radius: float,
    static_geoms: dict[str, BaseGeometry],
    horizon: float,
    n_samples: int,
    seed: int,
    substep_dt: float,
) -> tuple[_FrameNodes, dict[tuple[str, str], _Observation]]:
    """Every entity relationship at one frame, quantized, in a fixed order."""
    proprio = frame.proprio()

    base = _frame_base(frame, f"the frame at t={frame.t}")

    envelope = _place(
        simplify_geometry(
            compute_envelope(
                proprio,
                limits,
                horizon=horizon,
                n_samples=n_samples,
                seed=seed,
                substep_dt=substep_dt,
            )
        ),
        base,
    )
    digest = envelope_hash(envelope)

    outer = outer_envelope(proprio, limits, horizon, ORIGIN_FRAME, substep_dt)

    body = _place(unary_union(link_polygons(proprio, limits, ORIGIN_FRAME)), base)

    nodes = _FrameNodes(
        conn,
        t=t,
        envelope=envelope,
        envelope_digest=digest,
        horizon=horizon,
        outer=_place(outer, base),
        outer_area=quantize_area(outer.area),
        outer_radius=quantize_distance(outer_radius(outer, ORIGIN_FRAME)),
        q_text=_joint_text(frame.q),
        qd_text=_joint_text(frame.qd),
        base_pose=frame.base_pose,
    )

    observations: dict[tuple[str, str], _Observation] = {}

    geometries: list[tuple[str, BaseGeometry]] = [
        (entity_id, static_geoms[entity_id]) for entity_id in static_geoms
    ]
    geometries.append(
        (
            HUMAN_ENTITY_ID,
            simplify_geometry(
                Point(float(frame.human_pos[0]), float(frame.human_pos[1])).buffer(
                    human_radius
                )
            ),
        )
    )

    for entity_id, geometry in geometries:
        overlap = envelope.intersection(geometry)
        if not overlap.is_empty and overlap.area > 0.0:
            area = quantize_area(overlap.area)
            observations[("INTERSECTS", entity_id)] = _Observation(
                edge_type="INTERSECTS",
                src=nodes.envelope_node,
                dst=_already(entity_id),
                compare=area,
                overlap_area=area,
            )

        distance = float(body.distance(geometry))
        observations[("SEPARATION", entity_id)] = _Observation(
            edge_type="SEPARATION",
            src=nodes.config,
            dst=_already(entity_id),
            compare=distance_bucket(distance),
            min_distance=quantize_distance(distance),
        )

        if body.intersects(geometry):
            observations[("CONTACT", entity_id)] = _Observation(
                edge_type="CONTACT",
                src=nodes.config,
                dst=_already(entity_id),
                compare=True,
            )

    return nodes, observations


def _write_provenance(
    conn,
    *,
    csv_path: object,
    frames: Sequence[StateFrame],
    period: float,
    instants: int,
    limits: Limits,
    identity: RunIdentity,
    disclosures: Disclosures,
    human_radius: float,
    horizon: float,
    n_samples: int,
    seed: int,
    substep_dt: float,
    occurrence_resolution_s: float,
    stamp: str,
    records: AttestationRecords | None,
    drives: bool,
) -> None:
    """Everything needed to say what produced this artifact, and nothing else."""
    store.put_meta(conn, "reg_version", __version__)

    for key, value in store.build_environment().items():
        store.put_meta(conn, key, value)

    store.put_meta(conn, META_RUN_START, identity.run_start_text)
    store.put_meta(conn, META_UNIT_ID, identity.unit_id)
    store.put_meta(conn, META_OPERATOR_ID, identity.operator_id)

    store.put_meta(conn, META_WORKER_NOTICE, disclosures.worker_notice.text)
    store.put_meta(conn, META_DPIA_REFERENCE, disclosures.dpia_reference)
    store.put_meta(conn, META_OPERATOR_ID_KIND, disclosures.operator_id_kind.value)

    store.put_meta(conn, "frame_count", str(len(frames)))
    store.put_meta(conn, store.META_FRAME_PERIOD, _float_text(period))
    store.put_meta(conn, "t_first", _float_text(quantize_time(frames[0].t)))
    store.put_meta(conn, "t_last", _float_text(quantize_time(frames[-1].t)))

    store.put_meta(conn, META_TIME_BASE_DOMAIN, TIME_BASE_DOMAIN)
    store.put_meta(conn, META_TIME_BASE_INSTANTS, str(instants))
    store.put_meta(
        conn,
        META_TIME_BASE_RESOLVES,
        TIME_BASE_RESOLVED if instants == len(frames) else TIME_BASE_COLLAPSED,
    )

    store.put_meta(conn, "envelope_source", ENVELOPE_SOURCE)
    store.put_meta(conn, "envelope_horizon_s", _float_text(horizon))
    store.put_meta(conn, META_N_SAMPLES, str(int(n_samples)))
    store.put_meta(conn, META_ENVELOPE_SEED, str(int(seed)))
    store.put_meta(conn, META_SUBSTEP_DT, _float_text(substep_dt))

    store.put_meta(conn, META_ENVELOPE_RETENTION, ENVELOPE_RETENTION)
    store.put_meta(conn, META_GEOMETRY_RETENTION, GEOMETRY_RETENTION)

    store.put_meta(conn, META_OCCURRENCE_RETENTION, OCCURRENCE_RETENTION)
    store.put_meta(
        conn, META_OCCURRENCE_RESOLUTION, _float_text(occurrence_resolution_s)
    )
    store.put_meta(conn, META_OCCURRENCE_RECORDER_VERSION, stamp)

    store.put_meta(conn, META_ATTESTATION_RETENTION, ATTESTATION_RETENTION)
    store.put_meta(
        conn, META_ATTESTATION_RECORDS, "absent" if records is None else "present"
    )
    if records is not None:
        store.put_meta(conn, META_DECLARATION_COUNT, str(len(records.declarations)))
        store.put_meta(conn, META_VERDICT_COUNT, str(len(records.verdicts)))
        store.put_meta(
            conn, META_ACKNOWLEDGMENT_COUNT, str(len(records.acknowledgments))
        )

    store.put_meta(conn, "tolerance_distance_tol_m", _float_text(DISTANCE_TOL_M))
    store.put_meta(conn, "tolerance_area_quant_sigfigs", str(AREA_QUANT_SIGFIGS))
    store.put_meta(conn, "tolerance_time_tol_s", _float_text(TIME_TOL_S))
    store.put_meta(
        conn, "tolerance_geom_simplify_tol_m", _float_text(GEOM_SIMPLIFY_TOL_M)
    )

    store.put_meta(conn, META_LIMITS_LINK_LENGTHS, _array_text(limits.link_lengths))
    store.put_meta(conn, META_LIMITS_LINK_RADIUS, _float_text(limits.link_radius))
    store.put_meta(conn, META_LIMITS_Q_MIN, _array_text(limits.q_min))
    store.put_meta(conn, META_LIMITS_Q_MAX, _array_text(limits.q_max))
    store.put_meta(conn, META_LIMITS_QD_MAX, _array_text(limits.qd_max))
    store.put_meta(conn, META_LIMITS_QDD_MAX, _array_text(limits.qdd_max))
    store.put_meta(
        conn,
        META_LIMITS_BASE_BOUNDS,
        ",".join(
            _float_text(getattr(limits, name)) for name in Limits.BASE_BOUND_FIELDS
        ),
    )
    store.put_meta(conn, META_LIMITS_SOURCE, limits.source.value)

    if not drives:
        store.put_meta(conn, store.META_BASE_FRAME, _frame_text(ORIGIN_FRAME))

    store.put_meta(conn, "human_entity_id", HUMAN_ENTITY_ID)
    store.put_meta(conn, "human_radius_m", _float_text(human_radius))

    comments = read_comments(csv_path)
    if comments:
        store.put_meta(conn, "source_provenance", "\n".join(comments))

def _write_commitment(
    conn: sqlite3.Connection,
    suppliers: list[Callable[[ChainHeads], Commitment]],
) -> None:
    """Commit the two chain heads at artifact close, or record that nobody did."""
    if not suppliers:
        store.put_meta(conn, META_COMMITMENT, COMMITMENT_NONE)
        return

    try:
        heads = chain_heads(conn)
    except CommitmentError as exc:
        raise GraphBuildError(
            f"the chain heads could not be computed, so this build has nothing "
            f"to commit to: {exc}"
        ) from None

    made: list[Commitment] = []
    for supplier in suppliers:
        commitment = supplier(heads)
        if not isinstance(commitment, Commitment):
            raise GraphBuildError(
                f"the commitment supplier returned a {type(commitment).__name__}, "
                "not a Commitment. The interface is `(ChainHeads) -> Commitment`."
            )
        if commitment.heads != heads:
            raise GraphBuildError(
                "the commitment supplier returned a commitment over different heads "
                "than it was given. Refusing to record it: a commitment to heads "
                "that are not this artifact's would verify against itself and fail "
                "against the file it is in."
            )
        made.append(commitment)
    made.sort(key=lambda c: SCHEMES.index(c.scheme))

    store.put_meta(conn, META_COMMITMENT, ",".join(c.scheme for c in made))
    store.put_meta(
        conn, META_COMMITMENT_DECLARATION_HEAD, heads.declaration_head
    )
    store.put_meta(conn, META_COMMITMENT_VERDICT_HEAD, heads.verdict_head)
    for commitment in made:
        store.put_meta(
            conn,
            f"{META_COMMITMENT_WITNESS}:{commitment.scheme}",
            commitment.witness_id,
        )
        store.put_meta(
            conn,
            f"{META_COMMITMENT_SIGNATURE}:{commitment.scheme}",
            commitment.token,
        )
        store.put_meta(
            conn,
            f"{META_COMMITMENT_STATEMENT}:{commitment.scheme}",
            commitment_statement(commitment.scheme, commitment.witness_id),
        )
    if len(made) == 1:
        only = made[0]
        store.put_meta(conn, META_COMMITMENT_WITNESS, only.witness_id)
        store.put_meta(conn, META_COMMITMENT_SIGNATURE, only.token)
        store.put_meta(
            conn,
            META_COMMITMENT_STATEMENT,
            commitment_statement(only.scheme, only.witness_id),
        )


def _summarize(conn, path: Path, frames: int, *, instants: int) -> BuildResult:
    edges = {
        edge_type: int(
            conn.execute(
                "SELECT count(*) AS n FROM edge WHERE type = ?", (edge_type,)
            ).fetchone()["n"]
        )
        for edge_type in store.EDGE_SPECS
    }
    nodes = store.node_counts(conn)
    return BuildResult(
        path=path,
        frames=frames,
        edges=edges,
        nodes=nodes,
        size_bytes=path.stat().st_size,
        addressable_instants=instants,
    )


def _meta_required(conn, key: str) -> str:
    """One `meta` value, or a refusal naming the key that is missing."""
    value = store.get_meta(conn, key)
    if value is None:
        raise GraphQueryError(
            f"the artifact has no meta[{key!r}], so it does not say what the "
            "envelope was computed with. The geometry of this frame was "
            "discarded as recomputable (docs/lossiness.md Discarded #9) and "
            "recomputing it needs that value; a plausible one invented here "
            "would return a region nobody can tell from the recorded one."
        )
    return value


def _meta_float(conn, key: str) -> float:
    raw = _meta_required(conn, key)
    try:
        return float(raw)
    except ValueError as exc:
        raise GraphQueryError(f"meta[{key!r}] is {raw!r}, not a number.") from exc


def _meta_int(conn, key: str) -> int:
    """A meta value that must be a whole number. `512.5` is refused, not floored."""
    raw = _meta_required(conn, key)
    try:
        return int(raw)
    except ValueError as exc:
        raise GraphQueryError(f"meta[{key!r}] is {raw!r}, not an integer.") from exc


def _floats(text: str, what: str) -> np.ndarray:
    try:
        return np.array([float(part) for part in str(text).split(",")], dtype=float)
    except ValueError as exc:
        raise GraphQueryError(
            f"{what} is {text!r}, not a comma-separated list of numbers."
        ) from exc


def _meta_array(conn, key: str) -> np.ndarray:
    return _floats(_meta_required(conn, key), f"meta[{key!r}]")


def _meta_limit_source(conn) -> LimitSource:
    """Where this artifact's limits came from. A refusal if it does not say."""
    raw = store.get_meta(conn, META_LIMITS_SOURCE)
    if raw is None:
        raise GraphQueryError(
            f"the artifact has no meta[{META_LIMITS_SOURCE!r}], so it does not "
            "say where the limits its envelopes were computed from came from. "
            "That is a could-not-evaluate and it does not resolve to "
            f"{LimitSource.PROPRIOCEPTIVE.value!r}: bounds derived from a "
            "perceiver (an ISO/TS 15066 speed-and-separation cap on qd_max) "
            "make every envelope here Layer B, and an artifact whose provenance "
            "is unknown must not read as a clean Layer A one (issue #84). The "
            "layer column on the HAS_ENVELOPE edges records what this build "
            "decided; nothing recomputes it."
        )
    try:
        return LimitSource(raw)
    except ValueError as exc:
        raise GraphQueryError(
            f"meta[{META_LIMITS_SOURCE!r}] is {raw!r}, which is not a limit "
            f"source. Known: {[s.value for s in LimitSource]}."
        ) from exc


def _base_bounds_from_meta(conn) -> dict[str, float]:
    """The base's four actuation bounds, as keyword arguments for `Limits`."""
    names = Limits.BASE_BOUND_FIELDS
    values = _floats(
        _meta_required(conn, META_LIMITS_BASE_BOUNDS),
        f"meta[{META_LIMITS_BASE_BOUNDS!r}]",
    )
    if values.shape != (len(names),):
        raise GraphQueryError(
            f"meta[{META_LIMITS_BASE_BOUNDS!r}] holds {values.size} numbers and "
            f"the base states {len(names)}: {list(names)}, in that order. The "
            "value is positional and its entries are in three different units, "
            "so a short or long one is a could-not-evaluate — there is no "
            "prefix of it that can be trusted to mean what it is read as."
        )
    return dict(zip(names, (float(v) for v in values)))


def _limits_from_meta(conn) -> Limits:
    """The robot the artifact was built for, from its own provenance block."""
    try:
        return Limits(
            q_min=_meta_array(conn, META_LIMITS_Q_MIN),
            q_max=_meta_array(conn, META_LIMITS_Q_MAX),
            qd_max=_meta_array(conn, META_LIMITS_QD_MAX),
            qdd_max=_meta_array(conn, META_LIMITS_QDD_MAX),
            link_lengths=_meta_array(conn, META_LIMITS_LINK_LENGTHS),
            source=_meta_limit_source(conn),
            link_radius=_meta_float(conn, META_LIMITS_LINK_RADIUS),
            **_base_bounds_from_meta(conn),
        )
    except ValueError as exc:  # Limits itself refuses a per-joint mismatch
        raise GraphQueryError(
            f"the limits recorded in this artifact are not self-consistent: {exc}"
        ) from exc


def envelope_frame(conn, envelope_id: str) -> BaseFrame:
    """The frame this envelope's `outer_radius` is measured about (issue #166)."""
    try:
        return store.envelope_base_frame(conn, str(envelope_id))
    except store.StoreError as exc:
        raise GraphQueryError(str(exc)) from exc


def recorded_environment(conn) -> dict[str, str]:
    """The environment this artifact says its geometry was computed in (#200)."""
    stated = store.all_meta(conn)
    missing = [key for key in store.ENVIRONMENT_KEYS if key not in stated]
    if missing:
        present = [key for key in store.ENVIRONMENT_KEYS if key in stated]
        raise GraphQueryError(
            f"this artifact states no {missing} in its meta table, so it does "
            "not say what its geometry was computed with"
            + (f" (it states {present})" if present else "")
            + ". A discarded polygon is recomputable on an argument that holds "
            "within one architecture and was measured not to hold across them "
            "(issue #175), so an environment nobody recorded is a "
            "could-not-evaluate. Reading it as this reader's own environment "
            "would turn a recomputation somewhere else into one made here."
        )
    empty = [key for key in store.ENVIRONMENT_KEYS if not stated[key].strip()]
    if empty:
        raise GraphQueryError(
            f"this artifact states {empty} as empty text. An environment key "
            "that says nothing is not an environment: it compares unequal to "
            "every recomputing environment, so it would read as a machine "
            "mismatch — a finding about the artifact — when the fact is that "
            "the file never said. reg.store.build_environment refuses to write "
            "one, so this file was not written by it."
        )
    return {key: stated[key] for key in store.ENVIRONMENT_KEYS}


def recompute_environment_differences(conn) -> tuple[tuple[str, str, str], ...]:
    """Where this interpreter disagrees with the artifact about the environment."""
    recorded = recorded_environment(conn)
    try:
        running = store.build_environment()
    except store.StoreError as exc:
        raise GraphQueryError(
            "this interpreter cannot say what environment it would recompute "
            "in, so it cannot be compared with the one the artifact states: "
            f"{exc} That is a could-not-evaluate about the reader and not a "
            "finding about the file."
        ) from exc
    return tuple(
        (key, recorded[key], running[key])
        for key in RECOMPUTE_ENVIRONMENT_KEYS
        if recorded[key] != running[key]
    )


def _refuse_a_recomputation_off_the_recording_environment(
    conn, envelope_id: str
) -> None:
    """Refuse to recompute `envelope_id` unless this is the recording machine."""
    try:
        differences = recompute_environment_differences(conn)
    except GraphQueryError as exc:
        raise GraphQueryError(
            f"envelope {envelope_id!r} was discarded as recomputable, and the "
            "environment that would have to be matched to recompute it cannot "
            f"be compared: {exc} This is the third state and it is neither of "
            "the other two: nothing was compared, so it is not a mismatch, and "
            "an environment nobody stated is not evidence that this is the "
            "machine that computed the polygon. Every artifact written before "
            "reg recorded an environment (issue #200) reads this way, and it is "
            "a could-not-evaluate rather than a defect in the file. The "
            "retained polygons in it are evidence in their own right and are "
            "unaffected."
        ) from exc
    if not differences:
        return
    stated = "; ".join(
        f"the artifact says {key}={recorded!r} and this interpreter is "
        f"{running!r}"
        for key, recorded, running in differences
    )
    raise GraphQueryError(
        f"envelope {envelope_id!r} was discarded as recomputable, and this is "
        f"not the environment the artifact says computed it: {stated}. "
        "Recomputing here would return a polygon nobody could attribute: a "
        "disagreement with the geometry this run recorded would be *the "
        "geometry moved* and *this is a different machine* at the same time, "
        "and issue #175 measured that the second happens. So it is a "
        "could-not-evaluate, not a failure of the artifact and not a pass. "
        "**This names which key differs and not which difference would move "
        "the geometry** — a version list is not a differ (docs/prior-art.md "
        "§27), and nothing here has compared any geometry. Recompute on the "
        "environment the file names, or read the polygons it retained, which "
        "are returned whatever machine asks for them."
    )


def envelope_at(conn, t: float) -> BaseGeometry:
    """The envelope in force at `t`: read back, or recomputed. Same answer."""
    t = quantize_time(t)
    edges = store.read_edges(conn, edge_type="HAS_ENVELOPE")
    covering = [row for row in edges if row["t_start"] <= t <= row["t_end"]]
    if not covering:
        raise GraphQueryError(
            f"no envelope is recorded as being in force at t={t}. The artifact "
            f"holds {len(edges)} HAS_ENVELOPE interval(s)"
            + (
                f" spanning [{min(r['t_start'] for r in edges)}, "
                f"{max(r['t_end'] for r in edges)}]"
                if edges
                else ""
            )
            + ". Two kinds of instant fall outside them and neither is answered "
            "here: one between two frames, which belongs to neither, and one at "
            "a frame the artifact retains no node for. The second is the rule in "
            f"meta[{META_ENVELOPE_RETENTION!r}] — the envelope is a function of "
            "the configuration, the graph stores configurations only where they "
            "anchor something, and the envelope at a frame whose configuration "
            "is gone is not something this artifact holds. The neighbouring "
            "interval's polygon is a region the robot could reach at a different "
            "instant, which is not an answer to this question."
        )
    if len(covering) > 1:
        raise GraphQueryError(
            f"{len(covering)} envelopes are recorded as in force at t={t}. Two "
            "transitions inside one TIME_TOL_S quantum have no retained order "
            "(docs/lossiness.md Unanswerable #5), so there is no way to say "
            "which of them this instant belongs to."
        )

    envelope_id = str(covering[0]["dst_id"])
    row = store.envelope_row(conn, envelope_id)
    if row is None:  # pragma: no cover - open_edge refuses a dangling endpoint
        raise GraphQueryError(
            f"the HAS_ENVELOPE edge covering t={t} points at envelope "
            f"{envelope_id!r}, which is not in this artifact."
        )
    if row["geometry_wkb"] is not None:
        return store.from_wkb(row["geometry_wkb"])

    source = str(row["source"])
    if source != ENVELOPE_SOURCE:
        raise GraphQueryError(
            f"envelope {envelope_id!r} has source={source!r} and no stored "
            f"geometry. Only {ENVELOPE_SOURCE!r} envelopes are recomputable — a "
            "declared or clamped bound came from a policy, not from a "
            "configuration, and there is nothing in the file to derive it from."
        )
    config_id = row["config_id"]
    if config_id is None:  # pragma: no cover - the schema CHECK forbids it
        raise GraphQueryError(
            f"envelope {envelope_id!r} stores neither geometry nor the config it "
            "was computed from."
        )
    config = conn.execute(
        "SELECT q, qd, base_pose FROM robot_config WHERE config_key = ?",
        (row["config_key"],),
    ).fetchone()
    if config is None:
        raise GraphQueryError(
            f"envelope {envelope_id!r} names config {str(config_id)!r}, which is "
            "not in this artifact. The polygon was discarded as recomputable and "
            "the thing it was to be recomputed from is missing."
        )
    if config["base_pose"] is not None:
        raise GraphQueryError(
            f"envelope {envelope_id!r} was discarded as recomputable, but the "
            f"config {str(config_id)!r} it names states "
            f"base_pose={str(config['base_pose'])!r} — the base was not at the "
            "frame this recomputation would place it at. The envelope is a "
            "function of q, qd and the horizon *in the base's own frame*, so "
            "recomputing it here would return the region a robot at "
            f"meta[{store.META_BASE_FRAME!r}] could reach and report it as the "
            "region in force. A run whose base moved has to retain the polygon "
            "(GEOMETRY_RETENTION); this artifact did not, and there is nothing "
            "in the file to recover it from."
        )

    limits = _limits_from_meta(conn)
    n_samples = _meta_int(conn, META_N_SAMPLES)
    seed = _meta_int(conn, META_ENVELOPE_SEED)
    substep_dt = _meta_float(conn, META_SUBSTEP_DT)

    _refuse_a_recomputation_off_the_recording_environment(conn, envelope_id)

    state = ProprioState(
        t=t,
        q=_floats(config["q"], f"robot_config[{str(config_id)!r}].q"),
        qd=_floats(config["qd"], f"robot_config[{str(config_id)!r}].qd"),
        base_vel=None,
    )
    return simplify_geometry(
        compute_envelope(
            state,
            limits,
            horizon=float(row["horizon"]),
            n_samples=n_samples,
            seed=seed,
            substep_dt=substep_dt,
        )
    )


def _resolve_scenario(csv_path: str | os.PathLike[str]):
    """The scenario that produced a stream, from the stream's own provenance block."""
    from reg.scenarios import scenario
    from reg.sim import parse_provenance

    fields = parse_provenance(csv_path)
    name = fields.get("scenario")
    if name is None:
        raise GraphBuildError(
            f"{csv_path} has no 'scenario=' line in its provenance block, so it "
            "does not say what produced it. The robot's limits and the human's "
            "radius are not columns in the stream and cannot be recovered from "
            "it; there is nothing here to build a graph from without inventing "
            "both. Regenerate the stream with `python -m reg.sim`."
        )
    try:
        return scenario(name)
    except KeyError as exc:
        raise GraphBuildError(
            f"{csv_path} says scenario={name!r}, which this build does not "
            f"know: {exc.args[0]}"
        ) from None


def _resolve_world(csv_path: str | os.PathLike[str]):
    """The world that produced a stream. `_resolve_scenario`, narrowed."""
    return _resolve_scenario(csv_path).world


def attestation_from_stream(
    csv_path: str | os.PathLike[str],
    scenario,
    *,
    keyring_path: str | os.PathLike[str],
    replan_interval_s: float,
    declaration_horizon_s: float,
    watchdog_period_s: float,
    substep_dt: float,
) -> AttestationRecords:
    """Run the scripted policy and the enforcer over a stream, and return both."""
    from reg.chain import EpochSigner, load_keyring
    from reg.declare import emit_declarations
    from reg.enforce import Enforcer

    keyring = load_keyring(keyring_path)
    states = [frame.proprio() for frame in read_frames(csv_path)]

    policy_signer = EpochSigner(keyring.key("policy"))
    enforcement_signer = EpochSigner(keyring.key("enforcement"))

    speaking = [state for state in states if not scenario.silent_at(state.t)]
    if not speaking:
        declarations: tuple[Declaration, ...] = ()
    else:
        declarations = emit_declarations(
            speaking,
            scenario.world.limits,
            signer=policy_signer,
            replan_interval_s=replan_interval_s,
            horizon_s=declaration_horizon_s,
            declared_q_bounds=scenario.declared_q_bounds,
            declared_margin_m=scenario.declared_margin_m,
            id_prefix=scenario.name,
        )

    pending = {round(d.t_issued, 9): d for d in declarations}
    enforcer = Enforcer(
        scenario.world.limits,
        signer=enforcement_signer,
        policy_key=keyring.key("policy"),
        watchdog_period_s=watchdog_period_s,
        t_start=float(states[0].t),
        substep_dt=substep_dt,
        id_prefix=scenario.name,
    )

    acknowledging = {round(float(point.t), 9): point for point in scenario.acknowledged_at}
    verdicts: list[Verdict] = []
    acknowledgments: list[Acknowledgment] = []
    for state in states:
        due = pending.pop(round(state.t, 9), None)
        if due is not None:
            refusal = enforcer.offer(due, state)
            if refusal is not None:
                verdicts.append(refusal)
        verdicts.append(enforcer.adjudicate(state))
        point = acknowledging.pop(round(state.t, 9), None)
        if point is not None:
            acknowledgments.append(
                enforcer.acknowledge(t=float(state.t), reason=point.reason)
            )

    if acknowledging:
        raise GraphBuildError(
            f"{sorted(acknowledging)}: the scenario acknowledges a passivation "
            "at instant(s) no frame of the stream carries, so no enforcer state "
            "exists to acknowledge. Storing the acknowledgment would put a "
            "record in the artifact that no run ever made; dropping it would "
            "shorten the chain with nothing saying so."
        )

    if pending:
        raise GraphBuildError(
            f"{sorted(pending)}: the policy issued declaration(s) at instants no "
            "frame of the stream carries, so they could never be offered to "
            "enforcement. Storing them would put records in the artifact that "
            "nothing in the run ever adjudicated; dropping them would shorten "
            "the chain with nothing saying so."
        )
    policy_signer.close()
    enforcement_signer.close()
    return AttestationRecords(
        declarations=tuple(declarations),
        verdicts=tuple(verdicts),
        acknowledgments=tuple(acknowledgments),
        epoch_heads=tuple(policy_signer.epochs) + tuple(enforcement_signer.epochs),
    )


def _positive_float(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{raw!r} is not a number") from None
    if not np.isfinite(value) or value <= 0.0:
        raise argparse.ArgumentTypeError(f"{value}: must be finite and positive")
    return value


def _non_negative_int(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{raw!r} is not an integer") from None
    if value < 0:
        raise argparse.ArgumentTypeError(f"{value}: must be >= 0")
    return value


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m reg.graph",
        description=(
            "Build the evidence graph for a raw state stream. Same stream and "
            "same envelope parameters, same bytes."
        ),
    )
    subparsers = parser.add_subparsers(dest="command")
    build_parser = subparsers.add_parser(
        "build",
        help="build a SQLite evidence graph from a CSV stream",
        description=(
            "Reads the stream, computes one proprioception-only envelope per "
            "frame, and writes the relationships as intervals. The robot limits "
            "and the human radius are resolved from the scenario named in the "
            "stream's provenance block; a stream without one is refused rather "
            "than guessed at. Expect minutes on a full scenario: an envelope per "
            "frame is the cost, and this is offline batch work."
        ),
    )
    build_parser.add_argument("csv", metavar="CSV", help="the raw stream to read")
    build_parser.add_argument(
        "--out",
        metavar="PATH",
        help="SQLite artifact to write; replaced if it exists. No default.",
    )
    build_parser.add_argument(
        "--run-start",
        metavar="INSTANT",
        help=(
            "the UTC instant this run began, RFC 3339 — e.g. "
            "2026-08-21T09:00:00Z, or with an explicit offset. Required, no "
            "default: it is what places every occurrence on a wall clock, which "
            "is what DSSAD's ±1.0 s is an accuracy requirement about. Declared "
            "rather than read from a clock, so same seed and same declared "
            "start still gives the same bytes."
        ),
    )
    build_parser.add_argument(
        "--unit-id",
        metavar="ID",
        help=(
            "which robot this artifact describes. Required, no default: an "
            "artifact that cannot say which unit it is about cannot be handed "
            "to anyone, and nothing recovers it from the file later."
        ),
    )
    build_parser.add_argument(
        "--operator-id",
        metavar="ID",
        help=(
            "the operator responsible for the run. Required, no default — the "
            "other half of 'which robot, which shift'."
        ),
    )
    build_parser.add_argument(
        "--worker-notice",
        metavar="NOTICE",
        help=(
            "whether the EU AI Act Art. 26(7) notice to workers' "
            "representatives and affected workers was given before the system "
            f"entered service: '{WorkerNoticeStatus.GIVEN.value} <yyyy/mm/dd>', "
            f"'{WorkerNoticeStatus.NOT_GIVEN.value}', or "
            f"'{WorkerNoticeStatus.NOT_APPLICABLE.value} <reason>'. Required, "
            "no default. The artifact records what is stated and adjudicates "
            "nothing; the negative is an answer and silence is not."
        ),
    )
    build_parser.add_argument(
        "--dpia-reference",
        metavar="REFERENCE",
        help=(
            "where the data-protection impact assessment for this deployment "
            f"lives — any text that locates it — or '{DPIA_NONE}' if there is "
            "none. Required, no default: docs/limitations.md §8 states that "
            "there is no DPIA here, and the artifact outlives this repository, "
            "so it has to state it too."
        ),
    )
    build_parser.add_argument(
        "--operator-id-kind",
        metavar="KIND",
        help=(
            "what kind of identifier --operator-id is: "
            f"'{OperatorIdKind.PSEUDONYM.value}', with the roster held outside "
            f"the artifact, or '{OperatorIdKind.DIRECT_IDENTIFIER.value}', a "
            "payroll or badge number. Required, no default, and never inferred "
            "— both are opaque strings and an assessor cannot tell them apart."
        ),
    )
    build_parser.add_argument(
        "--horizon",
        type=_positive_float,
        default=ENVELOPE_HORIZON,
        metavar="SECONDS",
        help=(
            f"envelope horizon (default: {ENVELOPE_HORIZON}, docs/plan.md Phase "
            "2). Recorded in the artifact either way."
        ),
    )
    build_parser.add_argument(
        "--n-samples",
        type=_non_negative_int,
        default=ENVELOPE_N_SAMPLES,
        metavar="N",
        help=(
            f"control sequences per envelope (default: {ENVELOPE_N_SAMPLES}). "
            "Cost is linear in this; the envelope is an under-approximation and "
            "grows monotonically with it."
        ),
    )
    build_parser.add_argument(
        "--envelope-seed",
        type=_non_negative_int,
        default=ENVELOPE_SEED,
        metavar="N",
        help=(
            f"seed for the interior control samples (default: {ENVELOPE_SEED}). "
            "Not the scenario seed — that one is in the stream's provenance."
        ),
    )
    build_parser.add_argument(
        "--substep-dt",
        type=_positive_float,
        default=SUBSTEP_DT,
        metavar="SECONDS",
        help=f"envelope integration resolution (default: {SUBSTEP_DT}).",
    )
    build_parser.add_argument(
        "--occurrence-resolution",
        type=_positive_float,
        default=OCCURRENCE_TIME_RESOLUTION_S,
        metavar="SECONDS",
        help=(
            "the resolution every occurrence timestamp is rounded to (default: "
            f"{OCCURRENCE_TIME_RESOLUTION_S}, UN R157 DSSAD's stated accuracy). "
            "Recorded in the artifact either way. It does not touch the edge "
            "layer, whose interval endpoints are at TIME_TOL_S."
        ),
    )
    build_parser.add_argument(
        "--keyring",
        metavar="PATH",
        help=(
            "a keyring file (reg.chain.write_keyring). Supplying one runs the "
            "scripted policy and the enforcer over the stream and stores the "
            "declarations, the verdicts and the chain. Without it the artifact "
            "holds no attestation layer and says so in its meta table. Key "
            "material is never generated here — a keyring made up per build "
            "would give one run a different set of MACs every time."
        ),
    )
    build_parser.add_argument(
        "--replan-interval",
        type=_positive_float,
        metavar="SECONDS",
        help=(
            "seconds between declarations. Required with --keyring and has no "
            "default: it sets how coarse the entire declaration stream is."
        ),
    )
    build_parser.add_argument(
        "--declaration-horizon",
        type=_positive_float,
        metavar="SECONDS",
        help=(
            "the validity window each declaration claims, at least "
            "--replan-interval. Required with --keyring and has no default: it "
            "is what makes a declaration stale."
        ),
    )
    build_parser.add_argument(
        "--watchdog-period",
        type=_positive_float,
        metavar="SECONDS",
        help=(
            "seconds of silence from the declaration channel before enforcement "
            "drives to a safe state. Required with --keyring and has no default: "
            "it decides whether that check ever fires."
        ),
    )
    build_parser.add_argument(
        "--witness",
        metavar="PATH",
        help=(
            "a witness file (reg.commit.write_witness): a second on-site "
            "keyholder who signs both chain heads when the artifact is closed. "
            "Only meaningful with --keyring — without a record stream there is "
            "no chain to commit to. Without it the artifact records "
            f"'{META_COMMITMENT}: {COMMITMENT_NONE}' explicitly, because an "
            "uncommitted chain must announce itself rather than be inferred "
            "from a missing key. This is NOT a timestamp: it proves a second "
            "party at the same site saw these heads, not that they existed by "
            "any instant to anyone outside the operator."
        ),
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)

    if args.command != "build":
        parser.error("a subcommand is required. The only one is `build`.")
    if args.out is None:
        parser.error(
            "--out is required and has no default: writing an audit artifact to "
            "a path nobody named is how runs get lost."
        )

    identity_args = {
        "--run-start": args.run_start,
        "--unit-id": args.unit_id,
        "--operator-id": args.operator_id,
    }
    absent = [name for name, value in identity_args.items() if value is None]
    if absent:
        parser.error(
            f"{', '.join(absent)} {'is' if len(absent) == 1 else 'are'} required, "
            "with no default. An artifact with no absolute time and nothing "
            "naming the unit cannot be placed against any other log in "
            "the cell, and an EU AI Act Art. 73 clock cannot be started from it. "
            "The start is declared, not read from this host's clock, so passing "
            "the same one twice still gives byte-identical output."
        )

    disclosure_args = {
        "--worker-notice": args.worker_notice,
        "--dpia-reference": args.dpia_reference,
        "--operator-id-kind": args.operator_id_kind,
    }
    absent = [name for name, value in disclosure_args.items() if value is None]
    if absent:
        parser.error(
            f"{', '.join(absent)} {'is' if len(absent) == 1 else 'are'} required, "
            "with no default. docs/limitations.md section 8 names the "
            "obligations an artifact carrying `operator_id` and `run_start_utc` "
            "creates, and an artifact silent about them cannot be told from one "
            "built where none of them was done. Each flag takes an explicit "
            "negative — a notice that was not given, and no DPIA, are answers a "
            "file can carry. Recording them discharges nothing."
        )

    attestation_args = {
        "--replan-interval": args.replan_interval,
        "--declaration-horizon": args.declaration_horizon,
        "--watchdog-period": args.watchdog_period,
    }
    supplied = [name for name, value in attestation_args.items() if value is not None]
    if args.keyring is None and supplied:
        parser.error(
            f"{', '.join(supplied)} only mean something with --keyring, which "
            "was not given. Without a keyring nothing signs a declaration, so "
            "there is no record stream for these to parameterise."
        )
    if args.keyring is not None:
        missing = [name for name, value in attestation_args.items() if value is None]
        if missing:
            parser.error(
                f"--keyring was given, so {', '.join(missing)} "
                f"{'is' if len(missing) == 1 else 'are'} required. None of the "
                "three has a default: docs/plan.md fixes no replan rate, no "
                "declaration horizon and no watchdog period, and each decides "
                "which of the nine faults can fire at all. A plausible number "
                "invented here would be indistinguishable downstream from one "
                "somebody stated."
            )
    if args.keyring is None and args.witness is not None:
        parser.error(
            "--witness only means something with --keyring, which was not given. "
            "A commitment is over the two chain heads, and a build with no "
            "record stream has no chain — committing to two genesis hashes "
            "would produce a signature that verifies and says nothing."
        )

    try:
        identity = RunIdentity.declare(
            run_start=args.run_start,
            unit_id=args.unit_id,
            operator_id=args.operator_id,
        )
        disclosures = Disclosures.declare(
            worker_notice=args.worker_notice,
            dpia_reference=args.dpia_reference,
            operator_id_kind=args.operator_id_kind,
        )
    except IdentityError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE

    try:
        scenario = _resolve_scenario(args.csv)
        world = scenario.world
        records = None
        committer = None
        if args.keyring is not None:
            records = attestation_from_stream(
                args.csv,
                scenario,
                keyring_path=args.keyring,
                replan_interval_s=args.replan_interval,
                declaration_horizon_s=args.declaration_horizon,
                watchdog_period_s=args.watchdog_period,
                substep_dt=args.substep_dt,
            )
            if args.witness is not None:
                witness = load_witness(args.witness)
                check_witness_is_independent(witness, load_keyring(args.keyring))
                committer = WitnessCommitter(witness)
        result = build(
            args.csv,
            args.out,
            world.limits,
            identity=identity,
            disclosures=disclosures,
            human_radius=world.human_radius,
            horizon=args.horizon,
            n_samples=args.n_samples,
            seed=args.envelope_seed,
            substep_dt=args.substep_dt,
            occurrence_resolution_s=args.occurrence_resolution,
            records=records,
            commitment=committer,
        )
    except GraphBuildError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except store.StoreError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except CommitmentError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except (KeyringError, DeclarationError, EnforcementError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE

    counts = " ".join(f"{name}={n}" for name, n in sorted(result.edges.items()))
    nodes = " ".join(f"{name}={n}" for name, n in sorted(result.nodes.items()))
    print(
        f"wrote {result.path}: frames={result.frames} "
        f"edges={result.total_edges} ({counts}) nodes ({nodes}) "
        f"bytes={result.size_bytes}"
    )
    if not result.time_base_resolves_frames:
        print(
            f"note: {result.frames} frames landed on "
            f"{result.addressable_instants} addressable instants. This stream was "
            f"sampled faster than {TIME_BASE_MAX_RATE_HZ:g} Hz, which is "
            "1/TIME_TOL_S and the rate above which the artifact's timestamps "
            "stop separating frames. Per-frame answers off this file are good to "
            f"TIME_TOL_S={TIME_TOL_S} s and not to the frame — see "
            f"meta[{META_TIME_BASE_DOMAIN}] and docs/limitations.md section 4. "
            "No tolerance was widened and nothing was dropped.",
            file=sys.stderr,
        )
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
