"""The audit queries — **Claim 2** — and the module the raw stream cannot reach."""

from __future__ import annotations

import argparse
import datetime as _dt
import math
import sqlite3
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from shapely.geometry import Point

from reg import store
from reg.envelope import outer_radius
from reg.tolerances import (
    AREA_QUANT_SIGFIGS,
    DISTANCE_TOL_M,
    TIME_TOL_S,
    quantize_time,
)

__all__ = [
    "ABSENT",
    "ACKNOWLEDGING_PARTY",
    "ANSWERED",
    "ATTESTATION_LAYER",
    "ATTESTATION_PRESENT",
    "CHAIN_VERIFIED",
    "CHECKABLE",
    "CHECKABLE_WITH_A_KEY",
    "CLAUSES",
    "CLAUSE_DECLARED",
    "CLAUSE_ENFORCEMENT",
    "CLAUSE_INTEGRITY",
    "CLAUSE_SCENE",
    "CLAUSE_VIOLATION",
    "CLAIM_ACKNOWLEDGMENT",
    "CLAIM_ANCHOR",
    "CLAIM_CHAIN_INTACT",
    "CLAIM_DISCLOSURES",
    "CLAIM_ENVIRONMENT",
    "CLAIM_LAYER_BASIS",
    "CLAIM_REACHED_POINT",
    "CLAIM_RECOMPUTE",
    "COLD_READ_CLAIMS",
    "COLD_READ_DISCLOSURE_KEYS",
    "COLD_READ_QUESTIONS",
    "COLD_READ_RECOMPUTE_KEYS",
    "COLD_READ_RECORD_CHAINS",
    "COLD_READ_RECORDED_ONLY_KEYS",
    "COLD_READ_SCHEMA_VERSION",
    "COLD_READ_STATES",
    "COULD_NOT_EVALUATE",
    "DPIA_NONE",
    "EDGE_LAYER",
    "EXIT_BROKEN",
    "EXIT_COULD_NOT_EVALUATE",
    "EXIT_OK",
    "EXIT_USAGE",
    "GSN_FIELDS",
    "LAYER_A",
    "LAYER_B",
    "META_ACKNOWLEDGMENT_COUNT",
    "META_ATTESTATION_RECORDS",
    "META_ATTESTATION_RETENTION",
    "META_DECLARATION_COUNT",
    "META_DPIA_REFERENCE",
    "META_ENVELOPE_RETENTION",
    "META_FRAME_COUNT",
    "META_GEOMETRY_RETENTION",
    "META_OCCURRENCE_RESOLUTION",
    "META_OCCURRENCE_RETENTION",
    "META_T_FIRST",
    "META_T_LAST",
    "META_OPERATOR_ID",
    "META_OPERATOR_ID_KIND",
    "META_VERDICT_COUNT",
    "META_WORKER_NOTICE",
    "OCCURRENCE_LAYER",
    "OPERATOR_ID_KINDS",
    "OUTER_BOUNDARY_COLUMN",
    "PASSIVATING_OUTCOMES",
    "PERMITTED_OUTCOME",
    "QUERIES",
    "READABLE_NOT_CHECKABLE",
    "Acknowledged",
    "Adjudication",
    "AnchorStatus",
    "AnchoredEpoch",
    "Answer",
    "Clause",
    "ColdRead",
    "ColdReadClaim",
    "DeclarationVerdicts",
    "DeclaredBound",
    "DeclaredBounds",
    "EnvelopeIntersection",
    "Evidence",
    "FramesAtRisk",
    "IncidentReport",
    "OverlapInterval",
    "Passivation",
    "Passivations",
    "PointwiseCoverage",
    "QueryError",
    "QuerySpec",
    "ReachableEntities",
    "ReachedPoint",
    "RiskInterval",
    "SceneVisit",
    "SchemeAnchor",
    "SeparationTimeline",
    "ViolatingAction",
    "Violations",
    "WORKER_NOTICE_DATE_FORMAT",
    "WORKER_NOTICE_GIVEN",
    "WORKER_NOTICE_NOT_APPLICABLE",
    "WORKER_NOTICE_NOT_GIVEN",
    "WORKER_NOTICE_STATUSES",
    "acknowledgments",
    "anchor_status",
    "attestation_state",
    "available_layers",
    "cold_read",
    "declared_bound",
    "declaration_ids",
    "did_contact_occur",
    "entity_ids",
    "first_envelope_intersection",
    "frame_period",
    "frame_times",
    "frames_at_risk",
    "incident_report",
    "main",
    "min_separation",
    "pointwise_coverage",
    "reachable_entities",
    "reached_point",
    "render",
    "render_anchor_status",
    "render_chain_report",
    "render_cold_read",
    "render_commitment_check",
    "render_incident",
    "run_interval",
    "separation_timeline",
    "time_of_closest_approach",
    "verdicts",
    "verify_chain",
    "violations",
]

ANSWERED = "ANSWERED"

COULD_NOT_EVALUATE = "COULD-NOT-EVALUATE"

EXIT_OK = 0

EXIT_COULD_NOT_EVALUATE = 1
EXIT_USAGE = 2

EXIT_BROKEN = 3


EDGE_LAYER = "edge"

OCCURRENCE_LAYER = "occurrence"

ATTESTATION_LAYER = "attestation"

LAYER_A = "A"
LAYER_B = "B"


META_T_FIRST = "t_first"

META_T_LAST = "t_last"

META_FRAME_COUNT = "frame_count"

META_ENVELOPE_RETENTION = "envelope_row_retention"

META_GEOMETRY_RETENTION = "envelope_geometry_retention"

META_OCCURRENCE_RETENTION = "occurrence_retention"

META_OCCURRENCE_RESOLUTION = "occurrence_time_resolution_s"

META_ATTESTATION_RECORDS = "attestation_records"
ATTESTATION_PRESENT = "present"

META_ATTESTATION_RETENTION = "attestation_retention"

META_DECLARATION_COUNT = "declaration_count"
META_VERDICT_COUNT = "verdict_count"
META_ACKNOWLEDGMENT_COUNT = "acknowledgment_count"

META_OPERATOR_ID = "operator_id"

META_WORKER_NOTICE = "worker_notice"
META_DPIA_REFERENCE = "dpia_reference"
META_OPERATOR_ID_KIND = "operator_id_kind"

COLD_READ_DISCLOSURE_KEYS = (
    META_WORKER_NOTICE,
    META_DPIA_REFERENCE,
    META_OPERATOR_ID_KIND,
)

WORKER_NOTICE_NOT_GIVEN = "not-given"
DPIA_NONE = "none"

WORKER_NOTICE_GIVEN = "given"
WORKER_NOTICE_NOT_APPLICABLE = "not-applicable"
WORKER_NOTICE_STATUSES = (
    WORKER_NOTICE_GIVEN,
    WORKER_NOTICE_NOT_GIVEN,
    WORKER_NOTICE_NOT_APPLICABLE,
)
WORKER_NOTICE_DATE_FORMAT = "%Y/%m/%d"
OPERATOR_ID_KINDS = ("pseudonym", "direct-identifier")

_NOTICE_SEPARATOR = " "

_FORBIDDEN_DISCLOSURE_CHARS = ("\n", "\r", "\t", "\x00")

ACKNOWLEDGING_PARTY = "enforcement"

PERMITTED_OUTCOME = "PERMIT"

PASSIVATING_OUTCOMES: tuple[str, ...] = ("VETO", "SAFE_STATE")

CHAIN_VERIFIED = "VERIFIED"

_ADJACENCY_SLACK_FRAMES = 0.5


class QueryError(Exception):
    """The question, as asked, cannot be put to this artifact."""


@dataclass(frozen=True)
class QuerySpec:
    """One supported question: what it asks, what it needs, what it is good to."""

    name: str
    question: str
    answerable_from: frozenset[str]
    arguments: tuple[str, ...]
    tolerance: str
    why_not: str
    layer_tag: str


_SCENE_LAYER = LAYER_B

_RECORD_LAYER = LAYER_A

_ROOM_FRAME_LAYER = LAYER_B

QUERIES: dict[str, QuerySpec] = {
    "separation_timeline": QuerySpec(
        name="separation_timeline",
        question="the minimum robot-to-entity distance at every frame of the run",
        answerable_from=frozenset({EDGE_LAYER}),
        arguments=("ENTITY_ID",),
        tolerance="per frame, |d_graph - d_csv| <= DISTANCE_TOL_M",
        why_not=(
            "The occurrence layer holds events, not states. There is no "
            "per-frame separation in it at any resolution and no honest way to "
            "produce one: the intervals between occurrences are exactly what "
            "that layer discarded (docs/lossiness.md, Level 1, 'Cannot "
            "answer')."
        ),
        layer_tag=_SCENE_LAYER,
    ),
    "first_envelope_intersection": QuerySpec(
        name="first_envelope_intersection",
        question=(
            "when the entity first entered the robot's computed reachable "
            "envelope, and every interval it was inside for"
        ),
        answerable_from=frozenset({EDGE_LAYER}),
        arguments=("ENTITY_ID",),
        tolerance=(
            "|t_graph - t_csv| <= TIME_TOL_S, interval endpoints likewise; "
            "overlap areas at AREA_QUANT_SIGFIGS significant figures"
        ),
        why_not=(
            "The occurrence layer records envelope_entered and envelope_left "
            "at its own resolution and carries no overlap area at all, so it "
            "can locate the entry to that resolution but cannot produce the "
            "intervals this query returns."
        ),
        layer_tag=_SCENE_LAYER,
    ),
    "frames_at_risk": QuerySpec(
        name="frames_at_risk",
        question=(
            "every interval in which the robot-to-entity separation was at or "
            "below a threshold, and how many frames each covers"
        ),
        answerable_from=frozenset({EDGE_LAYER}),
        arguments=("ENTITY_ID", "THRESHOLD_M"),
        tolerance=(
            "interval endpoints to TIME_TOL_S; the threshold test is made on "
            "distances stored to DISTANCE_TOL_M, so a frame whose true "
            "separation is within one quantum of the threshold may fall either "
            "side of it"
        ),
        why_not=(
            "A threshold test is a per-frame question about a metric, and the "
            "occurrence layer retains no metric between events."
        ),
        layer_tag=_SCENE_LAYER,
    ),
    "reachable_entities": QuerySpec(
        name="reachable_entities",
        question=(
            "which entities were ever inside the reachable envelope during a "
            "time window"
        ),
        answerable_from=frozenset({EDGE_LAYER}),
        arguments=("T_START", "T_END"),
        tolerance=(
            "exact set equality — no tolerance; a missing or extra entity is a "
            "failure. The window endpoints are read at TIME_TOL_S"
        ),
        why_not=(
            "The occurrence layer's envelope_entered and envelope_left rows are "
            "timestamped to the occurrence resolution, which is coarser than "
            "the window a caller asks about; set membership derived from them "
            "would be exact-looking and wrong at the edges."
        ),
        layer_tag=_SCENE_LAYER,
    ),
    "min_separation": QuerySpec(
        name="min_separation",
        question="the smallest robot-to-entity separation over the whole run",
        answerable_from=frozenset({EDGE_LAYER, OCCURRENCE_LAYER}),
        arguments=("ENTITY_ID",),
        tolerance="|d_graph - d_csv| <= DISTANCE_TOL_M",
        why_not="",
        layer_tag=_SCENE_LAYER,
    ),
    "time_of_closest_approach": QuerySpec(
        name="time_of_closest_approach",
        question="when the smallest separation of the run was first observed",
        answerable_from=frozenset({EDGE_LAYER, OCCURRENCE_LAYER}),
        arguments=("ENTITY_ID",),
        tolerance=(
            "TIME_TOL_S from the edge layer, the artifact's stated occurrence "
            "resolution from the occurrence layer — two orders of magnitude "
            "apart, and the answer says which one it is"
        ),
        why_not="",
        layer_tag=_SCENE_LAYER,
    ),
    "did_contact_occur": QuerySpec(
        name="did_contact_occur",
        question="whether the robot body and the entity ever intersected",
        answerable_from=frozenset({EDGE_LAYER, OCCURRENCE_LAYER}),
        arguments=("ENTITY_ID",),
        tolerance="exact — a missed or invented contact is a failure",
        why_not="",
        layer_tag=_SCENE_LAYER,
    ),
    "reached_point": QuerySpec(
        name="reached_point",
        question=(
            "whether the robot could have reached the room-frame point (x, y) "
            "at time t, tested against the outer boundary the file retains"
        ),
        answerable_from=frozenset({EDGE_LAYER}),
        arguments=("X_M", "Y_M", "T"),
        tolerance=(
            "t is quantized to TIME_TOL_S, because that is the resolution the "
            "HAS_ENVELOPE endpoints were recorded at; the containment test "
            "itself is exact and has no tolerance at all. The retained outer "
            "boundary is the one polygon in this artifact that is **not** "
            "simplified (reg.graph, issue #257), so no length in this answer "
            "has been rounded and DISTANCE_TOL_M is not spent here"
        ),
        why_not=(
            "The occurrence layer holds events at instants. It retains no "
            "envelope row, so there is no boundary in it to test a point "
            "against, and no robot_config row either, so there is nothing to "
            "recompute one from (docs/lossiness.md, Level 1)."
        ),
        layer_tag=_ROOM_FRAME_LAYER,
    ),
    "declared_bound": QuerySpec(
        name="declared_bound",
        question="what the policy claimed, and signed, was in force at time t",
        answerable_from=frozenset({ATTESTATION_LAYER}),
        arguments=("T",),
        tolerance=(
            "none — exact field equality. Record timestamps are stored as the "
            "record carries them and are not quantized to TIME_TOL_S: the MAC "
            "covers the instant the policy signed, and a rounded version of it "
            "is an instant nobody signed"
        ),
        why_not=(
            "Neither scene layer holds a declaration. The edge layer records "
            "where the reachable set was, which is a fact about the robot; what "
            "the policy *claimed* about it is a signed record, and an artifact "
            "built without one holds no answer at any resolution."
        ),
        layer_tag=_RECORD_LAYER,
    ),
    "violations": QuerySpec(
        name="violations",
        question=(
            "every commanded action in a window that enforcement did not permit "
            "as issued, with its fault code"
        ),
        answerable_from=frozenset({ATTESTATION_LAYER}),
        arguments=("T_START", "T_END"),
        tolerance=(
            "none — the exact set of (t, fault_code) the record holds. A missed "
            "or invented fault is a failure, not a near miss"
        ),
        why_not=(
            "A fault is a finding an independent enforcement layer signed. It "
            "is in the verdict stream or it is nowhere; no density of scene "
            "edges reconstructs one."
        ),
        layer_tag=_RECORD_LAYER,
    ),
    "verdicts": QuerySpec(
        name="verdicts",
        question=(
            "every adjudication of one declaration — what enforcement did about "
            "it, and why. Many, not one"
        ),
        answerable_from=frozenset({ATTESTATION_LAYER}),
        arguments=("DECLARATION_ID",),
        tolerance="none — exact field equality against the stored record",
        why_not=(
            "The verdict stream is the answer and the scene layers hold none of "
            "it."
        ),
        layer_tag=_RECORD_LAYER,
    ),
    "acknowledgments": QuerySpec(
        name="acknowledgments",
        question=(
            "every passivation of the run, and for each one whether it was "
            "acknowledged, by which party, when and why"
        ),
        answerable_from=frozenset({ATTESTATION_LAYER}),
        arguments=(),
        tolerance=(
            "none — exact field equality against the stored records. The "
            "instants are the ones the acknowledgment and the verdict were "
            "signed at and are not quantized"
        ),
        why_not=(
            "An acknowledgment is a signed record of what a party stated. It is "
            "in the enforcement chain or it is nowhere; no density of scene "
            "edges reconstructs a party clearing a fault."
        ),
        layer_tag=_RECORD_LAYER,
    ),
}


@dataclass(frozen=True)
class Answer:
    """One query's answer, with everything needed to read it."""

    query: str
    verdict: str
    layer: str | None
    value: object | None
    tolerances: Mapping[str, float] = field(default_factory=dict)
    reason: str = ""

    @property
    def answered(self) -> bool:
        return self.verdict == ANSWERED


@dataclass(frozen=True)
class SeparationTimeline:
    """docs/lossiness.md query 1, in full: one distance per frame of the run."""

    entity_id: str
    samples: tuple[tuple[float, float], ...]
    frame_period_s: float

    @property
    def frames(self) -> int:
        return len(self.samples)


@dataclass(frozen=True)
class OverlapInterval:
    """One span during which an entity was inside the envelope."""

    t_start: float
    t_end: float
    frames: int
    max_overlap_area: float


@dataclass(frozen=True)
class EnvelopeIntersection:
    """docs/lossiness.md query 2."""

    entity_id: str
    t_first: float | None
    intervals: tuple[OverlapInterval, ...]


@dataclass(frozen=True)
class RiskInterval:
    """One span at or below the threshold, with the worst separation in it."""

    t_start: float
    t_end: float
    frames: int
    min_distance: float


@dataclass(frozen=True)
class FramesAtRisk:
    """docs/lossiness.md query 3."""

    entity_id: str
    threshold_m: float
    intervals: tuple[RiskInterval, ...]
    frames: int
    frame_period_s: float


@dataclass(frozen=True)
class ReachableEntities:
    """docs/lossiness.md query 4. **Exact set equality, no tolerance.**"""

    t_start: float
    t_end: float
    entity_ids: tuple[str, ...]
    declared: tuple[str, ...]


@dataclass(frozen=True)
class PointwiseCoverage:
    """How much of a run *could the robot have reached (x, y)* can be put to."""

    frames: int
    envelope_rows: int
    pointwise_rows: int
    radial_rows: int


@dataclass(frozen=True)
class ReachedPoint:
    """Whether one room-frame point was inside the retained outer set at `t`."""

    x: float
    y: float
    t: float
    could_have_reached: bool
    envelope_id: str
    envelope_layer: str
    outer_area_m2: float
    outer_radius_m: float
    coverage: PointwiseCoverage


@dataclass(frozen=True)
class DeclaredBound:
    """One declaration and the region it claimed, as the record carries them."""

    declaration_id: str
    seq: int
    t_issued: float
    horizon: float
    action_class: str
    envelope_id: str
    area: float

    @property
    def t_expires(self) -> float:
        """The last instant the policy claimed this statement was good for."""
        return self.t_issued + self.horizon


@dataclass(frozen=True)
class DeclaredBounds:
    """docs/plan.md Phase 7, query 5 — what the policy claimed at time `t`."""

    t: float
    bounds: tuple[DeclaredBound, ...]

    @property
    def window(self) -> tuple[float, float]:
        """The union span of every claim in force: `(earliest, latest)`."""
        return (
            min(b.t_issued for b in self.bounds),
            max(b.t_expires for b in self.bounds),
        )


@dataclass(frozen=True)
class ViolatingAction:
    """One commanded action enforcement did not permit as issued."""

    verdict_id: str
    seq: int
    t: float
    outcome: str
    fault: str | None
    declaration_id: str | None
    applied_envelope_id: str | None
    applied_area: float | None


@dataclass(frozen=True)
class Violations:
    """docs/plan.md Phase 7, query 6, over a window."""

    t_start: float
    t_end: float
    actions: tuple[ViolatingAction, ...]
    faults: tuple[str, ...]
    adjudications: int

    @property
    def began(self) -> float | None:
        """The instant of the earliest refused action, or `None` if there were"""
        return self.actions[0].t if self.actions else None


@dataclass(frozen=True)
class Adjudication:
    """One verdict against one declaration: what enforcement did, and why."""

    verdict_id: str
    seq: int
    t: float
    outcome: str
    fault: str | None
    applied_envelope_id: str | None
    applied_area: float | None


@dataclass(frozen=True)
class DeclarationVerdicts:
    """docs/plan.md Phase 7, query 7. **Many verdicts, not one.**"""

    declaration_id: str
    adjudications: tuple[Adjudication, ...]

    @property
    def outcomes(self) -> tuple[str, ...]:
        """Every distinct outcome this declaration received, sorted."""
        return tuple(sorted({a.outcome for a in self.adjudications}))


@dataclass(frozen=True)
class Acknowledged:
    """One acknowledgment as the artifact holds it: who, when and why."""

    ack_id: str
    seq: int
    t: float
    fault: str
    reason: str
    party: str
    operator_id: str | None


@dataclass(frozen=True)
class Passivation:
    """One stretch of the run in which enforcement had the robot stopped."""

    verdict_id: str
    seq: int
    fault: str
    t_start: float
    t_end: float | None
    verdicts: int
    acknowledgment: Acknowledged | None

    @property
    def acknowledged(self) -> bool:
        return self.acknowledgment is not None


@dataclass(frozen=True)
class Passivations:
    """docs/plan.md Phase 4's asymmetry, answered from the file (issue #247)."""

    passivations: tuple[Passivation, ...]
    unmatched: tuple[Acknowledged, ...]

    @property
    def unacknowledged(self) -> tuple[Passivation, ...]:
        return tuple(p for p in self.passivations if not p.acknowledged)

    @property
    def answered(self) -> bool:
        """Whether *and by whom* has an answer for every passivation of the run."""
        return not self.unacknowledged and not self.unmatched


@dataclass(frozen=True)
class SceneVisit:
    """One entity inside the computed envelope for one span. **Layer B.**"""

    entity_id: str
    t_start: float
    t_end: float
    frames: int


GSN_FIELDS: tuple[str, ...] = (
    "goal",
    "strategy",
    "solution",
    "assumption",
    "justification",
)

CLAUSE_INTEGRITY = "integrity"
CLAUSE_DECLARED = "declared"
CLAUSE_VIOLATION = "violation"
CLAUSE_ENFORCEMENT = "enforcement"
CLAUSE_SCENE = "scene"

CLAUSES: tuple[str, ...] = (
    CLAUSE_DECLARED,
    CLAUSE_VIOLATION,
    CLAUSE_ENFORCEMENT,
    CLAUSE_SCENE,
    CLAUSE_INTEGRITY,
)


@dataclass(frozen=True)
class SchemeAnchor:
    """One anchor scheme's finding for one closed epoch."""

    scheme: str
    state: str
    reason: str


@dataclass(frozen=True)
class AnchoredEpoch:
    """One closed epoch's anchor findings, one per anchor scheme the artifact uses."""

    chain: str
    epoch: int
    schemes: tuple[SchemeAnchor, ...]


@dataclass(frozen=True)
class AnchorStatus:
    """The artifact's anchor posture: per-epoch findings and the artifact-level roll-up."""

    epochs: tuple[AnchoredEpoch, ...]
    state: str
    reason: str


def anchor_status(
    conn: sqlite3.Connection, tsa_roots: Sequence[bytes] = ()
) -> AnchorStatus:
    """Which closed epochs are anchored, under which schemes, and whether the anchors check out."""
    from reg import anchor_rekor, anchor_tsa

    try:
        present = {
            str(row[0])
            for row in conn.execute(
                "SELECT DISTINCT scheme FROM anchor_receipts"
            ).fetchall()
        }
    except sqlite3.OperationalError:
        present = set()
    known = {anchor_tsa.TSA_SCHEME, anchor_rekor.REKOR_SCHEME}
    unknown = sorted(present - known)

    per_epoch: dict[tuple[str, int], list[SchemeAnchor]] = {}
    order: list[tuple[str, int]] = []
    if anchor_tsa.TSA_SCHEME in present:
        check = anchor_tsa.verify_anchors(conn, tsa_roots)
        for finding in check.epochs:
            key = (finding.chain, finding.epoch)
            if key not in per_epoch:
                per_epoch[key] = []
                order.append(key)
            per_epoch[key].append(
                SchemeAnchor(
                    scheme=anchor_tsa.TSA_SCHEME,
                    state=finding.state.value,
                    reason=finding.reason,
                )
            )
    if anchor_rekor.REKOR_SCHEME in present:
        check = anchor_rekor.verify_anchors(conn)
        for finding in check.epochs:
            key = (finding.chain, finding.epoch)
            if key not in per_epoch:
                per_epoch[key] = []
                order.append(key)
            per_epoch[key].append(
                SchemeAnchor(
                    scheme=anchor_rekor.REKOR_SCHEME,
                    state=finding.state.value,
                    reason=finding.reason,
                )
            )
    epochs = tuple(
        AnchoredEpoch(chain=chain, epoch=epoch, schemes=tuple(per_epoch[(chain, epoch)]))
        for chain, epoch in order
    )
    states = [finding.state for epoch in epochs for finding in epoch.schemes]
    if any(state == "INVALID" for state in states):
        state = "INVALID"
    elif not states or unknown or any(state == "COULD-NOT-EVALUATE" for state in states):
        state = "COULD-NOT-EVALUATE"
    else:
        state = "VALID"
    if not present:
        reason = (
            "this artifact holds no anchor receipts. Its chain deters editing "
            "and does not deter re-issuance: the party that signed the "
            "records could have produced the whole history offline, and no "
            "third party witnessed any of it."
        )
    else:
        parts = [f"{len(epochs)} closed epoch(s)"]
        if states:
            counts: dict[str, int] = {}
            for finding_state in states:
                counts[finding_state] = counts.get(finding_state, 0) + 1
            tally = ", ".join(
                f"{n} {finding_state}" for finding_state, n in sorted(counts.items())
            )
            parts.append(f"with anchor findings ({tally})")
        parts.append(f"across {len(present)} scheme(s): {', '.join(sorted(present))}.")
        reason = " ".join(parts)
        if unknown:
            reason += (
                f" Scheme(s) {', '.join(unknown)} hold receipts this reader "
                "does not implement; reported could-not-evaluate rather than "
                "unanchored."
            )
    return AnchorStatus(epochs=epochs, state=state, reason=reason)


def _anchor_status_if_any(conn: sqlite3.Connection) -> AnchorStatus | None:
    """`anchor_status` where the artifact holds receipts, else `None`."""
    try:
        receipts = conn.execute("SELECT COUNT(*) FROM anchor_receipts").fetchone()[0]
    except sqlite3.OperationalError:
        return None
    return anchor_status(conn) if receipts else None


@dataclass(frozen=True)
class Evidence:
    """A GSN **solution**: one evidence item, and the layer it is read from."""

    kind: str
    ref: str
    layer: str
    detail: str


@dataclass(frozen=True)
class Clause:
    """One ordered clause of the report: what it says, and whether it could say it."""

    name: str
    verdict: str
    layer: str
    text: str
    solution: tuple[Evidence, ...] = ()

    @property
    def answered(self) -> bool:
        """Whether this clause reached a finding at all."""
        return self.verdict != COULD_NOT_EVALUATE


@dataclass(frozen=True)
class IncidentReport:
    """docs/plan.md Phase 7's demo sentence, as structured output."""

    t_incident: float
    verdict: str
    reason: str
    integrity: str
    clauses: tuple[Clause, ...]

    # --- GSN (docs/prior-art.md §7). Field names only; no renderer. ---
    goal: str
    strategy: str
    solution: tuple[Evidence, ...]
    assumption: tuple[str, ...]
    justification: str

    violation: ViolatingAction | None = None
    first_refusal: ViolatingAction | None = None
    bounds: tuple[DeclaredBound, ...] = ()
    scene: tuple[SceneVisit, ...] = ()

    anchoring: AnchorStatus | None = None

    @property
    def answered(self) -> bool:
        return self.verdict == ANSWERED

    @property
    def integrity_verified(self) -> bool:
        return self.integrity == CHAIN_VERIFIED

    @property
    def incident(self) -> bool:
        """Whether the record holds a refused action in the window. `False` is an"""
        return self.violation is not None

    def clause(self, name: str) -> Clause:
        """One clause by name, or a `QueryError` naming the clauses present."""
        for item in self.clauses:
            if item.name == name:
                return item
        raise QueryError(
            f"this report has no {name!r} clause; it has "
            f"{[c.name for c in self.clauses]}."
        )


def _meta(conn: sqlite3.Connection, key: str) -> str:
    value = store.get_meta(conn, key)
    if value is None:
        raise QueryError(
            f"this artifact has no meta[{key!r}], so it does not state a fact "
            "every answer below depends on. Substituting one would put a number "
            "in an audit answer that nothing in the file produced."
        )
    return value


def _meta_float(conn: sqlite3.Connection, key: str) -> float:
    raw = _meta(conn, key)
    try:
        return float(raw)
    except ValueError as exc:
        raise QueryError(f"meta[{key!r}] is {raw!r}, not a number.") from exc


def frame_period(conn: sqlite3.Connection) -> float:
    """The stream's frame period, in seconds, from the artifact's provenance."""
    period = _meta_float(conn, store.META_FRAME_PERIOD)
    if not period > 0.0:
        raise QueryError(
            f"meta[{store.META_FRAME_PERIOD!r}] is {period}. A run whose frames "
            "are zero seconds apart has no timeline, and every frame count "
            "below would be a division by it."
        )
    return period


def run_interval(conn: sqlite3.Connection) -> tuple[float, float]:
    """`(t_first, t_last)` — the interval this artifact has any evidence about."""
    t_first = _meta_float(conn, META_T_FIRST)
    t_last = _meta_float(conn, META_T_LAST)
    if t_last < t_first:
        raise QueryError(
            f"this artifact says the run ran from {t_first} to {t_last}, which "
            "is backwards. No window can be checked against it."
        )
    return t_first, t_last


def frame_times(conn: sqlite3.Connection) -> tuple[float, ...]:
    """Every frame's timestamp, quantized, in order."""
    period = frame_period(conn)
    t_first = _meta_float(conn, META_T_FIRST)
    count = int(_meta_float(conn, META_FRAME_COUNT))
    if count < 1:
        raise QueryError(
            f"meta[{META_FRAME_COUNT!r}] is {count}. A run of no frames is a "
            "build that did not happen, not a run in which nothing was observed."
        )
    return tuple(quantize_time(t_first + i * period) for i in range(count))


def entity_ids(conn: sqlite3.Connection) -> tuple[str, ...]:
    """Every entity the artifact declares, in id order."""
    rows = conn.execute(
        "SELECT n.node_id AS entity_id FROM entity e "
        "JOIN node n ON n.node_key = e.entity_key ORDER BY n.node_id"
    ).fetchall()
    return tuple(str(row["entity_id"]) for row in rows)


def available_layers(conn: sqlite3.Connection) -> frozenset[str]:
    """Which layers this artifact actually holds rows in."""
    found: set[str] = set()
    for layer, table in ((EDGE_LAYER, "edge"), (OCCURRENCE_LAYER, "occurrence")):
        if conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() is not None:  # noqa: S608
            found.add(layer)
    return frozenset(found)


def _require_entity(conn: sqlite3.Connection, entity_id: str) -> str:
    """`entity_id`, or a `QueryError` naming every entity that is present."""
    entity_id = str(entity_id)
    known = entity_ids(conn)
    if entity_id in known:
        return entity_id
    if not known:
        raise QueryError(
            f"{entity_id!r} is not in this artifact, which declares no entities "
            "at all. Nothing was ever entered into its entity set, so it holds "
            "no evidence about anything in the scene."
        )
    raise QueryError(
        f"{entity_id!r} is not an entity in this artifact. It declares "
        f"{list(known)}. An entity that was never declared leaves no trace, so "
        "an empty answer for it would read as evidence that it was not there "
        "(docs/lossiness.md Unanswerable #2)."
    )


def _in_edge_layer(conn: sqlite3.Connection, entity_id: str) -> bool:
    """Whether the edge layer holds any relationship at all with this entity."""
    key = store.node_key(conn, str(entity_id))
    if key is None:
        return False
    row = conn.execute(
        "SELECT 1 FROM edge WHERE dst_key = ? LIMIT 1", (key,)
    ).fetchone()
    return row is not None


def _frames_in(t_start: float, t_end: float, period: float) -> int:
    """How many sampled frames an interval covers. Never a row count."""
    span = round((float(t_end) - float(t_start)) / period)
    return int(span) + 1


def _merge_adjacent(
    rows: Sequence[sqlite3.Row], period: float
) -> list[list[sqlite3.Row]]:
    """Group rows into runs of frame-adjacent intervals, in time order."""
    groups: list[list[sqlite3.Row]] = []
    limit = period * (1.0 + _ADJACENCY_SLACK_FRAMES)
    for row in sorted(rows, key=lambda r: (float(r["t_start"]), int(r["edge_id"]))):
        if groups and float(row["t_start"]) - float(groups[-1][-1]["t_end"]) <= limit:
            groups[-1].append(row)
        else:
            groups.append([row])
    return groups


def _covering_values(
    rows: Sequence[sqlite3.Row], times: Sequence[float], column: str
) -> tuple[tuple[float, float], ...] | None:
    """The value in force at each of `times`, or `None` if one is uncovered."""
    intervals = sorted(
        ((float(r["t_start"]), float(r["t_end"]), r[column]) for r in rows),
        key=lambda item: item[0],
    )
    out: list[tuple[float, float]] = []
    index = 0
    for t in times:
        while index < len(intervals) and intervals[index][1] < t:
            index += 1
        if index >= len(intervals) or intervals[index][0] > t:
            return None
        value = intervals[index][2]
        if value is None:  # pragma: no cover - the schema CHECKs metric presence
            return None
        out.append((t, float(value)))
    return tuple(out)


def _refuse(spec: QuerySpec, layers: frozenset[str], detail: str) -> Answer:
    """A `COULD-NOT-EVALUATE` that names what is missing and what is present."""
    have = ", ".join(sorted(layers)) if layers else "no layer at all"
    return Answer(
        query=spec.name,
        verdict=COULD_NOT_EVALUATE,
        layer=None,
        value=None,
        tolerances={},
        reason=(
            f"{spec.name} is answerable from the "
            f"{' or '.join(sorted(spec.answerable_from))} layer; this artifact "
            f"holds {have}. {detail}"
        ),
    )


def _no_layer(spec: QuerySpec, layers: frozenset[str]) -> Answer:
    return _refuse(spec, layers, spec.why_not or "")


def _layer_for(spec: QuerySpec, layers: frozenset[str]) -> str | None:
    """Which layer answers this query in this artifact, or `None` for neither."""
    for layer in (EDGE_LAYER, OCCURRENCE_LAYER):
        if layer in spec.answerable_from and layer in layers:
            return layer
    return None


def _occurrence_resolution(conn: sqlite3.Connection) -> float:
    """What the occurrence layer's timestamps were rounded to, from the file."""
    resolution = _meta_float(conn, META_OCCURRENCE_RESOLUTION)
    if not resolution > 0.0:
        raise QueryError(
            f"meta[{META_OCCURRENCE_RESOLUTION!r}] is {resolution}. A resolution "
            "of zero would claim the occurrence timestamps are exact, which is "
            "the one thing that layer does not promise."
        )
    return resolution


def separation_timeline(conn: sqlite3.Connection, entity_id: str) -> Answer:
    """Query 1 — the minimum robot-to-entity distance at every frame."""
    spec = QUERIES["separation_timeline"]
    entity_id = _require_entity(conn, entity_id)
    layers = available_layers(conn)
    if EDGE_LAYER not in layers:
        return _no_layer(spec, layers)

    rows = store.read_edges(conn, edge_type="SEPARATION", dst_id=entity_id)
    if not rows:
        return _refuse(
            spec,
            layers,
            f"the edge layer holds no SEPARATION interval for {entity_id!r}. An "
            "artifact silent about a separation has not observed a large one.",
        )
    times = frame_times(conn)
    samples = _covering_values(rows, times, "min_distance")
    if samples is None:
        return _refuse(
            spec,
            layers,
            f"the {len(rows)} SEPARATION interval(s) for {entity_id!r} do not "
            f"cover all {len(times)} frames of the run. A partial timeline is "
            "not a timeline.",
        )
    return Answer(
        query=spec.name,
        verdict=ANSWERED,
        layer=EDGE_LAYER,
        value=SeparationTimeline(
            entity_id=entity_id,
            samples=samples,
            frame_period_s=frame_period(conn),
        ),
        tolerances={"distance_m": DISTANCE_TOL_M, "time_s": TIME_TOL_S},
        reason=(
            f"read from {len(rows)} SEPARATION interval(s) covering all "
            f"{len(times)} frames"
        ),
    )


def first_envelope_intersection(conn: sqlite3.Connection, entity_id: str) -> Answer:
    """Query 2 — first entry into the reachable set, plus the overlap intervals."""
    spec = QUERIES["first_envelope_intersection"]
    entity_id = _require_entity(conn, entity_id)
    layers = available_layers(conn)
    if EDGE_LAYER not in layers:
        return _no_layer(spec, layers)
    if not _in_edge_layer(conn, entity_id):
        return _refuse(
            spec,
            layers,
            f"the edge layer holds no relationship of any kind with "
            f"{entity_id!r}, so its silence about an intersection is silence "
            "and not a negative.",
        )

    period = frame_period(conn)
    rows = store.read_edges(conn, edge_type="INTERSECTS", dst_id=entity_id)
    intervals = tuple(
        OverlapInterval(
            t_start=float(group[0]["t_start"]),
            t_end=float(group[-1]["t_end"]),
            frames=_frames_in(
                float(group[0]["t_start"]), float(group[-1]["t_end"]), period
            ),
            max_overlap_area=max(float(r["overlap_area"]) for r in group),
        )
        for group in _merge_adjacent(rows, period)
    )
    return Answer(
        query=spec.name,
        verdict=ANSWERED,
        layer=EDGE_LAYER,
        value=EnvelopeIntersection(
            entity_id=entity_id,
            t_first=intervals[0].t_start if intervals else None,
            intervals=intervals,
        ),
        tolerances={"time_s": TIME_TOL_S, "area_sigfigs": float(AREA_QUANT_SIGFIGS)},
        reason=(
            f"{len(rows)} INTERSECTS row(s) merged into {len(intervals)} "
            "visit(s)"
            if rows
            else (
                "the edge layer records relationships with this entity and no "
                "INTERSECTS interval among them, so it was never inside the "
                "computed envelope"
            )
        ),
    )


def frames_at_risk(
    conn: sqlite3.Connection, entity_id: str, threshold: float
) -> Answer:
    """Query 3 — every interval at or below `threshold` metres of separation."""
    spec = QUERIES["frames_at_risk"]
    entity_id = _require_entity(conn, entity_id)
    threshold = _positive_distance(threshold, "threshold")
    layers = available_layers(conn)
    if EDGE_LAYER not in layers:
        return _no_layer(spec, layers)

    rows = store.read_edges(conn, edge_type="SEPARATION", dst_id=entity_id)
    if not rows:
        return _refuse(
            spec,
            layers,
            f"the edge layer holds no SEPARATION interval for {entity_id!r}, so "
            "there is nothing to compare against the threshold. An empty "
            "interval set here would read as 'never at risk'.",
        )

    period = frame_period(conn)
    breached = [r for r in rows if float(r["min_distance"]) <= threshold]
    intervals = tuple(
        RiskInterval(
            t_start=float(group[0]["t_start"]),
            t_end=float(group[-1]["t_end"]),
            frames=_frames_in(
                float(group[0]["t_start"]), float(group[-1]["t_end"]), period
            ),
            min_distance=min(float(r["min_distance"]) for r in group),
        )
        for group in _merge_adjacent(breached, period)
    )
    return Answer(
        query=spec.name,
        verdict=ANSWERED,
        layer=EDGE_LAYER,
        value=FramesAtRisk(
            entity_id=entity_id,
            threshold_m=threshold,
            intervals=intervals,
            frames=sum(i.frames for i in intervals),
            frame_period_s=period,
        ),
        tolerances={"distance_m": DISTANCE_TOL_M, "time_s": TIME_TOL_S},
        reason=(
            f"{len(breached)} of {len(rows)} SEPARATION interval(s) are at or "
            f"below {threshold} m, merged into {len(intervals)} span(s)"
        ),
    )


def reachable_entities(
    conn: sqlite3.Connection, t_start: float, t_end: float
) -> Answer:
    """Query 4 — which entities were ever inside the envelope in a window."""
    spec = QUERIES["reachable_entities"]
    t_start = _finite(t_start, "t_start")
    t_end = _finite(t_end, "t_end")
    if t_end < t_start:
        raise QueryError(
            f"the window [{t_start}, {t_end}] runs backwards. A backwards window "
            "matches no interval, so it would come back as 'no entity was "
            "inside' rather than as the mistake it is."
        )
    first, last = run_interval(conn)
    if t_start < first - TIME_TOL_S or t_end > last + TIME_TOL_S:
        raise QueryError(
            f"the window [{t_start}, {t_end}] is not inside this run, which "
            f"spans [{first}, {last}]. The artifact holds no evidence outside "
            "that interval, and answering from the nearest one would answer "
            "about a different time."
        )

    layers = available_layers(conn)
    if EDGE_LAYER not in layers:
        return _no_layer(spec, layers)

    window_start = quantize_time(t_start)
    window_end = quantize_time(t_end)
    rows = store.read_edges(conn, edge_type="INTERSECTS")
    inside = sorted(
        {
            str(row["dst_id"])
            for row in rows
            if float(row["t_start"]) <= window_end
            and float(row["t_end"]) >= window_start
        }
    )
    declared = entity_ids(conn)
    return Answer(
        query=spec.name,
        verdict=ANSWERED,
        layer=EDGE_LAYER,
        value=ReachableEntities(
            t_start=window_start,
            t_end=window_end,
            entity_ids=tuple(inside),
            declared=declared,
        ),
        tolerances={"time_s": TIME_TOL_S},
        reason=(
            f"{len(rows)} INTERSECTS interval(s) tested against "
            f"[{window_start}, {window_end}]; {len(declared)} entity/entities "
            "declared"
        ),
    )


def min_separation(conn: sqlite3.Connection, entity_id: str) -> Answer:
    """The smallest robot-to-entity separation over the run, in metres."""
    spec = QUERIES["min_separation"]
    entity_id = _require_entity(conn, entity_id)
    layers = available_layers(conn)
    layer = _layer_for(spec, layers)
    if layer is None:
        return _no_layer(spec, layers)

    if layer == EDGE_LAYER:
        rows = store.read_edges(conn, edge_type="SEPARATION", dst_id=entity_id)
        if not rows:
            return _refuse(
                spec,
                layers,
                f"the edge layer holds no SEPARATION interval for {entity_id!r}. "
                "An artifact silent about a separation has not observed one of "
                "zero, and must not be read as having observed a large one.",
            )
        return Answer(
            query=spec.name,
            verdict=ANSWERED,
            layer=EDGE_LAYER,
            value=min(float(r["min_distance"]) for r in rows),
            tolerances={"distance_m": DISTANCE_TOL_M},
            reason=f"smallest of {len(rows)} SEPARATION interval(s)",
        )

    rows = store.read_occurrences(
        conn, occurrence_type="closest_approach", entity_id=entity_id
    )
    if not rows:
        return _refuse(
            spec,
            layers,
            f"no closest_approach occurrence names {entity_id!r}, and this "
            "artifact holds no edge layer to fall back on.",
        )
    return Answer(
        query=spec.name,
        verdict=ANSWERED,
        layer=OCCURRENCE_LAYER,
        value=float(rows[0]["value"]),
        tolerances={"distance_m": DISTANCE_TOL_M},
        reason="from the closest_approach occurrence",
    )


def time_of_closest_approach(conn: sqlite3.Connection, entity_id: str) -> Answer:
    """When the run's smallest separation to `entity_id` was first observed."""
    spec = QUERIES["time_of_closest_approach"]
    entity_id = _require_entity(conn, entity_id)
    layers = available_layers(conn)
    layer = _layer_for(spec, layers)
    if layer is None:
        return _no_layer(spec, layers)

    if layer == EDGE_LAYER:
        rows = store.read_edges(conn, edge_type="SEPARATION", dst_id=entity_id)
        if not rows:
            return _refuse(
                spec,
                layers,
                f"the edge layer holds no SEPARATION interval for {entity_id!r}, "
                "so there is no closest approach in it to locate.",
            )
        smallest = min(float(r["min_distance"]) for r in rows)
        earliest = min(
            float(r["t_start"])
            for r in rows
            if float(r["min_distance"]) == smallest
        )
        return Answer(
            query=spec.name,
            verdict=ANSWERED,
            layer=EDGE_LAYER,
            value=earliest,
            tolerances={"time_s": TIME_TOL_S, "distance_m": DISTANCE_TOL_M},
            reason=(
                f"earliest SEPARATION interval whose min_distance is the run's "
                f"smallest ({smallest} m)"
            ),
        )

    rows = store.read_occurrences(
        conn, occurrence_type="closest_approach", entity_id=entity_id
    )
    if not rows:
        return _refuse(
            spec,
            layers,
            f"no closest_approach occurrence names {entity_id!r}, and this "
            "artifact holds no edge layer to fall back on.",
        )
    return Answer(
        query=spec.name,
        verdict=ANSWERED,
        layer=OCCURRENCE_LAYER,
        value=float(rows[0]["t"]),
        tolerances={
            "time_s": _occurrence_resolution(conn),
            "distance_m": DISTANCE_TOL_M,
        },
        reason=(
            "from the closest_approach occurrence, at this artifact's stated "
            "occurrence resolution"
        ),
    )


def did_contact_occur(conn: sqlite3.Connection, entity_id: str) -> Answer:
    """Whether the robot body and the entity ever intersected."""
    spec = QUERIES["did_contact_occur"]
    entity_id = _require_entity(conn, entity_id)
    layers = available_layers(conn)
    layer = _layer_for(spec, layers)
    if layer is None:
        return _no_layer(spec, layers)

    if layer == EDGE_LAYER:
        if not _in_edge_layer(conn, entity_id):
            return _refuse(
                spec,
                layers,
                f"the edge layer holds no relationship of any kind with "
                f"{entity_id!r}. Its silence about a contact is silence, not a "
                "negative.",
            )
        rows = store.read_edges(conn, edge_type="CONTACT", dst_id=entity_id)
        return Answer(
            query=spec.name,
            verdict=ANSWERED,
            layer=EDGE_LAYER,
            value=bool(rows),
            tolerances={},
            reason=(
                f"{len(rows)} CONTACT interval(s); the edge layer retains every "
                "relationship that held, so none means none"
            ),
        )

    if store.get_meta(conn, META_OCCURRENCE_RETENTION) is None:
        return _refuse(
            spec,
            layers,
            f"this artifact does not state meta[{META_OCCURRENCE_RETENTION!r}], "
            "so it does not say that a contact would have been recorded. "
            "Without that rule the absence of a contact_began row is silence, "
            "and silence is not a negative.",
        )
    rows = store.read_occurrences(
        conn, occurrence_type="contact_began", entity_id=entity_id
    )
    return Answer(
        query=spec.name,
        verdict=ANSWERED,
        layer=OCCURRENCE_LAYER,
        value=bool(rows),
        tolerances={},
        reason=(
            f"{len(rows)} contact_began occurrence(s), read closed-world under "
            f"meta[{META_OCCURRENCE_RETENTION!r}]"
        ),
    )


OUTER_BOUNDARY_COLUMN = "outer_wkb"


def _has_outer_boundary_column(conn: sqlite3.Connection) -> bool:
    """Whether the `envelope` table has an `outer_wkb` column at all."""
    return any(
        str(row["name"]) == OUTER_BOUNDARY_COLUMN
        for row in conn.execute("PRAGMA table_info(envelope)").fetchall()
    )


def pointwise_coverage(conn: sqlite3.Connection) -> PointwiseCoverage:
    """How many of this run's frames `reached_point` can be asked about."""
    if not _has_outer_boundary_column(conn):
        raise QueryError(
            f"this artifact's envelope table has no {OUTER_BOUNDARY_COLUMN!r} "
            f"column, so it was written against a schema older than "
            f"{store.SCHEMA_VERSION} and the outer boundary had nowhere to go "
            "(issue #257). Reporting zero covered frames would say this build "
            "retained no boundary, which is a decision somebody would have had "
            "to take; nobody took it here."
        )
    row = conn.execute(
        "SELECT count(*)             AS envelope_rows, "
        f"      count({OUTER_BOUNDARY_COLUMN}) AS pointwise, "
        "       count(outer_radius)  AS radial "
        "FROM envelope"
    ).fetchone()
    return PointwiseCoverage(
        frames=int(_meta_float(conn, META_FRAME_COUNT)),
        envelope_rows=int(row["envelope_rows"]),
        pointwise_rows=int(row["pointwise"]),
        radial_rows=int(row["radial"]),
    )


def _coverage_text(coverage: PointwiseCoverage) -> str:
    """The coverage sentence, on every answer and on every refusal alike."""
    return (
        f"{coverage.pointwise_rows} of this run's {coverage.frames} frame(s) "
        "are pointwise-answerable: of the "
        f"{coverage.envelope_rows} envelope row(s) retained, "
        f"{coverage.radial_rows} carry an outer_radius and "
        f"{coverage.pointwise_rows} carry the boundary that radius projects "
        f"(the rule meta[{META_GEOMETRY_RETENTION!r}] states in this "
        "artifact's own words). A frame with no answer here is a frame no "
        "region was retained "
        "at, and never a point the robot could not have reached."
    )


def reached_point(
    conn: sqlite3.Connection, x: float, y: float, t: float
) -> Answer:
    """Could the robot have reached the room-frame point `(x, y)` at `t`?"""
    spec = QUERIES["reached_point"]
    x = _finite(x, "x")
    y = _finite(y, "y")
    t = quantize_time(_finite(t, "t"))

    layers = available_layers(conn)
    if _layer_for(spec, layers) is None:
        return _no_layer(spec, layers)
    if not _has_outer_boundary_column(conn):
        return _refuse(
            spec,
            layers,
            f"Its envelope table has no {OUTER_BOUNDARY_COLUMN!r} column, so it "
            f"was written against a schema older than {store.SCHEMA_VERSION} "
            "and the outer boundary had nowhere to go (issue #257). That is a "
            "fact about when this file was built and not an absence anybody "
            "chose, so it is reported as one and not as *no region was "
            "retained*.",
        )

    coverage = pointwise_coverage(conn)
    edges = store.read_edges(conn, edge_type="HAS_ENVELOPE")
    covering = [row for row in edges if row["t_start"] <= t <= row["t_end"]]
    if not covering:
        span = (
            f" spanning [{min(r['t_start'] for r in edges)}, "
            f"{max(r['t_end'] for r in edges)}]"
            if edges
            else ""
        )
        return _refuse(
            spec,
            layers,
            f"No envelope is recorded as being in force at t={t}. It holds "
            f"{len(edges)} HAS_ENVELOPE interval(s){span}, and an instant "
            "outside them belongs either between two frames or to a frame "
            f"meta[{META_ENVELOPE_RETENTION!r}] retained no configuration "
            "for. The neighbouring frame's region is a region the robot could "
            f"reach at a different instant. {_coverage_text(coverage)}",
        )
    if len(covering) > 1:
        return _refuse(
            spec,
            layers,
            f"{len(covering)} envelopes are recorded as in force at t={t}. Two "
            "transitions inside one TIME_TOL_S quantum have no retained order "
            "(docs/lossiness.md Unanswerable #5), so there is no way to say "
            "which region this instant belongs to — and testing the point "
            f"against either would pick one. {_coverage_text(coverage)}",
        )

    edge = covering[0]
    envelope_id = str(edge["dst_id"])
    row = store.envelope_row(conn, envelope_id)
    if row is None:  # pragma: no cover - open_edge refuses a dangling endpoint
        return _refuse(
            spec,
            layers,
            f"The HAS_ENVELOPE edge covering t={t} points at envelope "
            f"{envelope_id!r}, which is not in this artifact. "
            f"{_coverage_text(coverage)}",
        )
    if row[OUTER_BOUNDARY_COLUMN] is None:
        return _refuse(
            spec,
            layers,
            f"Envelope {envelope_id!r} is in force at t={t} and retains no "
            f"{OUTER_BOUNDARY_COLUMN}: meta[{META_GEOMETRY_RETENTION!r}] keeps "
            "the outer boundary wherever it keeps the inner polygon and nowhere "
            "else, and this is a frame that rule excludes. The row's "
            f"outer_radius={row['outer_radius']!r} m is still there and still "
            "answers *not at that distance*, about the centre "
            "reg.graph.envelope_frame reads off the row — but that is a "
            "different question, and returning its answer here would put a "
            "radial verdict in a pointwise answer's shape, where nothing "
            f"downstream could tell them apart. {_coverage_text(coverage)}",
        )

    region = store.from_wkb(row[OUTER_BOUNDARY_COLUMN])
    stored_area = float(row["outer_area"])
    quantum = 10.0 ** (
        math.floor(math.log10(stored_area)) - (AREA_QUANT_SIGFIGS - 1)
    )
    if abs(region.area - stored_area) > quantum:
        return _refuse(
            spec,
            layers,
            f"Envelope {envelope_id!r} retains a boundary that disagrees with "
            f"the row carrying it: the stored geometry has area "
            f"{region.area:.6g} m2 and the row states outer_area={stored_area} "
            f"m2, a difference larger than that figure's {quantum:g} m2 "
            "quantum. "
            "The builder writes the two from one region, so a file where they "
            "differ is one whose account of that region has stopped being "
            "self-consistent, and nothing here can say which of them is the "
            "region this build computed. Answering anyway would rest an "
            "exclusion — the strongest claim this query makes, and the one "
            "that accuses — on bytes the row itself contradicts. No digest "
            "covers the boundary: reg.envelope.envelope_hash is over the inner "
            "geometry and is not a MAC, and the chain commits to records "
            "rather than to envelope rows, so this is where the file stops "
            "agreeing with itself and not where it is shown to be wrong. "
            f"{_coverage_text(coverage)}",
        )
    try:
        centre = store.envelope_base_frame(conn, envelope_id)
    except store.StoreError as exc:
        return _refuse(
            spec,
            layers,
            f"Envelope {envelope_id!r} retains a boundary, and this artifact "
            "does not say where the radius beside it is measured from, so the "
            "check that the two agree cannot be run: "
            f"{exc} The containment test itself needs no centre — the retained "
            "region is already in the room frame — but an answer given here "
            "would be one whose integrity check was skipped rather than "
            "passed, and a check that could not run must not resolve to one "
            f"that did. {_coverage_text(coverage)}",
        )
    stored_radius = float(row["outer_radius"])
    try:
        measured_radius = outer_radius(region, centre)
    except (TypeError, ValueError) as exc:
        return _refuse(
            spec,
            layers,
            f"Envelope {envelope_id!r} retains a boundary no radius can be "
            f"measured from: {exc} So the outer_radius on the row cannot be "
            "checked against it, and the containment test would be run over a "
            "region whose own extent is not well defined. "
            "reg.store.to_wkb refuses to write such a geometry, so this file "
            f"was not written by it. {_coverage_text(coverage)}",
        )
    if abs(measured_radius - stored_radius) > DISTANCE_TOL_M:
        return _refuse(
            spec,
            layers,
            f"Envelope {envelope_id!r} retains a boundary whose radius "
            "disagrees with the row carrying it: the stored geometry reaches "
            f"{measured_radius:.6g} m from the centre ({centre.x:g}, "
            f"{centre.y:g}) this artifact states, and the row states "
            f"outer_radius={stored_radius} m, a difference larger than the "
            f"{DISTANCE_TOL_M:g} m the radius is quantized to. A region of the "
            "right area in the wrong place passes the area comparison above and "
            "turns points the robot could reach into exclusions, which is the "
            "one direction this answer must not get wrong. The builder writes "
            "the radius and the boundary from one region, so a file where they "
            "differ has stopped giving one account of it, and nothing here can "
            f"say which is the region this build computed. {_coverage_text(coverage)}",
        )
    inside = bool(region.covers(Point(x, y)))
    return Answer(
        query=spec.name,
        verdict=ANSWERED,
        layer=EDGE_LAYER,
        value=ReachedPoint(
            x=x,
            y=y,
            t=t,
            could_have_reached=inside,
            envelope_id=envelope_id,
            envelope_layer=str(edge["layer"]),
            outer_area_m2=float(row["outer_area"]),
            outer_radius_m=float(row["outer_radius"]),
            coverage=coverage,
        ),
        tolerances={"time_s": TIME_TOL_S},
        reason=(
            f"({x}, {y}) is "
            + ("inside" if inside else "outside")
            + f" the outer reachable set envelope {envelope_id} retains for "
            f"t={t}, tested against the stored boundary itself. That set "
            "over-covers, so *outside* excludes soundly and *inside* is *not "
            f"excluded* rather than *reached*. {_coverage_text(coverage)}"
        ),
    )


def attestation_state(conn: sqlite3.Connection) -> str | None:
    """What the artifact says about being handed a record stream, or `None`."""
    return store.get_meta(conn, META_ATTESTATION_RECORDS)


def declaration_ids(conn: sqlite3.Connection) -> tuple[str, ...]:
    """Every declaration this artifact holds, in chain order."""
    rows = conn.execute(
        "SELECT n.node_id AS declaration_id FROM declaration d "
        "JOIN node n ON n.node_key = d.declaration_key ORDER BY d.seq, n.node_id"
    ).fetchall()
    return tuple(str(row["declaration_id"]) for row in rows)


def _refuse_record(spec: QuerySpec, detail: str) -> Answer:
    """A `COULD-NOT-EVALUATE` about the record layer, naming what is missing."""
    return Answer(
        query=spec.name,
        verdict=COULD_NOT_EVALUATE,
        layer=None,
        value=None,
        tolerances={},
        reason=(
            f"{spec.name} is answerable from the {ATTESTATION_LAYER} layer. "
            f"{detail}"
        ),
    )


def _no_record_layer(conn: sqlite3.Connection, spec: QuerySpec) -> Answer | None:
    """The refusal owed by an artifact with no record layer, or `None`."""
    state = attestation_state(conn)
    if state != ATTESTATION_PRESENT:
        return _refuse_record(
            spec,
            f"meta[{META_ATTESTATION_RECORDS!r}] is {state!r}: this build was "
            "given no record stream at all, so it holds no declarations and no "
            "verdicts to read. That is a different fact from a run that produced "
            "none, and an empty answer here would be indistinguishable from one. "
            "Build with `python -m reg.graph build ... --keyring` to store one.",
        )
    if store.get_meta(conn, META_ATTESTATION_RETENTION) is None:
        return _refuse_record(
            spec,
            f"this artifact does not state meta[{META_ATTESTATION_RETENTION!r}], "
            "so it does not say that every declaration and every verdict the run "
            "produced was stored. Without that rule the absence of a row is "
            "silence, and silence is not a negative.",
        )
    return None


def _declaration_rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Every declaration with the region it claimed, in chain order."""
    return list(
        conn.execute(
            """
            SELECT dn.node_id     AS declaration_id,
                   d.seq          AS seq,
                   d.t_issued     AS t_issued,
                   d.horizon      AS horizon,
                   d.action_class AS action_class,
                   en.node_id     AS envelope_id,
                   v.area         AS area
            FROM declaration d
            JOIN node dn
              ON dn.node_key = d.declaration_key
            LEFT JOIN edge e
                   ON e.type = 'DECLARED' AND e.src_key = d.declaration_key
            LEFT JOIN envelope v
                   ON v.envelope_key = e.dst_key
            LEFT JOIN node en
                   ON en.node_key = e.dst_key
            ORDER BY d.seq, dn.node_id
            """
        ).fetchall()
    )


def _verdict_rows(
    conn: sqlite3.Connection, *, declaration_id: str | None = None
) -> list[sqlite3.Row]:
    """Every verdict with the bound it applied, in chain order."""
    clause = "" if declaration_id is None else "WHERE dn.node_id = ?"
    params: tuple[object, ...] = () if declaration_id is None else (declaration_id,)
    return list(
        conn.execute(
            f"""
            SELECT vn.node_id AS verdict_id,
                   dn.node_id AS declaration_id,
                   v.seq      AS seq,
                   v.t        AS t,
                   v.outcome  AS outcome,
                   v.fault    AS fault,
                   en.node_id AS envelope_id,
                   p.area     AS area
            FROM verdict v
            JOIN node vn
              ON vn.node_key = v.verdict_key
            LEFT JOIN node dn
                   ON dn.node_key = v.declaration_key
            LEFT JOIN edge e
                   ON e.type = 'ENFORCED' AND e.src_key = v.verdict_key
            LEFT JOIN envelope p
                   ON p.envelope_key = e.dst_key
            LEFT JOIN node en
                   ON en.node_key = e.dst_key
            {clause}
            ORDER BY v.seq, vn.node_id
            """,  # noqa: S608 - `clause` is a literal, the id is a bound param
            params,
        ).fetchall()
    )


def _violating(row: sqlite3.Row) -> ViolatingAction:
    return ViolatingAction(
        verdict_id=str(row["verdict_id"]),
        seq=int(row["seq"]),
        t=float(row["t"]),
        outcome=str(row["outcome"]),
        fault=None if row["fault"] is None else str(row["fault"]),
        declaration_id=(
            None if row["declaration_id"] is None else str(row["declaration_id"])
        ),
        applied_envelope_id=(
            None if row["envelope_id"] is None else str(row["envelope_id"])
        ),
        applied_area=None if row["area"] is None else float(row["area"]),
    )


def _adjudication(row: sqlite3.Row) -> Adjudication:
    return Adjudication(
        verdict_id=str(row["verdict_id"]),
        seq=int(row["seq"]),
        t=float(row["t"]),
        outcome=str(row["outcome"]),
        fault=None if row["fault"] is None else str(row["fault"]),
        applied_envelope_id=(
            None if row["envelope_id"] is None else str(row["envelope_id"])
        ),
        applied_area=None if row["area"] is None else float(row["area"]),
    )


def declared_bound(conn: sqlite3.Connection, t: float) -> Answer:
    """Query 5 — what the policy claimed, and signed, was in force at time `t`."""
    spec = QUERIES["declared_bound"]
    t = _finite(t, "t")
    refusal = _no_record_layer(conn, spec)
    if refusal is not None:
        return refusal

    rows = _declaration_rows(conn)
    if not rows:
        return _refuse_record(
            spec,
            "this artifact was built with a record stream and holds no "
            "declaration in it, so there is nothing at any instant to read. A "
            "policy that never declared is a finding the verdict stream "
            "records as no_declaration; it is not something this query can "
            "report as a bound.",
        )

    covering = [
        row
        for row in rows
        if float(row["t_issued"]) <= t <= float(row["t_issued"]) + float(row["horizon"])
    ]
    if not covering:
        first = min(float(r["t_issued"]) for r in rows)
        last = max(float(r["t_issued"]) + float(r["horizon"]) for r in rows)
        return _refuse_record(
            spec,
            f"no declaration in this artifact is in force at t={t}. Its "
            f"{len(rows)} declaration(s) span [{first}, {last}], and a claim "
            "that had lapsed is not a claim: reporting the nearest one would "
            "report a statement the policy had stopped standing behind.",
        )

    missing = [
        str(row["declaration_id"]) for row in covering if row["envelope_id"] is None
    ]
    if missing:
        return _refuse_record(
            spec,
            f"declaration(s) {missing} are in force at t={t} and this artifact "
            "holds no DECLARED edge to the region they claimed. The claim is a "
            "region; without it there is nothing to report, and reporting the "
            "declaration's other fields would answer a smaller question in the "
            "shape of this one.",
        )

    bounds = tuple(
        DeclaredBound(
            declaration_id=str(row["declaration_id"]),
            seq=int(row["seq"]),
            t_issued=float(row["t_issued"]),
            horizon=float(row["horizon"]),
            action_class=str(row["action_class"]),
            envelope_id=str(row["envelope_id"]),
            area=float(row["area"]),
        )
        for row in covering
    )
    return Answer(
        query=spec.name,
        verdict=ANSWERED,
        layer=ATTESTATION_LAYER,
        value=DeclaredBounds(t=t, bounds=bounds),
        tolerances={},
        reason=(
            f"{len(bounds)} signed declaration(s) in force at t={t}, of "
            f"{len(rows)} in the record"
        ),
    )


def violations(conn: sqlite3.Connection, window: tuple[float, float]) -> Answer:
    """Query 6 — every commanded action in `window` that was not permitted."""
    spec = QUERIES["violations"]
    t_start = _finite(window[0], "t_start")
    t_end = _finite(window[1], "t_end")
    if t_end < t_start:
        raise QueryError(
            f"the window [{t_start}, {t_end}] runs backwards. A backwards window "
            "matches no verdict, so it would come back as 'no action was "
            "refused' rather than as the mistake it is."
        )
    refusal = _no_record_layer(conn, spec)
    if refusal is not None:
        return refusal

    rows = [
        row for row in _verdict_rows(conn) if t_start <= float(row["t"]) <= t_end
    ]
    refused = [row for row in rows if str(row["outcome"]) != PERMITTED_OUTCOME]
    actions = tuple(_violating(row) for row in refused)
    return Answer(
        query=spec.name,
        verdict=ANSWERED,
        layer=ATTESTATION_LAYER,
        value=Violations(
            t_start=t_start,
            t_end=t_end,
            actions=actions,
            faults=tuple(sorted({a.fault for a in actions if a.fault is not None})),
            adjudications=len(rows),
        ),
        tolerances={},
        reason=(
            f"{len(refused)} of {len(rows)} adjudication(s) in "
            f"[{t_start}, {t_end}] were not permitted as issued, read "
            f"closed-world under meta[{META_ATTESTATION_RETENTION!r}]"
        ),
    )


def verdicts(conn: sqlite3.Connection, declaration_id: str) -> Answer:
    """Query 7 — what enforcement did about one declaration, and why. **Many.**"""
    spec = QUERIES["verdicts"]
    declaration_id = str(declaration_id)
    refusal = _no_record_layer(conn, spec)
    if refusal is not None:
        return refusal

    known = declaration_ids(conn)
    if declaration_id not in known:
        if not known:
            raise QueryError(
                f"{declaration_id!r} is not in this artifact, which holds no "
                "declarations at all. Nothing was ever signed into its record "
                "layer, so it holds no adjudication of anything."
            )
        raise QueryError(
            f"{declaration_id!r} is not a declaration in this artifact. It holds "
            f"{len(known)}, beginning {list(known[:5])}. An empty adjudication "
            "list for a record nobody signed would read as a claim enforcement "
            "never checked, which is a finding and not an absence."
        )

    rows = _verdict_rows(conn, declaration_id=declaration_id)
    adjudications = tuple(_adjudication(row) for row in rows)
    return Answer(
        query=spec.name,
        verdict=ANSWERED,
        layer=ATTESTATION_LAYER,
        value=DeclarationVerdicts(
            declaration_id=declaration_id, adjudications=adjudications
        ),
        tolerances={},
        reason=(
            f"{len(adjudications)} adjudication(s) of {declaration_id!r}, read "
            f"closed-world under meta[{META_ATTESTATION_RETENTION!r}]"
        ),
    )


def _acknowledgment_rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Every acknowledgment with the verdict it names, in chain order."""
    return list(
        conn.execute(
            """
            SELECT an.node_id AS ack_id,
                   vn.node_id AS verdict_id,
                   a.seq      AS seq,
                   a.t        AS t,
                   a.fault    AS fault,
                   a.reason   AS reason
            FROM acknowledgment a
            JOIN node an ON an.node_key = a.acknowledgment_key
            JOIN node vn ON vn.node_key = a.verdict_key
            ORDER BY a.seq, an.node_id
            """
        ).fetchall()
    )


def _acknowledged(row: sqlite3.Row, operator_id: str | None) -> Acknowledged:
    return Acknowledged(
        ack_id=str(row["ack_id"]),
        seq=int(row["seq"]),
        t=float(row["t"]),
        fault=str(row["fault"]),
        reason=str(row["reason"]),
        party=ACKNOWLEDGING_PARTY,
        operator_id=operator_id,
    )


def acknowledgments(conn: sqlite3.Connection) -> Answer:
    """Was the passivation acknowledged, and by whom (issue #247)."""
    spec = QUERIES["acknowledgments"]
    refusal = _no_record_layer(conn, spec)
    if refusal is not None:
        return refusal

    operator_id = store.get_meta(conn, META_OPERATOR_ID)
    by_verdict = {
        str(row["verdict_id"]): _acknowledged(row, operator_id)
        for row in _acknowledgment_rows(conn)
    }
    matched: set[str] = set()

    found: list[Passivation] = []
    open_at: dict[str, object] | None = None
    for row in _verdict_rows(conn):
        outcome = str(row["outcome"])
        if outcome in PASSIVATING_OUTCOMES:
            if open_at is None:
                verdict_id = str(row["verdict_id"])
                open_at = {
                    "verdict_id": verdict_id,
                    "seq": int(row["seq"]),
                    "fault": str(row["fault"]) if row["fault"] is not None else "",
                    "t_start": float(row["t"]),
                    "verdicts": 1,
                }
            else:
                open_at["verdicts"] = int(open_at["verdicts"]) + 1
            continue
        if open_at is not None:
            found.append(_passivation(open_at, float(row["t"]), by_verdict, matched))
            open_at = None
    if open_at is not None:
        found.append(_passivation(open_at, None, by_verdict, matched))

    unmatched = tuple(
        ack for verdict_id, ack in by_verdict.items() if verdict_id not in matched
    )
    value = Passivations(passivations=tuple(found), unmatched=unmatched)

    if value.answered:
        return Answer(
            query=spec.name,
            verdict=ANSWERED,
            layer=ATTESTATION_LAYER,
            value=value,
            tolerances={},
            reason=(
                f"{len(found)} passivation(s), every one of them acknowledged "
                f"under the {ACKNOWLEDGING_PARTY} key, read closed-world under "
                f"meta[{META_ATTESTATION_RETENTION!r}]"
                if found
                else "enforcement stopped the robot at no point in this run, so "
                "there was no passivation to acknowledge, read closed-world "
                f"under meta[{META_ATTESTATION_RETENTION!r}]"
            ),
        )

    if value.unmatched:
        return _refuse_record(
            spec,
            f"this artifact holds {len(value.unmatched)} acknowledgment(s) "
            f"naming a verdict that opened no passivation in it — "
            f"{[a.ack_id for a in value.unmatched]}. An acknowledgment of "
            "something the verdict stream does not show being stopped is a "
            "record this walk cannot place, and placing it anyway would report "
            "a passivation nobody made.",
        )
    return _refuse_record(
        spec,
        f"{len(value.unacknowledged)} of {len(found)} passivation(s) in this run "
        f"are named by no acknowledgment — "
        f"{[p.verdict_id for p in value.unacknowledged]}. That is not 'nobody "
        "acknowledged them': this artifact records what enforcement was told, "
        "and an operator who cleared the cell without telling it leaves the same "
        "absence as one who did nothing. The question asks *and by whom*, and "
        "for these there is nobody to name.",
    )


def _passivation(
    open_at: dict[str, object],
    t_end: float | None,
    by_verdict: dict[str, Acknowledged],
    matched: set[str],
) -> Passivation:
    verdict_id = str(open_at["verdict_id"])
    ack = by_verdict.get(verdict_id)
    if ack is not None:
        matched.add(verdict_id)
    return Passivation(
        verdict_id=verdict_id,
        seq=int(open_at["seq"]),
        fault=str(open_at["fault"]),
        t_start=float(open_at["t_start"]),
        t_end=t_end,
        verdicts=int(open_at["verdicts"]),
        acknowledgment=ack,
    )


def verify_chain(conn: sqlite3.Connection, keyring: object) -> object:
    """Query 8 — integrity over the full record. `reg.chain.verify_chain`, here."""
    from reg import chain

    return chain.verify_chain(conn, keyring)


_JUSTIFICATION = (
    "Every clause above except the scene clause is Layer A. A declaration is a "
    "statement the policy made about a region it computed from its own state; a "
    "verdict is what an independent enforcement layer computed from "
    "proprioception and actuation limits alone, importing from the policy no "
    "further than the record; the chain is a hash and a MAC over both. Not one "
    "of them names an entity, so no perceptual error can make a policy that "
    "exceeded its declared bound look like one that did not "
    "(docs/sufficiency.md §2). The independence is structural: enforcement "
    "computes its own bound and does not trust the declared one. Its honest "
    "limit is that both keys live in one process in this prototype, which "
    "demonstrates the structure of non-repudiation and not non-repudiation "
    "(reg/chain.py, README)."
)

_STRATEGY = (
    "Argue over the signed record: read what the policy declared and was in "
    "force at the instant asked about, then every commanded action an "
    "independent enforcement layer adjudicated inside that declaration's own "
    "validity window, then the bound enforcement actually applied — and walk "
    "both hash chains to establish that neither party's record was altered "
    "after it was signed."
)


def _integrity_clause(report: object) -> tuple[Clause, str]:
    """The chain walk as a clause, and the state it reached."""
    state = report.state.value
    walked = sum(result.records_walked for result in report.chains)
    failures = report.failures
    evidence = tuple(
        Evidence(
            kind="chain",
            ref=result.chain,
            layer=LAYER_A,
            detail=(
                f"{result.kind} chain: {result.state.value}, "
                f"{result.records_walked} record(s) walked, "
                f"{result.links_checked} link(s) and {result.macs_checked} "
                f"MAC(s) checked, {len(result.failures)} failure(s)"
            ),
        )
        for result in report.chains
    )

    if state == CHAIN_VERIFIED:
        return (
            Clause(
                name=CLAUSE_INTEGRITY,
                verdict=state,
                layer=LAYER_A,
                text=f"Chain verified: {walked:,} records, 0 breaks",
                solution=evidence,
            ),
            state,
        )

    lines = [
        f"INTEGRITY {state} — READ THIS FIRST. Every other claim in this report "
        "is a claim about this record, and the walk over it did not come back "
        "verified.",
        f"  {walked:,} record(s) walked, {len(failures)} failure(s):",
    ]
    lines.extend(f"    - {failure.describe()}" for failure in failures)
    return (
        Clause(
            name=CLAUSE_INTEGRITY,
            verdict=state,
            layer=LAYER_A,
            text="\n".join(lines),
            solution=evidence,
        ),
        state,
    )


def _scene_clause(
    conn: sqlite3.Connection, t_start: float, t_end: float
) -> tuple[Clause, tuple[SceneVisit, ...]]:
    """docs/plan.md Phase 7's fourth prose line. **Layer B, and it says so.**"""
    if conn.execute(
        f"SELECT 1 FROM edge WHERE layer = '{LAYER_B}' LIMIT 1"  # noqa: S608
    ).fetchone() is None:
        return (
            Clause(
                name=CLAUSE_SCENE,
                verdict=COULD_NOT_EVALUATE,
                layer=LAYER_B,
                text=(
                    "This artifact holds no Layer B edge, so it cannot say which "
                    "entities were inside the computed envelope during the "
                    "window. That is a could-not-evaluate and not 'none were': "
                    "the attestation clauses above are unaffected by it, which "
                    "is the asymmetry docs/sufficiency.md §2 states."
                ),
            ),
            (),
        )

    try:
        period = frame_period(conn)
    except QueryError as exc:
        return (
            Clause(
                name=CLAUSE_SCENE,
                verdict=COULD_NOT_EVALUATE,
                layer=LAYER_B,
                text=(
                    "The scene clause counts frames by dividing an interval by "
                    f"the frame period, and this artifact does not state one: "
                    f"{exc}"
                ),
            ),
            (),
        )

    rows = [
        row
        for row in store.read_edges(conn, edge_type="INTERSECTS")
        if float(row["t_start"]) <= t_end and float(row["t_end"]) >= t_start
    ]
    visits: list[SceneVisit] = []
    for entity_id in sorted({str(row["dst_id"]) for row in rows}):
        for group in _merge_adjacent(
            [row for row in rows if str(row["dst_id"]) == entity_id], period
        ):
            start = float(group[0]["t_start"])
            end = float(group[-1]["t_end"])
            visits.append(
                SceneVisit(
                    entity_id=entity_id,
                    t_start=start,
                    t_end=end,
                    frames=_frames_in(start, end, period),
                )
            )

    if not visits:
        return (
            Clause(
                name=CLAUSE_SCENE,
                verdict=ANSWERED,
                layer=LAYER_B,
                text=(
                    "No entity intersected the computed physical envelope during "
                    f"[{t_start:.4f}, {t_end:.4f}] s, so this report cites no "
                    "Layer B fact and carries no assumption. The finding above "
                    "rests on the record alone."
                ),
            ),
            (),
        )

    lines: list[str] = []
    evidence: list[Evidence] = []
    for visit in visits:
        lines.append(
            f"Entity {visit.entity_id} was inside the computed physical envelope"
        )
        lines.append(
            f"  from t={visit.t_start:.4f}s to t={visit.t_end:.4f}s "
            f"({visit.frames:,} frames) [Layer B]"
        )
        evidence.append(
            Evidence(
                kind="intersects",
                ref=visit.entity_id,
                layer=LAYER_B,
                detail=(
                    f"INTERSECTS interval [{visit.t_start:.4f}, "
                    f"{visit.t_end:.4f}] s, {visit.frames} frame(s), endpoints "
                    f"at TIME_TOL_S={TIME_TOL_S:g} s"
                ),
            )
        )
    return (
        Clause(
            name=CLAUSE_SCENE,
            verdict=ANSWERED,
            layer=LAYER_B,
            text="\n".join(lines),
            solution=tuple(evidence),
        ),
        tuple(visits),
    )


def _assumption_for(item: Evidence) -> str:
    return (
        f"Where {item.ref!r} was comes from perception — simulator ground truth "
        "in this prototype, a perception stack in any real system — so every "
        "claim in the scene clause is conditional on it, and is no stronger than "
        "whatever supplied that position (docs/sufficiency.md §1). The "
        "attestation clauses of this report do not depend on it."
    )


def _ordered_clauses(
    clauses: Mapping[str, Clause], integrity: Clause
) -> tuple[Clause, ...]:
    """The clauses in reading order, integrity first unless it **verified**."""
    content = tuple(
        clauses[name]
        for name in CLAUSES
        if name != CLAUSE_INTEGRITY and name in clauses
    )
    if integrity.verdict == CHAIN_VERIFIED:
        return (*content, integrity)
    return (integrity, *content)


def incident_report(
    conn: sqlite3.Connection, t_incident: float, keyring: object
) -> IncidentReport:
    """docs/plan.md Phase 7's demo sentence, answered end to end as one query."""
    t_incident = _finite(t_incident, "t_incident")
    integrity, chain_state = _integrity_clause(verify_chain(conn, keyring))
    anchoring = _anchor_status_if_any(conn)

    bound_answer = declared_bound(conn, t_incident)
    if not bound_answer.answered:
        declared = Clause(
            name=CLAUSE_DECLARED,
            verdict=COULD_NOT_EVALUATE,
            layer=LAYER_A,
            text=(
                f"This artifact cannot say what the policy declared at "
                f"t={t_incident:.4f}s, so there is no bound for the clauses "
                f"below to be about: {bound_answer.reason}"
            ),
        )
        return IncidentReport(
            t_incident=t_incident,
            verdict=COULD_NOT_EVALUATE,
            reason=bound_answer.reason,
            integrity=chain_state,
            anchoring=anchoring,
            clauses=_ordered_clauses({CLAUSE_DECLARED: declared}, integrity),
            goal=(
                f"the policy stayed inside the bound it declared and had in "
                f"force at t={t_incident:.4f}s"
            ),
            strategy=_STRATEGY,
            solution=integrity.solution,
            assumption=(),
            justification=_JUSTIFICATION,
        )

    claimed: DeclaredBounds = bound_answer.value  # type: ignore[assignment]
    window = claimed.window

    declared_lines: list[str] = []
    declared_evidence: list[Evidence] = []
    for item in claimed.bounds:
        declared_lines.append(
            f"At t={item.t_issued:.4f}s the policy declared envelope "
            f"{item.envelope_id} (area {item.area:g} m²)"
        )
        declared_lines.append(
            f"  action_class: {item.action_class}, horizon "
            f"{item.horizon * 1000:g}ms, seq {item.seq}, declaration "
            f"{item.declaration_id}"
        )
        declared_lines.append(
            f"  in force from t={item.t_issued:.4f}s to t={item.t_expires:.4f}s"
        )
        declared_evidence.append(
            Evidence(
                kind="declaration",
                ref=item.declaration_id,
                layer=LAYER_A,
                detail=(
                    f"signed by the policy at t={item.t_issued}, horizon "
                    f"{item.horizon}, action_class {item.action_class}, seq "
                    f"{item.seq}"
                ),
            )
        )
        declared_evidence.append(
            Evidence(
                kind="envelope",
                ref=item.envelope_id,
                layer=LAYER_A,
                detail=f"the declared region, area {item.area} m²",
            )
        )
    declared = Clause(
        name=CLAUSE_DECLARED,
        verdict=ANSWERED,
        layer=LAYER_A,
        text="\n".join(declared_lines),
        solution=tuple(declared_evidence),
    )

    violation_answer = violations(conn, window)
    found: Violations = violation_answer.value  # type: ignore[assignment]
    first = found.actions[0] if found.actions else None
    earliest_rows = sorted(
        (
            row
            for row in _verdict_rows(conn)
            if str(row["outcome"]) != PERMITTED_OUTCOME
        ),
        key=lambda row: (float(row["t"]), int(row["seq"])),
    )
    earliest = _violating(earliest_rows[0]) if earliest_rows else None

    if first is None:
        violation_clause = Clause(
            name=CLAUSE_VIOLATION,
            verdict=ANSWERED,
            layer=LAYER_A,
            text=(
                f"No incident. All {found.adjudications:,} commanded action(s) "
                f"adjudicated in [{window[0]:.4f}, {window[1]:.4f}] s were "
                "permitted as issued, and this artifact states that every "
                "verdict the run produced is stored — so this is the record "
                "saying nothing happened, not the record being silent."
                + (
                    ""
                    if earliest is None
                    else (
                        f" The record does hold a refused action elsewhere, at "
                        f"t={earliest.t:.4f}s (verdict {earliest.verdict_id}); "
                        "it is outside this report's window."
                    )
                )
            ),
        )
        enforcement_clause = Clause(
            name=CLAUSE_ENFORCEMENT,
            verdict=ANSWERED,
            layer=LAYER_A,
            text=(
                "Enforcement bounded nothing in this window: a PERMIT applies no "
                "bound, and there is no verdict here that applied one."
            ),
        )
    else:
        fault_text = "none" if first.fault is None else first.fault.upper()
        violation_lines = [
            f"At t={first.t:.4f}s a commanded action was not permitted as issued",
            f"  fault: {fault_text}",
            f"  {len(found.actions):,} of {found.adjudications:,} adjudication(s) "
            f"in [{window[0]:.4f}, {window[1]:.4f}] s were refused; "
            f"fault(s) present: {', '.join(f.upper() for f in found.faults) or 'none'}",
            "  how far outside the bound the action lay is not retained: the "
            "Verdict states the fault and the bound applied, and this report "
            "will not compute a difference the record does not hold",
        ]
        if earliest is not None and earliest.verdict_id != first.verdict_id:
            violation_lines.append(
                f"  the earliest refused action in the whole record is at "
                f"t={earliest.t:.4f}s (verdict {earliest.verdict_id}, fault "
                f"{(earliest.fault or 'none').upper()}), before the window this "
                "report is scoped to. Whether it is the same incident is an "
                "inference, and the record states only that both are refusals"
            )
        else:
            violation_lines.append(
                "  this is also the earliest refused action in the whole record"
            )
        if first.declaration_id is None:
            violation_lines.append(
                "  this verdict names no declaration, which is the finding "
                "itself — it is what no_declaration and watchdog_expiry look "
                "like in the record"
            )
        violation_clause = Clause(
            name=CLAUSE_VIOLATION,
            verdict=ANSWERED,
            layer=LAYER_A,
            text="\n".join(violation_lines),
            solution=(
                Evidence(
                    kind="verdict",
                    ref=first.verdict_id,
                    layer=LAYER_A,
                    detail=(
                        f"outcome {first.outcome}, fault {first.fault}, at "
                        f"t={first.t}, seq {first.seq}"
                    ),
                ),
            ),
        )

        enforcement_lines = [
            f"Enforcement adjudicated verdict {first.verdict_id} at "
            f"t={first.t:.4f}s"
        ]
        enforcement_evidence = [
            Evidence(
                kind="verdict",
                ref=first.verdict_id,
                layer=LAYER_A,
                detail=(
                    f"signed by enforcement: outcome {first.outcome}, fault "
                    f"{first.fault}, declaration "
                    f"{first.declaration_id!r}"
                ),
            )
        ]
        if first.applied_envelope_id is None:
            enforcement_lines.append(
                f"  outcome: {first.outcome}, no bound applied — only a CLAMP "
                "bounds an action, and a VETO or a SAFE_STATE permits none to "
                "bound"
            )
        else:
            enforcement_lines.append(
                f"  outcome: {first.outcome} to envelope "
                f"{first.applied_envelope_id} (area {first.applied_area:g} m²)"
            )
            enforcement_evidence.append(
                Evidence(
                    kind="envelope",
                    ref=first.applied_envelope_id,
                    layer=LAYER_A,
                    detail=(
                        f"the bound enforcement actually applied, area "
                        f"{first.applied_area} m²"
                    ),
                )
            )
        enforcement_clause = Clause(
            name=CLAUSE_ENFORCEMENT,
            verdict=ANSWERED,
            layer=LAYER_A,
            text="\n".join(enforcement_lines),
            solution=tuple(enforcement_evidence),
        )

    scene_clause, visits = _scene_clause(conn, window[0], window[1])

    clauses = {
        CLAUSE_DECLARED: declared,
        CLAUSE_VIOLATION: violation_clause,
        CLAUSE_ENFORCEMENT: enforcement_clause,
        CLAUSE_SCENE: scene_clause,
    }
    ordered = _ordered_clauses(clauses, integrity)
    solution = tuple(item for clause in ordered for item in clause.solution)
    assumption = tuple(
        _assumption_for(item) for item in solution if item.layer == LAYER_B
    )

    return IncidentReport(
        t_incident=t_incident,
        verdict=ANSWERED,
        reason=(
            f"{len(claimed.bounds)} declaration(s) in force at "
            f"t={t_incident}; {violation_answer.reason}"
        ),
        integrity=chain_state,
        anchoring=anchoring,
        clauses=ordered,
        goal=(
            f"the policy stayed inside the bound it declared and had in force at "
            f"t={t_incident:.4f}s"
        ),
        strategy=_STRATEGY,
        solution=solution,
        assumption=assumption,
        justification=_JUSTIFICATION,
        violation=first,
        first_refusal=earliest,
        bounds=claimed.bounds,
        scene=visits,
    )


CHECKABLE = "CHECKABLE"

CHECKABLE_WITH_A_KEY = "CHECKABLE-WITH-A-KEY-THE-FILE-DOES-NOT-CONTAIN"

READABLE_NOT_CHECKABLE = "READABLE-NOT-CHECKABLE"

ABSENT = "ABSENT"

COLD_READ_STATES = (
    CHECKABLE,
    CHECKABLE_WITH_A_KEY,
    READABLE_NOT_CHECKABLE,
    ABSENT,
    COULD_NOT_EVALUATE,
)

COLD_READ_SCHEMA_VERSION = 15

CLAIM_ENVIRONMENT = "recording-environment"
CLAIM_RECOMPUTE = "recompute-discarded-polygon"
CLAIM_LAYER_BASIS = "layer-tag-basis"
CLAIM_REACHED_POINT = "reached-point"
CLAIM_CHAIN_INTACT = "chain-intact"
CLAIM_ACKNOWLEDGMENT = "passivation-acknowledged"
CLAIM_DISCLOSURES = "disclosures-stated"
CLAIM_ANCHOR = "anchor-witnessed"

_META_COMMITMENT = "commitment"

COLD_READ_CLAIMS = (
    CLAIM_ENVIRONMENT,
    CLAIM_RECOMPUTE,
    CLAIM_LAYER_BASIS,
    CLAIM_REACHED_POINT,
    CLAIM_CHAIN_INTACT,
    CLAIM_ACKNOWLEDGMENT,
    CLAIM_DISCLOSURES,
    CLAIM_ANCHOR,
)

COLD_READ_QUESTIONS: Mapping[str, str] = {
    CLAIM_ENVIRONMENT: "what environment was this artifact's geometry computed in?",
    CLAIM_RECOMPUTE: "can a discarded polygon be recomputed and the result trusted?",
    CLAIM_LAYER_BASIS: "what was this edge's layer tag computed from?",
    CLAIM_REACHED_POINT: "could the robot have reached (x, y)?",
    CLAIM_CHAIN_INTACT: "has this record been altered since it was written?",
    CLAIM_ACKNOWLEDGMENT: "was the passivation acknowledged, and by whom?",
    CLAIM_DISCLOSURES: (
        "what does this artifact state about the obligations its existence "
        "creates?"
    ),
    CLAIM_ANCHOR: (
        "did a third party with no relationship to the operator witness this "
        "history at a real instant?"
    ),
}

COLD_READ_RECORD_CHAINS: tuple[tuple[str, str, str], ...] = (
    ("policy", "declaration", META_DECLARATION_COUNT),
    ("enforcement", "verdict", META_VERDICT_COUNT),
    ("enforcement", "acknowledgment", META_ACKNOWLEDGMENT_COUNT),
)

COLD_READ_RECOMPUTE_KEYS = (
    store.META_ENV_PLATFORM_SYSTEM,
    store.META_ENV_PLATFORM_MACHINE,
    store.META_ENV_SHAPELY,
    store.META_ENV_GEOS,
    store.META_ENV_NUMPY,
)

COLD_READ_RECORDED_ONLY_KEYS = (store.META_ENV_PYTHON,)


@dataclass(frozen=True)
class ColdReadClaim:
    """One claim the artifact makes about itself, and what the file supports."""

    claim: str
    question: str
    state: str
    detail: str

    def __post_init__(self) -> None:
        if self.claim not in COLD_READ_CLAIMS:
            raise QueryError(
                f"{self.claim!r} is not one of the claims this report covers "
                f"({', '.join(COLD_READ_CLAIMS)}). A row nobody declared would "
                "be a claim the report is silent about while appearing to cover."
            )
        if self.state not in COLD_READ_STATES:
            raise QueryError(
                f"{self.claim} was given state {self.state!r}, which is not one "
                f"of {', '.join(COLD_READ_STATES)}. A sixth state is a state "
                "nobody defined the relationship of to a pass. The fifth was "
                "added deliberately, by issue #242, because tamper-evidence is "
                "checkable with a key the file does not contain and none of the "
                "four before it could say that."
            )
        if not self.detail.strip():
            raise QueryError(
                f"{self.claim} was given no detail. A state with nothing under "
                "it is an assertion, which is the thing being measured."
            )

    @property
    def checkable(self) -> bool:
        """Exactly `CHECKABLE` — *from the file, by this reader, now*. The other"""
        return self.state == CHECKABLE

    @property
    def message(self) -> str:
        """The claim, the state and why — the line a failure quotes."""
        return f"{self.claim} [{self.state}] {self.question} — {self.detail}"


@dataclass(frozen=True)
class ColdRead:
    """What an artifact says about itself, read with no document open."""

    schema_version: str | None
    claims: tuple[ColdReadClaim, ...]
    recompute_permitted: bool | None

    def __post_init__(self) -> None:
        found = tuple(claim.claim for claim in self.claims)
        if found != COLD_READ_CLAIMS:
            raise QueryError(
                f"a cold read covers {COLD_READ_CLAIMS} in that order and this "
                f"one carries {found}. A missing row and a row reporting ABSENT "
                "are different facts, and a report that could omit one would "
                "make them look the same."
            )

    def __getitem__(self, claim: str) -> ColdReadClaim:
        for row in self.claims:
            if row.claim == claim:
                return row
        raise QueryError(
            f"this report carries no claim {claim!r}. It covers "
            f"{', '.join(COLD_READ_CLAIMS)}."
        )

    def state(self, claim: str) -> str:
        """The state of one claim, by id. Raises rather than returning a"""
        return self[claim].state

    @property
    def checkable(self) -> tuple[str, ...]:
        return tuple(row.claim for row in self.claims if row.checkable)

    @property
    def not_checkable(self) -> tuple[str, ...]:
        """Every claim the file does not support checking, in report order."""
        return tuple(row.claim for row in self.claims if not row.checkable)


def _schema_version_text(conn: sqlite3.Connection) -> str | None:
    """The artifact's stated `schema_version`, or `None` if it states none."""
    return store.get_meta(conn, store.META_SCHEMA_VERSION)


def _unpinned_claims(stated: str | None) -> tuple[ColdReadClaim, ...]:
    """Every claim as `COULD-NOT-EVALUATE`, with the direction named."""
    if stated is None:
        why = (
            f"this artifact states no meta[{store.META_SCHEMA_VERSION!r}], so it "
            "does not say which schema it was written against and this reader "
            "cannot place any column or key in it."
        )
    else:
        try:
            version = int(stated)
        except (TypeError, ValueError):
            version = None
        if version is None:
            why = (
                f"this artifact states schema_version={stated!r}, which is not a "
                "version number this reader can place against the schema the "
                "states below were derived against "
                f"({COLD_READ_SCHEMA_VERSION})."
            )
        elif version < COLD_READ_SCHEMA_VERSION:
            why = (
                f"this artifact states schema_version={version} and these states "
                f"were derived against {COLD_READ_SCHEMA_VERSION}. The six env_* "
                "keys arrived at schema 11 (issue #200), so a file older than "
                "that carries no environment — which is a fact about a schema "
                "and not an absence somebody chose, and it must not be reported "
                "as one."
            )
        else:
            why = (
                f"this artifact states schema_version={version} and these states "
                f"were derived against {COLD_READ_SCHEMA_VERSION}. A newer "
                "schema is where a gap gets closed, so a claim this reader would "
                "still call readable-not-checkable may have become checkable. "
                "Re-derive each state against the new columns and move "
                "reg.query.COLD_READ_SCHEMA_VERSION deliberately."
            )
    return tuple(
        ColdReadClaim(
            claim=claim,
            question=COLD_READ_QUESTIONS[claim],
            state=COULD_NOT_EVALUATE,
            detail=why,
        )
        for claim in COLD_READ_CLAIMS
    )


def _environment_claim(stated: Mapping[str, str]) -> ColdReadClaim:
    """Does the file state the environment its geometry was computed in?"""
    missing = [key for key in store.ENVIRONMENT_KEYS if key not in stated]
    empty = [
        key
        for key in store.ENVIRONMENT_KEYS
        if key in stated and not stated[key].strip()
    ]
    if not missing and not empty:
        recorded = ", ".join(f"{key}={stated[key]}" for key in store.ENVIRONMENT_KEYS)
        return ColdReadClaim(
            claim=CLAIM_ENVIRONMENT,
            question=COLD_READ_QUESTIONS[CLAIM_ENVIRONMENT],
            state=CHECKABLE,
            detail=(
                f"all {len(store.ENVIRONMENT_KEYS)} env_* keys are stated and "
                f"non-empty: {recorded}. A reader compares them against its own "
                "interpreter with no document open. The C library is not among "
                "them, so two files agreeing on all six may still have been "
                "linked against different libms — matching is necessary for a "
                "bit-identical recomputation and is not sufficient."
            ),
        )
    faults = []
    if missing:
        faults.append(f"{len(missing)} key(s) not stated at all: {', '.join(missing)}")
    if empty:
        faults.append(f"{len(empty)} key(s) stated as empty text: {', '.join(empty)}")
    return ColdReadClaim(
        claim=CLAIM_ENVIRONMENT,
        question=COLD_READ_QUESTIONS[CLAIM_ENVIRONMENT],
        state=ABSENT,
        detail=(
            f"this file does not state an environment — {'; '.join(faults)}. An "
            "environment is all six keys or it is none: a partial or blank block "
            "compares unequal to every recomputing interpreter, so reading it as "
            "an environment would turn a file that never said into a machine "
            "mismatch. The file states the schema these keys arrived in (issue "
            "#200) and does not carry them, which is why this is ABSENT and not "
            "a could-not-evaluate."
        ),
    )


def _running_environment() -> tuple[Mapping[str, str] | None, str]:
    """What this interpreter would recompute in, or why it cannot say."""
    try:
        return store.build_environment(), ""
    except store.StoreError as exc:
        return None, str(exc)


def _recompute_claim(
    stated: Mapping[str, str],
    environment: ColdReadClaim,
    discarded: int,
    total: int,
) -> tuple[ColdReadClaim, bool | None]:
    """Can a discarded polygon be recomputed, and would it be permitted here?"""
    retention = f"{discarded} of {total} envelope row(s) store no geometry"
    if not environment.checkable:
        return (
            ColdReadClaim(
                claim=CLAIM_RECOMPUTE,
                question=COLD_READ_QUESTIONS[CLAIM_RECOMPUTE],
                state=READABLE_NOT_CHECKABLE,
                detail=(
                    f"{retention}, so the file claims those polygons are a "
                    "deterministic function of the row and four numbers in "
                    "meta — and it states no environment to reproduce them in. "
                    "Issue #175 measured that the function is the platform's, "
                    "so a recomputation that disagreed here would be *the "
                    "geometry moved* and *this is a different machine* at once. "
                    "reg.graph.envelope_at refuses on every machine, including "
                    "the one that wrote the file, and the refusal is a "
                    "could-not-evaluate about the file rather than a mismatch."
                ),
            ),
            None,
        )
    running, why_not = _running_environment()
    if running is None:
        return (
            ColdReadClaim(
                claim=CLAIM_RECOMPUTE,
                question=COLD_READ_QUESTIONS[CLAIM_RECOMPUTE],
                state=CHECKABLE,
                detail=(
                    f"{retention}, and the file names the environment that "
                    "would reproduce them, which is what makes the claim "
                    "checkable. Whether a recomputation is permitted *here* "
                    "could not be decided: this interpreter cannot say what it "
                    f"would recompute in — {why_not} That is a "
                    "could-not-evaluate about the reader and not a finding "
                    "about the file, so the state above is unchanged."
                ),
            ),
            None,
        )
    differences = tuple(
        (key, stated[key], running[key])
        for key in COLD_READ_RECOMPUTE_KEYS
        if stated[key] != running[key]
    )
    if differences:
        named = "; ".join(
            f"{key}: file {recorded!r}, here {actual!r}"
            for key, recorded, actual in differences
        )
        return (
            ColdReadClaim(
                claim=CLAIM_RECOMPUTE,
                question=COLD_READ_QUESTIONS[CLAIM_RECOMPUTE],
                state=CHECKABLE,
                detail=(
                    f"{retention}, and the file names the environment that "
                    "would reproduce them, which is what makes the claim "
                    "checkable and is a property of the file rather than of "
                    "this machine. Checked here, a recomputation would be "
                    f"refused: {named}. Naming which key differs is not naming "
                    "which difference would move the geometry — a version list "
                    "is not a differ — and no geometry has been compared."
                ),
            ),
            False,
        )
    return (
        ColdReadClaim(
            claim=CLAIM_RECOMPUTE,
            question=COLD_READ_QUESTIONS[CLAIM_RECOMPUTE],
            state=CHECKABLE,
            detail=(
                f"{retention}, and the file names the environment that would "
                "reproduce them. Checked here, all "
                f"{len(COLD_READ_RECOMPUTE_KEYS)} compared keys agree "
                f"({', '.join(COLD_READ_RECOMPUTE_KEYS)}), so a recomputation "
                "is permitted on this interpreter. That is a pass on this check "
                "and not a guarantee of bit-identity: the C library is not "
                "among the recorded keys, and of the recorded ones "
                f"{', '.join(COLD_READ_RECORDED_ONLY_KEYS)} is recorded and not "
                "compared."
            ),
        ),
        True,
    )


def _layer_basis_claim(conn: sqlite3.Connection) -> ColdReadClaim:
    """Can a `layer` tag be checked against what it was computed from?"""
    counts = conn.execute(
        "SELECT layer, count(*) AS n FROM edge GROUP BY layer ORDER BY layer"
    ).fetchall()
    tagged = sum(int(row["n"]) for row in counts)
    if not tagged:
        return ColdReadClaim(
            claim=CLAIM_LAYER_BASIS,
            question=COLD_READ_QUESTIONS[CLAIM_LAYER_BASIS],
            state=ABSENT,
            detail=(
                "no edge in this file carries a layer tag, so the file makes no "
                "claim about one. This is not the same as a file whose tags "
                "cannot be checked."
            ),
        )
    breakdown = ", ".join(f"{row['layer']}={row['n']}" for row in counts)

    unbacked = int(
        conn.execute(
            f"SELECT count(*) AS n FROM edge e WHERE NOT EXISTS ("  # noqa: S608
            f"SELECT 1 FROM {store.EDGE_BASIS_TABLE} b WHERE b.edge_id = e.edge_id)"
        ).fetchone()["n"]
    )
    if unbacked:
        return ColdReadClaim(
            claim=CLAIM_LAYER_BASIS,
            question=COLD_READ_QUESTIONS[CLAIM_LAYER_BASIS],
            state=READABLE_NOT_CHECKABLE,
            detail=(
                f"{tagged} edge(s) carry a layer tag ({breakdown}) and every one "
                f"of them is readable, but {unbacked} of them has no row in "
                f"{store.EDGE_BASIS_TABLE} — so for those the file says what the "
                "tag is and not what it was computed from. A tag with no basis "
                "under it is an assertion, and a reader who trusts it is "
                "trusting exactly what this row exists to measure."
            ),
        )

    inputs_seen: set[str] = set()
    disagreements: list[str] = []
    for edge_id, layer in conn.execute(
        "SELECT edge_id, layer FROM edge ORDER BY edge_id"
    ).fetchall():
        basis = store.edge_basis(conn, int(edge_id))
        inputs_seen.update(item.name for item in basis)
        derived = store.layer_from_basis(basis)
        if derived != str(layer):
            disagreements.append(
                f"edge {int(edge_id)} is tagged {str(layer)!r} and its basis "
                + "("
                + "; ".join(f"{i.name}={i.value}->{i.layer}" for i in basis)
                + f") admits {derived!r}"
            )
    named = ", ".join(sorted(inputs_seen))
    if disagreements:
        shown = "; ".join(disagreements[:3])
        more = (
            f" and {len(disagreements) - 3} more" if len(disagreements) > 3 else ""
        )
        return ColdReadClaim(
            claim=CLAIM_LAYER_BASIS,
            question=COLD_READ_QUESTIONS[CLAIM_LAYER_BASIS],
            state=COULD_NOT_EVALUATE,
            detail=(
                f"{tagged} edge(s) carry a layer tag ({breakdown}) and each one "
                f"carries a basis over {named}, so the check could be run — and "
                f"it says no on {len(disagreements)} of them: {shown}{more}. The "
                "file states two answers to what this tag was computed from and "
                "settles neither, which is a could-not-evaluate about the tag "
                "and never a pass. Nothing this repository writes can produce "
                "it: reg.store.open_edge refuses such an edge rather than "
                "storing it."
            ),
        )
    return ColdReadClaim(
        claim=CLAIM_LAYER_BASIS,
        question=COLD_READ_QUESTIONS[CLAIM_LAYER_BASIS],
        state=CHECKABLE,
        detail=(
            f"{tagged} edge(s) carry a layer tag ({breakdown}) and every one of "
            f"them carries its basis in {store.EDGE_BASIS_TABLE} — one row per "
            f"input, over {named}, each naming what that input said in this "
            "build and the layer it alone admits. Checked here, all "
            f"{tagged} tags equal the weakest of their own inputs, so a reader "
            "holding this file checks the tag instead of trusting it (issue "
            "#252). That is a pass on this check and not a claim that the inputs "
            "are the right ones: which inputs decide a tag is a decision "
            "recorded in reg.envelope and reg.store, and this file states the "
            "ones that build derived."
        ),
    )


def _reached_point_claim(
    conn: sqlite3.Connection, radial: int, total: int, stored: int
) -> ColdReadClaim:
    """Can the file answer *could the robot have reached (x, y)?*"""
    if not radial:
        return ColdReadClaim(
            claim=CLAIM_REACHED_POINT,
            question=COLD_READ_QUESTIONS[CLAIM_REACHED_POINT],
            state=ABSENT,
            detail=(
                f"none of this file's {total} envelope row(s) carries an "
                "outer_radius, so the file states no reachable-set bound at all "
                "— not one that answers the question radially and not one that "
                "answers it pointwise."
            ),
        )
    frame = store.get_meta(conn, store.META_BASE_FRAME)
    about = (
        f"meta[{store.META_BASE_FRAME}]={frame}"
        if frame is not None
        else f"a base frame this file does not state in meta[{store.META_BASE_FRAME}]"
    )
    preamble = (
        f"{radial} of {total} envelope row(s) carry outer_radius — a scalar "
        f"about {about} — and {stored} of them also carry "
        f"{OUTER_BOUNDARY_COLUMN}, the boundary that scalar projects, retained "
        f"wherever the inner polygon is, on the rule "
        f"meta[{META_GEOMETRY_RETENTION!r}] states in this file's own words. "
    )
    if not stored:
        return ColdReadClaim(
            claim=CLAIM_REACHED_POINT,
            question=COLD_READ_QUESTIONS[CLAIM_REACHED_POINT],
            state=READABLE_NOT_CHECKABLE,
            detail=(
                preamble + "So the question is answerable **radially only**: "
                "this file says *not at that distance* and holds no region to "
                "say *not at that point*, and the region that would answer it "
                "is recomputable, which routes the question straight back "
                "through the recompute claim above (issue #228)."
            ),
        )

    probe = conn.execute(
        "SELECT e.t_start AS t, n.node_id AS envelope_id, "
        f"       v.{OUTER_BOUNDARY_COLUMN} AS boundary "  # noqa: S608
        "FROM edge e "
        "JOIN node n ON n.node_key = e.dst_key "
        "JOIN envelope v ON v.envelope_key = e.dst_key "
        f"WHERE e.type = 'HAS_ENVELOPE' AND v.{OUTER_BOUNDARY_COLUMN} IS NOT NULL "  # noqa: S608
        "ORDER BY e.t_start, e.edge_id LIMIT 1"
    ).fetchone()
    if probe is None:
        return ColdReadClaim(
            claim=CLAIM_REACHED_POINT,
            question=COLD_READ_QUESTIONS[CLAIM_REACHED_POINT],
            state=COULD_NOT_EVALUATE,
            detail=(
                preamble + f"But no HAS_ENVELOPE edge in this file points at a "
                f"row carrying one, so there is no instant at which the check "
                "could be put to the region — the boundaries are in the file "
                "and nothing says when any of them was in force."
            ),
        )

    region = store.from_wkb(probe["boundary"])
    minx, miny, maxx, maxy = region.bounds
    inside = region.representative_point()
    at = float(probe["t"])
    yes = reached_point(conn, inside.x, inside.y, at)
    no = reached_point(
        conn, maxx + (maxx - minx), maxy + (maxy - miny), at
    )
    refused = [answer for answer in (yes, no) if answer.verdict != ANSWERED]
    if refused:
        return ColdReadClaim(
            claim=CLAIM_REACHED_POINT,
            question=COLD_READ_QUESTIONS[CLAIM_REACHED_POINT],
            state=COULD_NOT_EVALUATE,
            detail=(
                preamble + "reg.query.reached_point refuses at t="
                f"{at}, where {str(probe['envelope_id'])!r} is in force and "
                f"retains a boundary: {refused[0].reason}"
            ),
        )
    if not (yes.value.could_have_reached and not no.value.could_have_reached):
        return ColdReadClaim(
            claim=CLAIM_REACHED_POINT,
            question=COLD_READ_QUESTIONS[CLAIM_REACHED_POINT],
            state=COULD_NOT_EVALUATE,
            detail=(
                preamble + "reg.query.reached_point answers at t="
                f"{at} and gives the same verdict to a point inside the "
                "retained region and to one outside its bounding box "
                f"({yes.value.could_have_reached} and "
                f"{no.value.could_have_reached}). A containment test that has "
                "not been seen to say both things is not a check, and reporting "
                "it as one would credit this file with an answer nothing has "
                "shown can fail."
            ),
        )
    cover = yes.value.coverage
    return ColdReadClaim(
        claim=CLAIM_REACHED_POINT,
        question=COLD_READ_QUESTIONS[CLAIM_REACHED_POINT],
        state=CHECKABLE,
        detail=(
            preamble + "So reg.query.reached_point answers it from the region "
            f"at those rows, and it was run here to say so: at t={at}, with "
            f"envelope {str(probe['envelope_id'])!r} in force, a point inside "
            "the retained boundary comes back *not excluded* and one outside it "
            "comes back *excluded* — the check said both things, with no "
            f"document open and no keyring. Coverage travels on the answer: "
            f"{cover.pointwise_rows} of this run's {cover.frames} frame(s) are "
            f"pointwise-answerable and the other {radial - stored} envelope "
            "row(s) answer **radially only**, where the file says *not at that "
            "distance*, cannot say *not at that point*, and refuses rather than "
            "substituting the radius. The region that would answer those is "
            "recomputable, which routes that remainder back through the "
            "recompute claim above (issues #228, #257, #258)."
        ),
    )


def _chain_intact_claim(
    conn: sqlite3.Connection, stated: Mapping[str, str]
) -> ColdReadClaim:
    """Has this record been altered since it was written (issue #242)?"""
    present = {
        str(row["name"])
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    }
    held: list[tuple[str, str, str, int]] = []
    unsigned: list[str] = []
    for role, table, count_key in COLD_READ_RECORD_CHAINS:
        if table not in present:
            continue
        row = conn.execute(
            "SELECT count(*) AS held, "
            "count(nullif(trim(mac), '')) AS macs, "
            "count(nullif(trim(prev_hash), '')) AS links "
            f"FROM {table}"  # noqa: S608
        ).fetchone()
        rows, macs, links = (
            int(row["held"]),
            int(row["macs"]),
            int(row["links"]),
        )
        if not rows:
            continue
        held.append((role, table, count_key, rows))
        if macs < rows or links < rows:
            unsigned.append(
                f"{table}: {rows} row(s), {macs} carrying a mac and {links} a "
                "prev_hash"
            )

    if not held:
        recorded = attestation_state(conn)
        return ColdReadClaim(
            claim=CLAIM_CHAIN_INTACT,
            question=COLD_READ_QUESTIONS[CLAIM_CHAIN_INTACT],
            state=ABSENT,
            detail=(
                "this file holds no record in "
                + ", ".join(
                    f"{table} ({'empty' if table in present else 'no such table'})"
                    for _, table, _ in COLD_READ_RECORD_CHAINS
                )
                + f", and meta[{META_ATTESTATION_RECORDS!r}] is "
                + (f"{recorded!r}" if recorded is not None else "not stated")
                + ". There is no chain here to have been altered, so the file "
                "makes no claim rather than making one nobody can check. A "
                "build handed no record stream does not create the tables, so "
                "their absence is that decision and not a loss. A build is "
                "handed one with `python -m reg.graph build ... --keyring`."
            ),
        )

    summary = "; ".join(
        f"{table} ({role} chain): {rows} record(s), the artifact "
        + (
            f"states meta[{count_key!r}]={stated[count_key]}"
            if count_key in stated
            else f"states no meta[{count_key!r}]"
        )
        for role, table, count_key, rows in held
    )
    if unsigned:
        return ColdReadClaim(
            claim=CLAIM_CHAIN_INTACT,
            question=COLD_READ_QUESTIONS[CLAIM_CHAIN_INTACT],
            state=READABLE_NOT_CHECKABLE,
            detail=(
                f"{summary}. But {'; '.join(unsigned)} — so for those the file "
                "holds the record and not the signature a reader would check it "
                "against. A record whose mac or prev_hash is blank is "
                "unverifiable by anyone, holding the key or not, which is a "
                "different fact from a check gated on a key this file does not "
                "carry. Nothing this repository writes can produce it: both "
                "columns are NOT NULL and reg.chain writes both."
            ),
        )
    return ColdReadClaim(
        claim=CLAIM_CHAIN_INTACT,
        question=COLD_READ_QUESTIONS[CLAIM_CHAIN_INTACT],
        state=CHECKABLE_WITH_A_KEY,
        detail=(
            f"{summary}. Every one of those records carries the prev_hash "
            "linking it to its predecessor and the mac its party signed it "
            "with, so the walk that answers this question is runnable — and "
            "what it needs beyond this file is **the key**. No key is in the "
            "artifact and none should be: a MAC verifiable with nothing but the "
            "file it sits in attests to nobody. A reader brings a keyring "
            "naming the "
            + " and ".join(sorted({role for role, _, _, _ in held}))
            + " key(s), and reg.query.verify_chain(conn, keyring) then reports "
            "VERIFIED, BROKEN or COULD-NOT-EVALUATE per chain, naming the "
            "record and what changed. Without a keyring the links are still "
            "walked and no MAC is checked, which is a could-not-evaluate and "
            "never a pass. This report does not run that walk: verify_chain is "
            "the one implementation of it, and a second here would be free to "
            "disagree with the one under test."
        ),
    )


def _acknowledgment_claim(conn: sqlite3.Connection) -> ColdReadClaim:
    """Was the passivation acknowledged, and by whom (issues #247, #242)?"""
    recorded = attestation_state(conn)
    if recorded != ATTESTATION_PRESENT:
        return ColdReadClaim(
            claim=CLAIM_ACKNOWLEDGMENT,
            question=COLD_READ_QUESTIONS[CLAIM_ACKNOWLEDGMENT],
            state=ABSENT,
            detail=(
                f"meta[{META_ATTESTATION_RECORDS!r}] is "
                + (f"{recorded!r}" if recorded is not None else "not stated")
                + ": this build was handed no record stream, so it holds no "
                "verdict that could have stopped the robot and no "
                "acknowledgment that could have cleared one. The file makes no "
                "claim here rather than making one it cannot support."
            ),
        )
    answer = acknowledgments(conn)
    if answer.verdict != ANSWERED:
        return ColdReadClaim(
            claim=CLAIM_ACKNOWLEDGMENT,
            question=COLD_READ_QUESTIONS[CLAIM_ACKNOWLEDGMENT],
            state=COULD_NOT_EVALUATE,
            detail=(
                "reg.query.acknowledgments refuses on this file: "
                f"{answer.reason} That is a could-not-evaluate and never a "
                "*no*; the second half of the question — *and by whom* — has "
                "nobody to name here."
            ),
        )
    return ColdReadClaim(
        claim=CLAIM_ACKNOWLEDGMENT,
        question=COLD_READ_QUESTIONS[CLAIM_ACKNOWLEDGMENT],
        state=CHECKABLE,
        detail=(
            "reg.query.acknowledgments answers from this file and takes no "
            f"keyring to do it: {answer.reason}. Checked here with nothing but "
            "the connection, which is what separates this half of Claim 4 from "
            "the chain row above. It answers *and by whom* with the signing "
            f"party — {ACKNOWLEDGING_PARTY} — and never with a person: no field "
            "of the record holds one, and meta[operator_id] names who the build "
            "said was responsible for the run rather than who cleared the stop."
        ),
    )


_DISCLOSURE_CAVEAT = (
    "The fourth fact docs/limitations.md §8 asks for — the retention basis, "
    "the instrument a six-month window is claimed under — is not among these "
    "keys and has no key anywhere in the file: naming it is a legal "
    "determination this project has no standing to make, so §8 keeps it as an "
    "open gap and this row does not read as though §8 closed. Recording is not "
    "discharging: nothing in this module adjudicates what is stated, and this "
    "row is a reading of a block of text rather than a finding about the "
    "deployment it describes."
)


def _stated_text_refusal(value: str) -> str | None:
    """`reg.identity._stated_text`, minus the blank rule the caller has run."""
    for char in _FORBIDDEN_DISCLOSURE_CHARS:
        if char in value:
            return f"it contains {char!r}, which `meta` cannot hold readably"
    return None


def _worker_notice_refusal(value: str) -> str | None:
    """Why `reg.identity.WorkerNotice.parse` would refuse `value`, or `None`."""
    head, _, rest = value.strip().partition(_NOTICE_SEPARATOR)
    detail = rest.strip()
    if head not in WORKER_NOTICE_STATUSES:
        return (
            f"{head!r} is not a worker-notice status; the vocabulary is "
            f"{list(WORKER_NOTICE_STATUSES)} and it is closed"
        )
    if head == WORKER_NOTICE_GIVEN:
        if not detail:
            return (
                f"{head!r} carries no date, and the writer requires one in "
                f"{WORKER_NOTICE_DATE_FORMAT}"
            )
        try:
            parsed = _dt.datetime.strptime(detail, WORKER_NOTICE_DATE_FORMAT)
        except ValueError:
            return f"the date {detail!r} is not {WORKER_NOTICE_DATE_FORMAT}"
        if parsed.strftime(WORKER_NOTICE_DATE_FORMAT) != detail:
            return (
                f"the date {detail!r} does not round-trip through "
                f"{WORKER_NOTICE_DATE_FORMAT}"
            )
        return None
    if head == WORKER_NOTICE_NOT_APPLICABLE:
        if not detail:
            return f"{head!r} carries no stated reason, and the writer requires one"
        return _stated_text_refusal(detail)
    if detail:
        return (
            f"{head!r} carries {detail!r} beside it, and the writer allows "
            "nothing there"
        )
    return None


def _operator_id_kind_refusal(value: str) -> str | None:
    """Why `reg.identity.OperatorIdKind(value)` would refuse, or `None`."""
    if value not in OPERATOR_ID_KINDS:
        return (
            f"{value!r} is not an operator-id kind; the vocabulary is "
            f"{list(OPERATOR_ID_KINDS)} and it is closed"
        )
    return None


_DISCLOSURE_GRAMMARS = {
    META_WORKER_NOTICE: _worker_notice_refusal,
    META_OPERATOR_ID_KIND: _operator_id_kind_refusal,
}


def _disclosure_grammar_refusal(key: str, value: str) -> str | None:
    """Why `reg.graph.build` would not have written `value` under `key`, or `None`."""
    check = _DISCLOSURE_GRAMMARS.get(key)
    return None if check is None else check(value)


def _disclosures_claim(stated: Mapping[str, str]) -> ColdReadClaim:
    """What does this artifact state about the obligations its existence creates?"""
    absent = [key for key in COLD_READ_DISCLOSURE_KEYS if key not in stated]
    blank = [
        key
        for key in COLD_READ_DISCLOSURE_KEYS
        if key in stated and not stated[key].strip()
    ]
    refused: list[tuple[str, str, str]] = []
    for key in COLD_READ_DISCLOSURE_KEYS:
        if key in absent or key in blank:
            continue
        why = _disclosure_grammar_refusal(key, stated[key])
        if why is not None:
            refused.append((key, stated[key], why))

    if not absent and not blank and not refused:
        quoted = "; ".join(
            f"meta[{key!r}] = {stated[key]!r}" for key in COLD_READ_DISCLOSURE_KEYS
        )
        return ColdReadClaim(
            claim=CLAIM_DISCLOSURES,
            question=COLD_READ_QUESTIONS[CLAIM_DISCLOSURES],
            state=CHECKABLE,
            detail=(
                f"all {len(COLD_READ_DISCLOSURE_KEYS)} disclosure keys are "
                f"stated, and here they are as the file holds them — {quoted}. "
                "Quoted rather than summarised: what the deployer stated is "
                "what an assessor reads, and a paraphrase would be this "
                "reader interpreting it. A value here can state that nothing "
                f"was done — {META_WORKER_NOTICE}={WORKER_NOTICE_NOT_GIVEN!r} "
                f"and {META_DPIA_REFERENCE}={DPIA_NONE!r} are the stated "
                "negatives — so a file in this state has made a statement, "
                "which is a different fact from the silence an artifact "
                f"stating none of them reports as ABSENT. {_DISCLOSURE_CAVEAT}"
            ),
        )

    if len(absent) == len(COLD_READ_DISCLOSURE_KEYS):
        return ColdReadClaim(
            claim=CLAIM_DISCLOSURES,
            question=COLD_READ_QUESTIONS[CLAIM_DISCLOSURES],
            state=ABSENT,
            detail=(
                "this file states none of "
                f"{', '.join(COLD_READ_DISCLOSURE_KEYS)}, so it makes no "
                "statement about the obligations its own identity block "
                "creates. Silence, and silence is not a *no*: a build written "
                "before these keys existed (issue #125) and a build that "
                "skipped them leave the same absence here, and this reader "
                "cannot tell them apart from the file. It is not the stated "
                "negative either — a deployer states that with "
                f"{META_WORKER_NOTICE}={WORKER_NOTICE_NOT_GIVEN!r} and "
                f"{META_DPIA_REFERENCE}={DPIA_NONE!r}, and this file "
                f"states neither. {_DISCLOSURE_CAVEAT}"
            ),
        )

    faults = []
    if absent:
        faults.append(f"not stated at all: {', '.join(absent)}")
    if blank:
        faults.append(f"stated as empty text: {', '.join(blank)}")
    if refused:
        faults.append(
            "stated in a form reg.identity would refuse: "
            + "; ".join(
                f"meta[{key!r}] = {value!r} ({why})" for key, value, why in refused
            )
        )
    grammar_note = (
        (
            " A value outside that grammar is quoted above exactly as the file "
            "holds it and is read no further: what the deployer's own tooling "
            "cannot produce is not a statement this reader can hand back as "
            "the deployer's."
        )
        if refused
        else ""
    )
    readable = (
        len(COLD_READ_DISCLOSURE_KEYS) - len(absent) - len(blank) - len(refused)
    )
    return ColdReadClaim(
        claim=CLAIM_DISCLOSURES,
        question=COLD_READ_QUESTIONS[CLAIM_DISCLOSURES],
        state=COULD_NOT_EVALUATE,
        detail=(
            f"this file carries {readable} of the "
            f"{len(COLD_READ_DISCLOSURE_KEYS)} disclosure keys in a form this "
            f"reader can read back — {'; '.join(faults)}. That is a "
            "could-not-evaluate and it resolves to neither neighbour: it is "
            "not the silence an artifact carrying none of the keys reports as "
            "ABSENT, because part of the block is here, and it is not a "
            "statement that can be read back, because part of it is not. "
            f"reg.graph.build writes all {len(COLD_READ_DISCLOSURE_KEYS)}, each "
            "one inside the grammar reg.identity holds it to, or refuses the "
            "build (issues #125, #268), so this file was written by something "
            "else or has been edited since, and which of those it was is not "
            f"in the file.{grammar_note} {_DISCLOSURE_CAVEAT}"
        ),
    )


def _anchor_claim(
    conn: sqlite3.Connection, stated: Mapping[str, str]
) -> ColdReadClaim:
    """Did a third party with no relationship to the operator witness this"""
    try:
        rows = conn.execute(
            "SELECT scheme, count(*) AS n FROM anchor_receipts GROUP BY scheme"
        ).fetchall()
    except sqlite3.OperationalError:
        rows = []
    if rows:
        schemes = {str(row["scheme"]): int(row["n"]) for row in rows}
        held = "; ".join(
            f"{n} epoch heads under {scheme}" for scheme, n in schemes.items()
        )
        per_epoch_rows = conn.execute(
            "SELECT chain, epoch, scheme FROM anchor_receipts "
            "ORDER BY chain, epoch, scheme"
        ).fetchall()
        by_epoch: dict[tuple[str, int], list[str]] = {}
        for row in per_epoch_rows:
            by_epoch.setdefault((str(row["chain"]), int(row["epoch"])), []).append(
                str(row["scheme"])
            )
        per_epoch = "; ".join(
            f"epoch {epoch} of the {chain!r} chain: {', '.join(epoch_schemes)}"
            for (chain, epoch), epoch_schemes in by_epoch.items()
        )
        scheme_names = set(schemes)
        fully_checkable = scheme_names == {"rekor-v2-inclusion-v1"}
        has_tsa = "rfc3161-sha256-v1" in scheme_names
        has_rekor = "rekor-v2-inclusion-v1" in scheme_names
        unknown = sorted(
            scheme_names - {"rekor-v2-inclusion-v1", "rfc3161-sha256-v1"}
        )
        if fully_checkable:
            how = (
                "Checking the Rekor proofs is reg.anchor_rekor.verify_anchors: "
                "each receipt carries the log entry, the DSSE envelope and "
                "the TUF-pinned log key, so the whole check is file I/O plus "
                "crypto."
            )
        elif has_tsa and has_rekor and not unknown:
            how = (
                "Checking the Rekor proofs is reg.anchor_rekor.verify_anchors "
                "(self-contained); checking the TSA tokens is "
                "reg.anchor_tsa.verify_anchors, which needs the TSA's trust "
                "roots that this file does not carry, so the row is not "
                "CHECKABLE from the file alone."
            )
        elif has_tsa and not unknown:
            how = (
                "Checking them is reg.anchor_tsa.verify_anchors, and it needs "
                "the TSA's trust roots, which this file does not carry: "
                "without them the tokens are unread, not valid, which is why "
                "this row is not CHECKABLE from the file alone."
            )
        else:
            how = (
                f"Unknown anchor scheme(s) present: {', '.join(unknown)}; "
                "no built-in verifier covers them, so this row is not "
                "CHECKABLE from the file alone."
            )
        return ColdReadClaim(
            claim=CLAIM_ANCHOR,
            question=COLD_READ_QUESTIONS[CLAIM_ANCHOR],
            state=CHECKABLE if fully_checkable else CHECKABLE_WITH_A_KEY,
            detail=(
                f"this artifact carries third-party anchors — {held}. "
                f"Per epoch: {per_epoch}. "
                "The TSA tokens assert each epoch head existed by the token's "
                "instant; the Rekor proofs assert each epoch head was "
                "published to a transparency log. "
                + how
            ),
        )
    commitment = stated.get(_META_COMMITMENT)
    if commitment == "none":
        return ColdReadClaim(
            claim=CLAIM_ANCHOR,
            question=COLD_READ_QUESTIONS[CLAIM_ANCHOR],
            state=ABSENT,
            detail=(
                "commitment: none — this artifact states its chain heads were "
                "anchored to nothing at close. Its chain deters editing and "
                "does not deter re-issuance: the party that signed the "
                "records could have produced the whole history offline, and "
                "no third party witnessed any of it."
            ),
        )
    return ColdReadClaim(
        claim=CLAIM_ANCHOR,
        question=COLD_READ_QUESTIONS[CLAIM_ANCHOR],
        state=ABSENT,
        detail=(
            "this artifact carries no anchor receipts"
            + (
                f"; its commitment is {commitment}, which is an on-site "
                "witness rather than a third-party timestamp"
                if commitment
                else " and states no commitment at all"
            )
            + ". Nothing in the file bears on whether the history was "
            "re-issued offline."
        ),
    )


def cold_read(conn: sqlite3.Connection) -> ColdRead:
    """What this artifact says about itself, checked against itself alone."""
    stated_version = _schema_version_text(conn)
    if stated_version != str(COLD_READ_SCHEMA_VERSION):
        return ColdRead(
            schema_version=stated_version,
            claims=_unpinned_claims(stated_version),
            recompute_permitted=None,
        )

    stated = store.all_meta(conn)
    environment = _environment_claim(stated)
    envelopes = conn.execute(
        "SELECT count(*) AS total, "
        "       count(*) - count(geometry_wkb) AS discarded, "
        "       count(outer_radius) AS radial, "
        f"      count({OUTER_BOUNDARY_COLUMN}) AS stored "  # noqa: S608
        "FROM envelope"
    ).fetchone()
    recompute, permitted = _recompute_claim(
        stated,
        environment,
        int(envelopes["discarded"]),
        int(envelopes["total"]),
    )
    return ColdRead(
        schema_version=stated_version,
        claims=(
            environment,
            recompute,
            _layer_basis_claim(conn),
            _reached_point_claim(
                conn,
                int(envelopes["radial"]),
                int(envelopes["total"]),
                int(envelopes["stored"]),
            ),
            _chain_intact_claim(conn, stated),
            _acknowledgment_claim(conn),
            _disclosures_claim(stated),
            _anchor_claim(conn, stated),
        ),
        recompute_permitted=permitted,
    )


def _finite(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise QueryError(f"{name} must be a number, got {value!r}.")
    out = float(value)
    if not math.isfinite(out):
        raise QueryError(
            f"{name} is {out!r}. A non-finite bound compares true against every "
            "interval in the file, which is not a question about this run."
        )
    return out


def _positive_distance(value: object, name: str) -> float:
    out = _finite(value, name)
    if not out > 0.0:
        raise QueryError(
            f"{name} is {out}, which is not a positive distance. A threshold of "
            "zero asks which frames had a separation at or below zero — that is "
            "the contact question, and `did_contact_occur` answers it without "
            "pretending to be a distance test."
        )
    return out


def _tolerance_text(tolerances: Mapping[str, float]) -> str:
    if not tolerances:
        return "none — this answer is exact or is not a number"
    return " ".join(f"{name}={value:g}" for name, value in sorted(tolerances.items()))


def render(answer: Answer) -> str:
    """One answer as text. Every line is derived from the `Answer`; nothing here"""
    spec = QUERIES[answer.query]
    lines = [
        f"query:      {answer.query}",
        f"question:   {spec.question}",
        f"verdict:    {answer.verdict}",
        f"layer:      {answer.layer if answer.layer is not None else 'n/a'} "
        f"(evidence layer {spec.layer_tag})",
        f"tolerances: {_tolerance_text(answer.tolerances)}",
        f"note:       {answer.reason}",
    ]
    if not answer.answered:
        return "\n".join(lines)
    lines.append("")
    lines.extend(_render_value(answer.value))
    return "\n".join(lines)


def render_chain_report(report: object) -> str:
    """A `reg.chain.ChainReport` as text. Reads nothing but the report."""
    lines = [f"verify-chain: {report.state.value}", ""]
    for result in report.chains:
        stated = (
            "the artifact states no count"
            if result.stated_records is None
            else f"{result.stated_records} stated"
        )
        lines.extend(
            [
                f"chain:           {result.chain} ({result.kind})",
                f"  state:         {result.state.value}",
                f"  records:       {result.records_walked} walked; {stated}",
                f"  links checked: {result.links_checked}",
                f"  MACs checked:  {result.macs_checked}",
            ]
        )
        if not result.failures:
            lines.append("  failures:      none")
        else:
            lines.append(f"  failures:      {len(result.failures)}")
            lines.extend(f"    - {failure.describe()}" for failure in result.failures)
        lines.append("")
    return "\n".join(lines).rstrip()


def render_commitment_check(check: object) -> str:
    """A `reg.commit.CommitmentCheck` as text. Reads nothing but the check."""
    lines = [f"commitment: {check.state.value}", ""]
    lines.append(f"  scheme:    {'none' if check.scheme is None else check.scheme}")
    if check.witness_id is not None:
        lines.append(f"  witness:   {check.witness_id}")
    if check.recorded is not None and check.computed is not None:
        for name, label in (
            ("declaration_head", "declaration"),
            ("verdict_head", "verdict"),
        ):
            recorded = getattr(check.recorded, name)
            computed = getattr(check.computed, name)
            if recorded == computed:
                lines.append(f"  {label} head: {recorded}")
            else:
                lines.append(f"  {label} head: committed {recorded}")
                lines.append(f"  {' ' * len(label)}       artifact  {computed}")
    lines.append(f"  reason:    {check.reason}")
    return "\n".join(lines)


def render_anchor_status(status: AnchorStatus) -> str:
    """An `AnchorStatus` as text. Reads nothing but the status."""
    lines = [f"anchor status: {status.state}", f"  reason: {status.reason}", ""]
    for epoch in status.epochs:
        lines.append(f"  epoch {epoch.epoch} of the {epoch.chain!r} chain:")
        for finding in epoch.schemes:
            lines.append(f"    {finding.scheme}: {finding.state}")
            lines.append(f"      {finding.reason}")
    return "\n".join(lines).rstrip()


def render_cold_read(report: ColdRead) -> str:
    """A `ColdRead` as text. Reads nothing but the report."""
    permitted = {
        True: "yes — the compared keys agree with this interpreter",
        False: "no — a compared key differs from this interpreter",
        None: "could not be decided — nothing was compared",
    }[report.recompute_permitted]
    lines = [
        "cold read: what this artifact says about itself, with no document open",
        "",
        f"  schema_version:      "
        f"{report.schema_version if report.schema_version is not None else 'not stated'}"
        f" (states derived against {COLD_READ_SCHEMA_VERSION})",
        f"  recompute permitted: {permitted}",
        "",
    ]
    for row in report.claims:
        lines.append(f"  {row.claim}: {row.state}")
        lines.append(f"    question: {row.question}")
        lines.append(f"    detail:   {row.detail}")
        lines.append("")
    lines.append(
        f"  checkable from the file:     "
        f"{', '.join(report.checkable) if report.checkable else 'none'}"
    )
    lines.append(
        f"  not checkable from the file: "
        f"{', '.join(report.not_checkable) if report.not_checkable else 'none'}"
    )
    return "\n".join(lines)


def _column_width(header: str, values: object) -> int:
    """Width for a column of record ids. Measured, not guessed."""
    return max(len(header), *(len(str(v)) for v in values), 1)


def _render_value(value: object) -> list[str]:
    if isinstance(value, SeparationTimeline):
        out = [
            f"entity {value.entity_id}: {value.frames:,} frame(s) at "
            f"{value.frame_period_s:g} s",
            "t_s        min_distance_m",
        ]
        out.extend(f"{t:<10.4f} {d:.4f}" for t, d in value.samples)
        return out
    if isinstance(value, EnvelopeIntersection):
        if value.t_first is None:
            return [
                f"entity {value.entity_id} was never inside the computed "
                "envelope during this run"
            ]
        out = [
            f"entity {value.entity_id} first entered at t={value.t_first:.4f} s",
            "t_start_s  t_end_s    frames  max_overlap_area_m2",
        ]
        out.extend(
            f"{i.t_start:<10.4f} {i.t_end:<10.4f} {i.frames:<7,} "
            f"{i.max_overlap_area:g}"
            for i in value.intervals
        )
        return out
    if isinstance(value, FramesAtRisk):
        out = [
            f"entity {value.entity_id} at or below {value.threshold_m:g} m: "
            f"{value.frames:,} frame(s) in {len(value.intervals):,} interval(s)"
        ]
        if not value.intervals:
            out.append(
                "no interval in this run is at or below that separation"
            )
            return out
        out.append("t_start_s  t_end_s    frames  min_distance_m")
        out.extend(
            f"{i.t_start:<10.4f} {i.t_end:<10.4f} {i.frames:<7,} "
            f"{i.min_distance:.4f}"
            for i in value.intervals
        )
        return out
    if isinstance(value, ReachableEntities):
        out = [
            f"window [{value.t_start:.4f}, {value.t_end:.4f}] s",
            f"declared entities: {', '.join(value.declared)}",
        ]
        out.append(
            "inside the envelope: " + ", ".join(value.entity_ids)
            if value.entity_ids
            else "inside the envelope: none of them"
        )
        return out
    if isinstance(value, ReachedPoint):
        cover = value.coverage
        return [
            f"({value.x:g}, {value.y:g}) at t={value.t:.4f} s: "
            + (
                "NOT EXCLUDED — the point is inside the outer reachable set, "
                "which over-covers, so this is not *the robot was there*"
                if value.could_have_reached
                else "EXCLUDED — the point is outside the outer reachable set, "
                "so the robot could not have reached it"
            ),
            f"tested against the retained boundary of envelope "
            f"{value.envelope_id} (outer_area {value.outer_area_m2:g} m2, "
            f"outer_radius {value.outer_radius_m:g} m, HAS_ENVELOPE tagged "
            f"layer {value.envelope_layer})",
            f"pointwise coverage: {cover.pointwise_rows:,} of "
            f"{cover.frames:,} frame(s); {cover.envelope_rows:,} envelope "
            f"row(s) retained, {cover.radial_rows:,} of them with a radius",
        ]
    if isinstance(value, DeclaredBounds):
        width = _column_width("declaration", (b.declaration_id for b in value.bounds))
        out = [
            f"at t={value.t:.4f} s the record holds {len(value.bounds)} signed "
            "claim(s) in force",
            f"{'declaration':<{width}} seq  t_issued   horizon  action_class  "
            "area_m2   envelope",
        ]
        out.extend(
            f"{b.declaration_id:<{width}} {b.seq:<4} {b.t_issued:<10.4f} "
            f"{b.horizon:<8.4f} {b.action_class:<13} {b.area:<9g} {b.envelope_id}"
            for b in value.bounds
        )
        return out
    if isinstance(value, Violations):
        out = [
            f"window [{value.t_start:.4f}, {value.t_end:.4f}] s: "
            f"{len(value.actions):,} of {value.adjudications:,} adjudication(s) "
            "were not permitted as issued"
        ]
        if not value.actions:
            out.append(
                "no commanded action in this window was refused — read "
                f"closed-world under meta[{META_ATTESTATION_RETENTION!r}]"
            )
            return out
        width = _column_width("verdict", (a.verdict_id for a in value.actions))
        out.append(f"fault(s) present: {', '.join(value.faults)}")
        out.append(
            f"{'verdict':<{width}} seq  t          outcome     "
            f"{'fault':<28} declaration"
        )
        out.extend(
            f"{a.verdict_id:<{width}} {a.seq:<4} {a.t:<10.4f} {a.outcome:<11} "
            f"{(a.fault or '-'):<28} {a.declaration_id or '-'}"
            for a in value.actions
        )
        return out
    if isinstance(value, DeclarationVerdicts):
        out = [
            f"declaration {value.declaration_id}: "
            f"{len(value.adjudications):,} adjudication(s), outcome(s) "
            + (", ".join(value.outcomes) or "none")
        ]
        if not value.adjudications:
            out.append(
                "this declaration was never adjudicated — a signed claim "
                "nothing checked, read closed-world under "
                f"meta[{META_ATTESTATION_RETENTION!r}]"
            )
            return out
        width = _column_width(
            "verdict", (a.verdict_id for a in value.adjudications)
        )
        out.append(
            f"{'verdict':<{width}} seq  t          outcome     "
            f"{'fault':<28} bound_applied"
        )
        out.extend(
            f"{a.verdict_id:<{width}} {a.seq:<4} {a.t:<10.4f} {a.outcome:<11} "
            f"{(a.fault or '-'):<28} {a.applied_envelope_id or '-'}"
            for a in value.adjudications
        )
        return out
    if isinstance(value, bool):
        return [str(value)]
    if isinstance(value, float):
        return [f"{value:.4f}"]
    raise QueryError(  # pragma: no cover - every answer shape is above
        f"no renderer for {type(value).__name__}."
    )


def render_incident(report: IncidentReport) -> str:
    """An `IncidentReport` as text. Reads nothing but the report."""
    lines = [
        f"incident report: t={report.t_incident:.4f} s",
        f"verdict:    {report.verdict}",
        f"integrity:  {report.integrity}",
    ]
    if report.anchoring is not None:
        lines.append(f"anchoring:  {report.anchoring.state} — {report.anchoring.reason}")
    lines.extend(
        [
            f"incident:   {'yes' if report.incident else 'no'}",
            f"note:       {report.reason}",
            "",
        ]
    )
    for clause in report.clauses:
        lines.append(f"[{clause.name}] {clause.verdict} (evidence layer {clause.layer})")
        lines.extend(clause.text.splitlines())
        lines.append("")

    lines.append("-- GSN (docs/prior-art.md §7): field names, no renderer --")
    lines.append(f"goal:          {report.goal}")
    lines.append(f"strategy:      {report.strategy}")
    lines.append("solution:")
    if not report.solution:
        lines.append("  none — this report cites no evidence item")
    lines.extend(
        f"  [{item.layer}] {item.kind} {item.ref}: {item.detail}"
        for item in report.solution
    )
    lines.append("assumption:")
    if not report.assumption:
        lines.append(
            "  none — every evidence item above is Layer A, so nothing in this "
            "report rests on perception"
        )
    lines.extend(f"  - {text}" for text in report.assumption)
    lines.append(f"justification: {report.justification}")
    return "\n".join(lines)


def _list_text() -> str:
    """`--list`: the supported queries, what each needs, and what it is good to."""
    lines = ["supported queries (docs/plan.md Phase 7):", ""]
    for spec in QUERIES.values():
        flag = "--" + spec.name.replace("_", "-")
        args = " ".join(spec.arguments)
        lines.append(f"  {flag} {args}".rstrip())
        lines.append(f"      {spec.question}")
        lines.append(
            f"      answerable from: {', '.join(sorted(spec.answerable_from))} "
            f"layer(s); evidence layer {spec.layer_tag}"
        )
        lines.append(f"      tolerance: {spec.tolerance}")
        lines.append("")
    lines.append(
        "not a query, and not an Answer: --verify-chain walks the two record "
        "chains this artifact holds and reports VERIFIED, BROKEN or "
        "COULD-NOT-EVALUATE per chain (exit 0, 3, 1). --keyring names the "
        "keyring the records were signed under; without one the links are "
        "still walked and no MAC is checked, which is a COULD-NOT-EVALUATE and "
        "never a pass. --tamper CHAIN:SELECTOR:OP alters one record in a copy "
        "of the artifact and verifies the copy, so that the walk can be seen "
        "to say no; it never writes to the artifact."
    )
    lines.append("")
    lines.append(
        "not a query, and not an Answer: --incident T composes the four above "
        "into docs/plan.md Phase 7's incident_report — what was declared, where "
        "the action left it, what enforcement did, the Layer B scene context, "
        "and whether the record is intact — and emits GSN-compatible field "
        "names (goal, strategy, solution, assumption, justification) beside the "
        "prose. Pass --keyring or the chain comes back COULD-NOT-EVALUATE and "
        "the report says so in its first line, which is not a pass. A run with "
        "no incident reports that there was none; a t no declaration covers is "
        "a could-not-evaluate and never an empty report."
    )
    lines.append("")
    lines.append(
        "not a query, and not an Answer: --cold-read asks docs/self-describing."
        "md \u00a72's question of the file itself — for every claim this artifact "
        "makes about itself, can it be checked from the file or not. One row "
        f"per claim in {', '.join(COLD_READ_STATES)}; the last three never "
        "resolve to the first, and READABLE-NOT-CHECKABLE is a state of its own "
        "rather than a soft pass. "
        + CHECKABLE_WITH_A_KEY
        + " is the tamper-evidence row: the chain is checkable and the key is "
        "deliberately not in the file, so --cold-read reads no key and reports "
        "what --verify-chain would tell a reader who brought one. It closes no "
        "gap and it opens no document. Exit 0, or 1 if a row could not be "
        "evaluated."
    )
    return "\n".join(lines)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m reg.query",
        description=(
            "Answer an audit question from an evidence graph — and from nothing "
            "else. This module cannot read the raw stream: it imports neither "
            "the stream reader nor any module that does, and a test asserts it."
        ),
    )
    parser.add_argument(
        "artifact",
        metavar="ARTIFACT",
        nargs="?",
        help="a SQLite artifact from `python -m reg.graph build`",
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--list",
        action="store_true",
        help="name every supported query and the layer it needs, then exit",
    )
    group.add_argument(
        "--separation-timeline",
        metavar="ENTITY_ID",
        help=QUERIES["separation_timeline"].question,
    )
    group.add_argument(
        "--first-envelope-intersection",
        metavar="ENTITY_ID",
        help=QUERIES["first_envelope_intersection"].question,
    )
    group.add_argument(
        "--frames-at-risk",
        nargs=2,
        metavar=("ENTITY_ID", "THRESHOLD_M"),
        help=(
            QUERIES["frames_at_risk"].question
            + " — the threshold is required and has no default"
        ),
    )
    group.add_argument(
        "--reachable-entities",
        nargs=2,
        metavar=("T_START", "T_END"),
        help=QUERIES["reachable_entities"].question,
    )
    group.add_argument(
        "--min-separation",
        metavar="ENTITY_ID",
        help=QUERIES["min_separation"].question,
    )
    group.add_argument(
        "--time-of-closest-approach",
        metavar="ENTITY_ID",
        help=QUERIES["time_of_closest_approach"].question,
    )
    group.add_argument(
        "--did-contact-occur",
        metavar="ENTITY_ID",
        help=QUERIES["did_contact_occur"].question,
    )
    group.add_argument(
        "--reached-point",
        nargs=3,
        metavar=("X_M", "Y_M", "T"),
        help=(
            QUERIES["reached_point"].question
            + " — a frame the file retains no boundary at is a "
            "could-not-evaluate, never the radius in this answer's place"
        ),
    )
    group.add_argument(
        "--declared-bound",
        metavar="T",
        help=QUERIES["declared_bound"].question,
    )
    group.add_argument(
        "--violations",
        nargs=2,
        metavar=("T_START", "T_END"),
        help=QUERIES["violations"].question,
    )
    group.add_argument(
        "--verdicts",
        metavar="DECLARATION_ID",
        help=QUERIES["verdicts"].question,
    )
    group.add_argument(
        "--incident",
        metavar="T",
        help=(
            "the incident report at T (docs/plan.md Phase 7): what was "
            "declared, where the action left it, what enforcement did, the "
            "Layer B scene context, and whether the record is intact — with "
            "GSN-compatible field names. Pass --keyring or no MAC is checked "
            "and the report says so first"
        ),
    )
    group.add_argument(
        "--verify-chain",
        action="store_true",
        help=(
            "walk both record chains and report VERIFIED / BROKEN / "
            "COULD-NOT-EVALUATE per chain (exit 0 / 3 / 1)"
        ),
    )
    group.add_argument(
        "--cold-read",
        action="store_true",
        help=(
            "what this artifact says about itself, with no document open "
            "(docs/self-describing.md §2): one row per claim, each CHECKABLE, "
            "CHECKABLE-WITH-A-KEY-THE-FILE-DOES-NOT-CONTAIN, "
            "READABLE-NOT-CHECKABLE, ABSENT or COULD-NOT-EVALUATE (exit 0 "
            "unless a row could not be evaluated, which is exit 1)"
        ),
    )
    parser.add_argument(
        "--keyring",
        metavar="PATH",
        help=(
            "the keyring the records were signed under "
            "(reg.chain.write_keyring). Without it no MAC is checked, which is "
            "a could-not-evaluate and not a pass — there is no default key and "
            "none is invented"
        ),
    )
    parser.add_argument(
        "--witness",
        metavar="PATH",
        help=(
            "the witness file whose key signed this artifact's chain heads "
            "(reg.commit.write_witness). Only read by --verify-chain. Without "
            "it the recorded heads are still checked against the artifact's own "
            "records — which is what catches a re-issued chain — but the "
            "signature over them is not, and that is a could-not-evaluate"
        ),
    )
    parser.add_argument(
        "--tamper",
        metavar="SPEC",
        help=(
            "CHAIN:SELECTOR:OP — alter one record in a COPY of the artifact and "
            "verify the copy, to show the walk can fail. CHAIN is declaration "
            "or verdict; SELECTOR is first, last, #N or a record id; OP is "
            "FIELD=VALUE or delete. Requires --verify-chain and --tamper-out. "
            "The artifact itself is never written to"
        ),
    )
    parser.add_argument(
        "--tamper-out",
        metavar="PATH",
        help=(
            "where the tampered copy goes. Required with --tamper, must not "
            "exist, and has no default: a path invented here could name a file "
            "somebody else's evidence is in"
        ),
    )
    parser.add_argument(
        "--tamper-resign",
        action="store_true",
        help=(
            "re-sign the altered record under its own party's key, so its MAC "
            "verifies again and the chain breaks at its successor instead. "
            "Needs --keyring"
        ),
    )
    return parser


def _number(raw: str, name: str) -> float:
    try:
        return float(raw)
    except ValueError:
        raise QueryError(
            f"{name} is {raw!r}, which is not a number. It is a "
            + ("distance in metres." if name.endswith("_M") else "time in seconds.")
        ) from None


def _dispatch(conn: sqlite3.Connection, args: argparse.Namespace) -> Answer:
    """The one place a CLI flag becomes a call. Refuses if none was given."""
    if args.separation_timeline is not None:
        return separation_timeline(conn, args.separation_timeline)
    if args.first_envelope_intersection is not None:
        return first_envelope_intersection(conn, args.first_envelope_intersection)
    if args.frames_at_risk is not None:
        entity, threshold = args.frames_at_risk
        return frames_at_risk(conn, entity, _number(threshold, "THRESHOLD_M"))
    if args.reachable_entities is not None:
        t_start, t_end = args.reachable_entities
        return reachable_entities(
            conn, _number(t_start, "T_START"), _number(t_end, "T_END")
        )
    if args.min_separation is not None:
        return min_separation(conn, args.min_separation)
    if args.time_of_closest_approach is not None:
        return time_of_closest_approach(conn, args.time_of_closest_approach)
    if args.did_contact_occur is not None:
        return did_contact_occur(conn, args.did_contact_occur)
    if args.reached_point is not None:
        x, y, t = args.reached_point
        return reached_point(
            conn, _number(x, "X_M"), _number(y, "Y_M"), _number(t, "T")
        )
    if args.declared_bound is not None:
        return declared_bound(conn, _number(args.declared_bound, "T"))
    if args.violations is not None:
        t_start, t_end = args.violations
        return violations(
            conn, (_number(t_start, "T_START"), _number(t_end, "T_END"))
        )
    if args.verdicts is not None:
        return verdicts(conn, args.verdicts)
    raise QueryError(
        "no query was named. Nothing is answered by default — a query layer "
        "that picked one for you would answer a question nobody asked.\n"
        + _list_text()
    )


def _verify_chain_cli(args: argparse.Namespace) -> int:
    """`--verify-chain`, and `--tamper` before it. Exit `0` / `3` / `1` / `2`."""
    from reg import chain, commit

    keyring = None
    if args.keyring is not None:
        try:
            keyring = chain.load_keyring(args.keyring)
        except chain.KeyringError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return EXIT_USAGE

    witness = None
    if args.witness is not None:
        try:
            witness = commit.load_witness(args.witness)
        except commit.CommitmentError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return EXIT_USAGE

    target = Path(args.artifact)
    if args.tamper is not None:
        if args.tamper_out is None:
            print(
                "error: --tamper needs --tamper-out PATH. The tampered copy has "
                "nowhere to go and this tool will not pick a path — the "
                "artifact is never written to, and a path invented here could "
                "name a file somebody else's evidence is in.",
                file=sys.stderr,
            )
            return EXIT_USAGE
        try:
            tampered = chain.tamper(
                target,
                args.tamper_out,
                args.tamper,
                keyring=keyring,
                resign=args.tamper_resign,
            )
        except (chain.TamperError, store.StoreError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return EXIT_USAGE
        print(tampered.describe())
        print()
        target = tampered.copy
    elif args.tamper_out is not None or args.tamper_resign:
        print(
            "error: --tamper-out and --tamper-resign say what to do with a "
            "tamper, and no --tamper was given. Refusing rather than ignoring "
            "them: a flag that is silently dropped reads as one that was "
            "applied.",
            file=sys.stderr,
        )
        return EXIT_USAGE

    try:
        conn = store.connect(target)
    except store.StoreError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    try:
        report = chain.verify_chain(conn, keyring)
        commitment_check = commit.verify_commitment(conn, witness)
    finally:
        conn.close()

    print(render_chain_report(report))
    print()
    print(render_commitment_check(commitment_check))
    exit_code = {
        chain.ChainState.VERIFIED: EXIT_OK,
        chain.ChainState.BROKEN: EXIT_BROKEN,
        chain.ChainState.COULD_NOT_EVALUATE: EXIT_COULD_NOT_EVALUATE,
    }[report.state]
    if commitment_check.state is commit.CommitmentState.INVALID:
        return EXIT_BROKEN
    return exit_code


def _incident_cli(args: argparse.Namespace) -> int:
    """`--incident T`. Exit `0` / `1` / `2` / `3`, and `3` outranks the rest."""
    from reg import chain

    if args.tamper is not None or args.tamper_out is not None or args.tamper_resign:
        print(
            "error: --tamper, --tamper-out and --tamper-resign belong to "
            "--verify-chain. An incident report over an artifact this command "
            "had just altered would be a report about a file nobody produced. "
            "Run --verify-chain --tamper to make the copy, then point "
            "--incident at the copy.",
            file=sys.stderr,
        )
        return EXIT_USAGE
    if args.witness is not None:
        print(
            "error: --witness belongs to --verify-chain. The incident report's "
            "integrity clause is the chain walk, and folding a commitment "
            "verdict into it would change what that clause has meant since "
            "issue #49. Run --verify-chain --witness for the commitment.",
            file=sys.stderr,
        )
        return EXIT_USAGE

    keyring = None
    if args.keyring is not None:
        try:
            keyring = chain.load_keyring(args.keyring)
        except chain.KeyringError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return EXIT_USAGE

    try:
        t_incident = _number(args.incident, "T")
    except QueryError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE

    try:
        conn = store.connect(Path(args.artifact))
    except store.StoreError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    try:
        report = incident_report(conn, t_incident, keyring)
    except QueryError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    finally:
        conn.close()

    print(render_incident(report))
    if report.integrity == chain.ChainState.BROKEN.value:
        return EXIT_BROKEN
    if not report.answered or not report.integrity_verified:
        return EXIT_COULD_NOT_EVALUATE
    return EXIT_OK


def _cold_read_cli(args: argparse.Namespace) -> int:
    """`--cold-read`. Exit `0` if every claim got a state, `1` if one could not."""
    try:
        conn = store.connect(Path(args.artifact))
    except store.StoreError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    try:
        report = cold_read(conn)
    finally:
        conn.close()
    print(render_cold_read(report))
    unevaluated = [
        row.claim for row in report.claims if row.state == COULD_NOT_EVALUATE
    ]
    return EXIT_COULD_NOT_EVALUATE if unevaluated else EXIT_OK


def main(argv: Sequence[str] | None = None) -> int:
    """Exit `0` answered, `1` could-not-evaluate, `2` refused, `3` chain broken."""
    args = _parser().parse_args(argv)

    if args.list:
        print(_list_text())
        return EXIT_OK

    if args.artifact is None:
        print(
            "error: an artifact is required. Every query here reads one file "
            "and nothing else.\n" + _list_text(),
            file=sys.stderr,
        )
        return EXIT_USAGE

    if args.verify_chain:
        return _verify_chain_cli(args)

    if args.incident is not None:
        return _incident_cli(args)

    stray = [
        flag
        for flag, given in (
            ("--keyring", args.keyring is not None),
            ("--witness", args.witness is not None),
            ("--tamper", args.tamper is not None),
            ("--tamper-out", args.tamper_out is not None),
            ("--tamper-resign", args.tamper_resign),
        )
        if given
    ]
    if stray:
        print(
            f"error: {', '.join(stray)} belong(s) to --verify-chain or "
            "--incident, neither of which was asked for. No scene query, no "
            "attestation query and no cold read reads a key, and --tamper "
            "exists to "
            "show the chain walk saying no — on its own it would alter a copy "
            "of an artifact and report nothing about the result. Refusing "
            "rather than ignoring them: a flag that is silently dropped reads "
            "as one that was applied.",
            file=sys.stderr,
        )
        return EXIT_USAGE

    if args.cold_read:
        return _cold_read_cli(args)

    try:
        conn = store.connect(Path(args.artifact))
    except store.StoreError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE

    try:
        answer = _dispatch(conn, args)
    except QueryError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    finally:
        conn.close()

    print(render(answer))
    return EXIT_OK if answer.answered else EXIT_COULD_NOT_EVALUATE


if __name__ == "__main__":
    sys.exit(main())
