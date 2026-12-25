"""The evidence graph: the incremental rule, the schema, and what both refuse."""

from __future__ import annotations

import ast
import getpass
import inspect
import platform
import sqlite3
import textwrap
from collections import Counter
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest
import shapely
from shapely.geometry import Point, Polygon
from shapely.ops import unary_union

from reg import graph, store
from reg.chain import (
    GENESIS_HASH,
    UNSIGNED_MAC,
    Keyring,
    MacState,
    chain_hash,
    write_keyring,
)
from reg.declare import Declaration, envelope_wkb, verify_declaration
from reg.enforce import (
    Acknowledgment,
    Verdict,
    computed_bound,
    sign_acknowledgment,
    sign_verdict,
    verify_acknowledgment,
    verify_verdict,
)
from reg.envelope import (
    compute_envelope,
    envelope_hash,
    envelope_layer,
    envelope_layer_basis,
    outer_envelope,
    outer_envelope_looseness,
    outer_radius,
)
from reg.graph import (
    HUMAN_ENTITY_ID,
    AttestationRecords,
    GraphBuildError,
    build,
)
from reg.identity import (
    DPIA_NONE,
    Disclosures,
    IdentityError,
    OperatorIdKind,
    RunIdentity,
    WorkerNotice,
    WorkerNoticeStatus,
)
from reg.kinematics import ORIGIN_FRAME, BaseFrame, link_polygons
from reg.scenarios import MOBILE_SCENARIOS, SCENARIOS
from reg.sim import provenance, simulate
from reg.stream import read_frames, write_frames
from reg.tolerances import (
    DISTANCE_TOL_M,
    TIME_BASE_MAX_RATE_HZ,
    TIME_TOL_S,
    distance_bucket,
    quantize_area,
    quantize_distance,
    quantize_time,
    simplify_geometry,
)
from reg.types import Obstacle, ProprioState, StateFrame, VelocitySource
from reg.world import DEMO_WORLD

BASIS = envelope_layer_basis(DEMO_WORLD.limits, None)

LIMITS = DEMO_WORLD.limits
HUMAN_RADIUS = DEMO_WORLD.human_radius

TEST_IDENTITY = RunIdentity.declare(
    run_start="2026-08-21T09:00:00Z",
    unit_id="unit-test-arm-1",
    operator_id="op-test",
)

IDENTITY_ARGV = [
    "--run-start",
    TEST_IDENTITY.run_start_text,
    "--unit-id",
    TEST_IDENTITY.unit_id,
    "--operator-id",
    TEST_IDENTITY.operator_id,
]

TEST_DISCLOSURES = Disclosures.declare(
    worker_notice="not-given",
    dpia_reference=DPIA_NONE,
    operator_id_kind="pseudonym",
)

DISCLOSURE_ARGV = [
    "--worker-notice",
    TEST_DISCLOSURES.worker_notice.text,
    "--dpia-reference",
    TEST_DISCLOSURES.dpia_reference,
    "--operator-id-kind",
    TEST_DISCLOSURES.operator_id_kind.value,
]

SIM_SEED = 0

DT = 0.02

OBSTACLE = Obstacle(entity_id="obs_a", kind="crate", cx=1.6, cy=1.2, radius=0.25)

_HASH_A = "a1" * 32
_HASH_B = "b2" * 32
_HASH_C = "c3" * 32
_HASH_D = "d4" * 32

_FAST = {"horizon": 0.1, "n_samples": 4, "seed": 0, "substep_dt": 0.05}

Q_HELD = (0.0, 0.0)
QD_HELD = (0.0, 0.0)


def _frame(frame_id: int, human_xy: tuple[float, float], q=Q_HELD, qd=QD_HELD):
    return StateFrame(
        t=frame_id * DT,
        q=np.array(q, dtype=float),
        qd=np.array(qd, dtype=float),
        human_pos=np.array(human_xy, dtype=float),
        human_vel=np.array([0.0, 0.0], dtype=float),
        base_vel=None,
        base_pose=None,
        objects=(OBSTACLE,),
    )


def _write_stream(
    path: Path, frames, *, scenario: str | None = "contact"
) -> Path:
    """Write a synthetic stream through `reg.stream`, not by hand."""
    comments = [] if scenario is None else ["reg-sim provenance v1", f"scenario={scenario}", "seed=0"]
    return write_frames(frames, path, comments=comments)


def _held_stream(path: Path, n_frames: int, human_xy=(2.0, 0.0)) -> Path:
    """`n_frames` in which absolutely nothing changes."""
    return _write_stream(path, [_frame(i, human_xy) for i in range(n_frames)])


def _build(csv: Path, out: Path, **overrides):
    params = {
        "identity": TEST_IDENTITY,
        "disclosures": TEST_DISCLOSURES,
        **_FAST,
        **overrides,
    }
    return build(csv, out, LIMITS, human_radius=HUMAN_RADIUS, **params)


def _conn(path: Path) -> sqlite3.Connection:
    """An open artifact. The caller closes it, or lets the test process do it."""
    return store.connect(path)


def _edges(path: Path, **filters) -> list[sqlite3.Row]:
    conn = store.connect(path)
    try:
        return store.read_edges(conn, **filters)
    finally:
        conn.close()


def _scenario_stream(scn, dt: float, path: Path) -> Path:
    """One scenario's stream at a stated frame period. The same run, resampled."""
    scn = replace(scn, dt=dt)
    return write_frames(scn.states(SIM_SEED), path, comments=provenance(scn, SIM_SEED))


def _envelope_digests(frames) -> list[str]:
    """The envelope's identity at each frame, computed the way `build` does."""
    return [
        envelope_hash(simplify_geometry(compute_envelope(f.proprio(), LIMITS, **_FAST)))
        for f in frames
    ]


@pytest.mark.parametrize("n_frames", [6, 25, 120])
def test_edge_rows_do_not_grow_with_frame_count(tmp_path: Path, n_frames: int) -> None:
    """The incremental principle, tested directly. THIS IS CLAIM 1."""
    csv = _held_stream(tmp_path / f"held_{n_frames}.csv", n_frames)
    result = _build(csv, tmp_path / f"held_{n_frames}.sqlite")

    assert result.frames == n_frames
    assert result.edges == {
        "HAS_ENVELOPE": 1,
        "INTERSECTS": 0,
        "SEPARATION": 2,
        "CONTACT": 0,
        "DECLARED": 0,
        "ADJUDICATED": 0,
        "ENFORCED": 0,
        "ACKNOWLEDGED": 0,
        "FOLLOWS": 0,
    }
    assert result.nodes == {
        "Envelope": 1,
        "RobotConfig": 1,
        "Entity": 2,
        "Occurrence": 4,
        "Declaration": 0,
        "Verdict": 0,
        "Acknowledgment": 0,
    }


@pytest.mark.parametrize("n_frames", [12, 24, 240])
def test_node_rows_do_not_grow_with_frame_count(tmp_path: Path, n_frames: int) -> None:
    """The same invariant one level down, on the case that used to fail it."""
    frames = _creep_frames(n_frames, lambda i: (2.4, 0.0))
    assert len(set(_envelope_digests(frames))) == n_frames, (
        "precondition failed: the envelope did not change every frame, so this "
        "is the held-still case again and says nothing about issue #29."
    )
    csv = _write_stream(tmp_path / f"creep_{n_frames}.csv", frames)
    result = _build(csv, tmp_path / f"creep_{n_frames}.sqlite")

    assert result.frames == n_frames
    assert result.nodes == {
        "Envelope": 2,
        "RobotConfig": 2,
        "Entity": 2,
        "Occurrence": 4,
        "Declaration": 0,
        "Verdict": 0,
        "Acknowledgment": 0,
    }
    assert result.edges == {
        "HAS_ENVELOPE": 2,
        "INTERSECTS": 0,
        "SEPARATION": 2,
        "CONTACT": 0,
        "DECLARED": 0,
        "ADJUDICATED": 0,
        "ENFORCED": 0,
        "ACKNOWLEDGED": 0,
        "FOLLOWS": 0,
    }


@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_node_rows_are_sub_linear_for_every_fixture(tmp_path: Path, name: str) -> None:
    """Every fixture, sampled twice as fast: same trajectory, twice the frames."""
    scn = SCENARIOS[name]
    coarse = _scenario_stream(scn, scn.dt, tmp_path / f"{name}_coarse.csv")
    fine = _scenario_stream(scn, scn.dt / 2.0, tmp_path / f"{name}_fine.csv")

    a = build(
        coarse,
        tmp_path / f"{name}_coarse.sqlite",
        scn.world.limits,
        identity=TEST_IDENTITY,
        disclosures=TEST_DISCLOSURES,
        human_radius=scn.world.human_radius,
        **_FAST,
    )
    b = build(
        fine,
        tmp_path / f"{name}_fine.sqlite",
        scn.world.limits,
        identity=TEST_IDENTITY,
        disclosures=TEST_DISCLOSURES,
        human_radius=scn.world.human_radius,
        **_FAST,
    )

    assert b.frames == 2 * a.frames - 1, (
        "precondition failed: halving dt did not roughly double the frame count, "
        "so there is no frame-count increase to be sub-linear in."
    )
    total_a = sum(a.nodes.values())
    total_b = sum(b.nodes.values())
    frame_growth = b.frames / a.frames
    node_growth = total_b / total_a
    assert node_growth < frame_growth, (
        f"{name}: {total_a} nodes at {a.frames} frames and {total_b} at "
        f"{b.frames} — {node_growth:.2f}x for {frame_growth:.2f}x more frames. "
        "The node count is tracking the frame count, which is the linearity "
        "issue #29 exists to remove."
    )
    assert b.nodes["Envelope"] / a.nodes["Envelope"] < frame_growth, (
        f"{name}: {a.nodes['Envelope']} envelope rows at {a.frames} frames and "
        f"{b.nodes['Envelope']} at {b.frames}."
    )


def test_the_single_interval_spans_the_whole_hold(tmp_path: Path) -> None:
    """Constant row count is only compression if the interval still covers the"""
    n_frames = 120
    csv = _held_stream(tmp_path / "held.csv", n_frames)
    _build(csv, tmp_path / "held.sqlite")

    for row in _edges(tmp_path / "held.sqlite"):
        assert row["t_start"] == pytest.approx(0.0)
        assert row["t_end"] == pytest.approx(quantize_time((n_frames - 1) * DT))


def test_a_change_larger_than_the_tolerance_is_not_collapsed(tmp_path: Path) -> None:
    """THE NEGATIVE TEST. Feed the incremental rule the condition it guards"""
    switch = 10
    n_frames = 20
    near, far = (1.6, 0.0), (2.4, 0.0)
    frames = [
        _frame(i, near if i < switch else far) for i in range(n_frames)
    ]
    csv = _write_stream(tmp_path / "step.csv", frames)
    _build(csv, tmp_path / "step.sqlite")

    rows = _edges(tmp_path / "step.sqlite", edge_type="SEPARATION", dst_id=HUMAN_ENTITY_ID)
    assert len(rows) == 2, (
        "the human moved 0.8 m, which is 80 quanta; the separation edge must "
        "have been closed and a new one opened, not extended."
    )
    assert abs(rows[0]["min_distance"] - rows[1]["min_distance"]) > DISTANCE_TOL_M

    assert rows[0]["t_start"] == pytest.approx(0.0)
    assert rows[0]["t_end"] == pytest.approx(quantize_time((switch - 1) * DT))
    assert rows[1]["t_start"] == pytest.approx(quantize_time(switch * DT))
    assert rows[1]["t_end"] == pytest.approx(quantize_time((n_frames - 1) * DT))


def test_a_drift_inside_one_quantum_extends_the_edge(tmp_path: Path) -> None:
    """The positive half of the same rule: sub-quantum drift must not emit a row."""
    drift = 1e-5
    a, b = (2.0, 0.0), (2.0 + drift, 0.0)
    body = unary_union(link_polygons(np.array(Q_HELD), LIMITS, ORIGIN_FRAME))
    buckets = {
        distance_bucket(
            body.distance(simplify_geometry(Point(*xy).buffer(HUMAN_RADIUS)))
        )
        for xy in (a, b)
    }
    assert len(buckets) == 1, (
        "precondition failed: the two human positions do not share a distance "
        "bucket, so this test cannot say anything about sub-quantum drift."
    )

    frames = [_frame(i, a if i % 2 else b) for i in range(20)]
    csv = _write_stream(tmp_path / "drift.csv", frames)
    _build(csv, tmp_path / "drift.sqlite")

    rows = _edges(
        tmp_path / "drift.sqlite", edge_type="SEPARATION", dst_id=HUMAN_ENTITY_ID
    )
    assert len(rows) == 1


def test_an_interval_is_an_interval_of_the_relationship_not_the_envelope(
    tmp_path: Path,
) -> None:
    """A relationship edge extends across frames in which the envelope changed."""
    n_frames = 12
    frames = [
        _frame(i, (2.0, 0.0), q=(1e-6 * i, 0.0), qd=(0.0, 0.0))
        for i in range(n_frames)
    ]
    assert len(set(_envelope_digests(frames))) == n_frames, (
        "precondition failed: the envelope did not change every frame, so this "
        "test says nothing about relationships outliving envelopes."
    )
    csv = _write_stream(tmp_path / "creep.csv", frames)
    out = tmp_path / "creep.sqlite"
    _build(csv, out)

    assert len(_edges(out, edge_type="SEPARATION")) == 2


def test_a_relationship_that_stops_holding_does_not_extend(tmp_path: Path) -> None:
    """An interval must end when the relationship ends, not run to the last frame."""
    switch = 8
    n_frames = 16
    inside, outside = (0.6, 0.0), (2.4, 0.0)
    frames = [_frame(i, inside if i < switch else outside) for i in range(n_frames)]
    csv = _write_stream(tmp_path / "leave.csv", frames)
    _build(csv, tmp_path / "leave.sqlite")

    rows = _edges(
        tmp_path / "leave.sqlite", edge_type="INTERSECTS", dst_id=HUMAN_ENTITY_ID
    )
    assert rows, "precondition failed: the human never intersected the envelope"
    assert max(r["t_end"] for r in rows) < quantize_time((n_frames - 1) * DT)
    assert max(r["t_end"] for r in rows) == pytest.approx(
        quantize_time((switch - 1) * DT)
    )


def test_contact_is_recorded_as_an_interval_and_ends(tmp_path: Path) -> None:
    """`CONTACT` has no metric, so it extends for exactly as long as it holds."""
    n_frames = 12
    touching, clear = (0.5, 0.0), (2.4, 0.0)
    frames = [_frame(i, touching if 3 <= i < 7 else clear) for i in range(n_frames)]
    csv = _write_stream(tmp_path / "contact.csv", frames)
    _build(csv, tmp_path / "contact.sqlite")

    rows = _edges(
        tmp_path / "contact.sqlite", edge_type="CONTACT", dst_id=HUMAN_ENTITY_ID
    )
    assert len(rows) == 1
    assert rows[0]["t_start"] == pytest.approx(quantize_time(3 * DT))
    assert rows[0]["t_end"] == pytest.approx(quantize_time(6 * DT))
    assert rows[0]["min_distance"] is None  # CONTACT carries no metric


def test_every_edge_has_a_non_backwards_interval(tmp_path: Path) -> None:
    frames = [_frame(i, (2.4 - 0.1 * i, 0.0)) for i in range(15)]
    csv = _write_stream(tmp_path / "walk.csv", frames)
    _build(csv, tmp_path / "walk.sqlite")

    rows = _edges(tmp_path / "walk.sqlite")
    assert rows
    for row in rows:
        assert row["t_end"] >= row["t_start"]


def test_every_edge_carries_the_layer_its_type_implies(tmp_path: Path) -> None:
    """Claim 3 is a query over this column; an untagged edge is unusable."""
    frames = [_frame(i, (2.4 - 0.1 * i, 0.0)) for i in range(15)]
    csv = _write_stream(tmp_path / "walk.csv", frames)
    _build(csv, tmp_path / "walk.sqlite")

    rows = _edges(tmp_path / "walk.sqlite")
    assert rows
    for row in rows:
        assert row["layer"] in ("A", "B")
        assert row["layer"] in store.possible_layers(row["type"])
    assert {r["type"] for r in rows if r["layer"] == "A"} == {"HAS_ENVELOPE"}
    assert {r["type"] for r in rows if r["layer"] == "B"} <= {
        "INTERSECTS",
        "SEPARATION",
        "CONTACT",
    }


def test_layer_b_is_exactly_the_entity_naming_edges(tmp_path: Path) -> None:
    """The vocabulary itself, independent of any run. A new edge type added"""
    _assert_edge_vocabulary_layers()
    _assert_a_room_frame_pose_is_layer_b(tmp_path)


def _assert_edge_vocabulary_layers() -> None:
    """The `EDGE_SPECS` half of the test above."""
    varies_with_provenance = {"HAS_ENVELOPE"}
    for edge_type, spec in store.EDGE_SPECS.items():
        layers = store.possible_layers(edge_type)
        if "Entity" in (spec.src_kind, spec.dst_kind):
            assert layers == {"B"}, (
                f"{edge_type} touches {spec.src_kind}->{spec.dst_kind} but may "
                f"be layer {sorted(layers)}. An edge naming an entity depends on "
                "perception, with no case in which it does not."
            )
        elif edge_type in varies_with_provenance:
            assert layers == {"A", "B"}, (
                f"{edge_type} is the edge type whose layer follows Limits.source "
                f"rather than its type, but it may only be {sorted(layers)}."
            )
        else:
            assert layers == {"A"}, (
                f"{edge_type} names no entity and is not in "
                f"{sorted(varies_with_provenance)}, so it is Layer A and only "
                f"Layer A — it may be {sorted(layers)}. A type whose layer varies "
                "needs a reason recorded, not a widened set."
            )


def _unsigned_declaration() -> Declaration:
    """A syntactically valid declaration, unsigned. The store holds no keys."""
    return Declaration(
        declaration_id="dec_posed_0",
        seq=0,
        t_issued=0.0,
        horizon=0.2,
        action_class="hold",
        declared_envelope=envelope_wkb(Point(0.0, 0.0).buffer(0.4)),
        prev_hash=GENESIS_HASH,
        mac=UNSIGNED_MAC,
    )


def _posed_artifact(path: Path) -> sqlite3.Connection:
    """A hand-built store holding one bolted config and one that states a pose."""
    conn = store.create(path, record_tables=True)
    poses = (("cfg_bolted", None), ("cfg_posed", "1.200000,-0.400000,0.300000"))
    for config_id, pose in poses:
        store.insert_robot_config(
            conn,
            config_id,
            "0.000000,0.000000",
            "0.000000,0.000000",
            base_pose=pose,
            base_pose_source=None if pose is None else "localized",
        )
    for envelope_id, config_id, digest in (
        ("env_bolted", "cfg_bolted", _HASH_A),
        ("env_posed", "cfg_posed", _HASH_B),
    ):
        store.insert_envelope(
            conn,
            envelope_id,
            envelope_hash=digest,
            area=0.25,
            geometry=Point(0.0, 0.0).buffer(0.5),
            config_id=config_id,
            horizon=0.2,
            source="computed",
            outer_area=0.5,
            outer_radius=0.95,
            outer_geometry=Point(0.0, 0.0).buffer(0.95),
        )
    return conn


def _assert_a_room_frame_pose_is_layer_b(tmp_path: Path) -> None:
    """The case `EDGE_SPECS` cannot express, with its negative."""
    conn = _posed_artifact(tmp_path / "posed.sqlite")
    try:
        assert store.open_edge(
            conn,
            "HAS_ENVELOPE",
            "cfg_bolted",
            "env_bolted",
            0.0,
            layer="A",
            basis=BASIS,
        )

        with pytest.raises(store.StoreError, match="base_pose") as excinfo:
            store.open_edge(
                conn,
                "HAS_ENVELOPE",
                "cfg_posed",
                "env_posed",
                0.0,
                layer="A",
                basis=BASIS,
            )
        message = str(excinfo.value)
        assert "cfg_posed" in message, message
        assert "Layer A" in message or "layer 'A'" in message, message

        assert store.open_edge(
            conn,
            "HAS_ENVELOPE",
            "cfg_posed",
            "env_posed",
            0.0,
            layer="B",
            basis=BASIS,
        )

        declaration = _unsigned_declaration()
        store.insert_declaration(conn, declaration)
        with pytest.raises(store.StoreError, match="base_pose") as refusal:
            store.open_edge(
                conn, "DECLARED", declaration.declaration_id, "env_posed", 0.0
            )
        assert "refused rather than relabelled" in str(refusal.value)
        # The control again: the same edge over the bolted region is written.
        assert store.open_edge(
            conn, "DECLARED", declaration.declaration_id, "env_bolted", 0.0
        )
    finally:
        conn.close()


def test_geometry_round_trips_through_wkb(tmp_path: Path) -> None:
    """Stored geometry must come back as the geometry that was stored."""
    csv = _held_stream(tmp_path / "held.csv", 6)
    out = tmp_path / "held.sqlite"
    _build(csv, out)

    expected_envelope = simplify_geometry(
        compute_envelope(
            _frame(0, (2.0, 0.0)).proprio(),
            LIMITS,
            horizon=_FAST["horizon"],
            n_samples=_FAST["n_samples"],
            seed=_FAST["seed"],
            substep_dt=_FAST["substep_dt"],
        )
    )
    expected_obstacle = simplify_geometry(
        Point(OBSTACLE.cx, OBSTACLE.cy).buffer(OBSTACLE.radius)
    )

    conn = store.connect(out)
    try:
        envelope_row = conn.execute("SELECT * FROM envelope").fetchone()
        entity_row = _entity_row(conn, OBSTACLE.entity_id)
        human_row = _entity_row(conn, HUMAN_ENTITY_ID)
    finally:
        conn.close()

    stored = store.from_wkb(envelope_row["geometry_wkb"])
    assert shapely.equals_exact(stored, expected_envelope, tolerance=0.0)
    assert store.from_wkb(entity_row["geometry_wkb"]).equals(expected_obstacle)

    assert human_row["geometry_wkb"] is None
    assert human_row["is_static"] == 0


def test_the_artifact_records_what_produced_it(tmp_path: Path) -> None:
    """docs/lossiness.md Retained #10. Determinism is only checkable if the"""
    csv = _held_stream(tmp_path / "held.csv", 6)
    out = tmp_path / "held.sqlite"
    _build(csv, out)

    conn = store.connect(out)
    try:
        meta = store.all_meta(conn)
    finally:
        conn.close()

    assert meta["schema_version"] == str(store.SCHEMA_VERSION)
    assert float(meta["tolerance_distance_tol_m"]) == DISTANCE_TOL_M
    assert float(meta[store.META_FRAME_PERIOD]) == pytest.approx(DT)
    assert int(meta["envelope_n_samples"]) == _FAST["n_samples"]
    assert float(meta["human_radius_m"]) == HUMAN_RADIUS
    assert meta["human_entity_id"] == HUMAN_ENTITY_ID
    assert "scenario=contact" in meta["source_provenance"]
    # Nothing that varies between two runs of the same command may be in here.
    assert not any(str(tmp_path) in value for value in meta.values())


def test_a_stream_with_no_provenance_leaves_the_key_absent(tmp_path: Path) -> None:
    """Silence is a could-not-evaluate, never an empty string that reads as a"""
    csv = _write_stream(
        tmp_path / "bare.csv", [_frame(i, (2.0, 0.0)) for i in range(4)], scenario=None
    )
    out = tmp_path / "bare.sqlite"
    _build(csv, out)

    conn = store.connect(out)
    try:
        assert store.get_meta(conn, "source_provenance") is None
    finally:
        conn.close()


def test_the_artifact_records_the_environment_that_computed_its_geometry(
    tmp_path: Path,
) -> None:
    """Every key in the buildinfo, present and read off *this* interpreter."""
    csv = _held_stream(tmp_path / "held.csv", 6)
    out = tmp_path / "held.sqlite"
    _build(csv, out)

    conn = store.connect(out)
    try:
        recorded = graph.recorded_environment(conn)
    finally:
        conn.close()

    assert list(recorded) == list(store.ENVIRONMENT_KEYS)
    assert all(value.strip() for value in recorded.values())
    assert recorded[store.META_ENV_SHAPELY] == shapely.__version__
    assert recorded[store.META_ENV_GEOS] == ".".join(
        str(part) for part in shapely.geos_version
    )
    assert recorded[store.META_ENV_NUMPY] == np.__version__
    assert recorded[store.META_ENV_PYTHON] == platform.python_version()
    assert recorded[store.META_ENV_PLATFORM_SYSTEM] == platform.system()
    assert recorded[store.META_ENV_PLATFORM_MACHINE] == platform.machine()
    assert recorded == store.build_environment()


def test_two_builds_on_one_machine_record_the_same_environment(
    tmp_path: Path,
) -> None:
    """The buildinfo is a function of the machine, not of the run."""
    csv = _held_stream(tmp_path / "held.csv", 6)
    a, b = tmp_path / "a.sqlite", tmp_path / "b.sqlite"
    _build(csv, a)
    _build(csv, b)

    conns = [store.connect(a), store.connect(b)]
    try:
        first, second = (graph.recorded_environment(c) for c in conns)
    finally:
        for c in conns:
            c.close()
    assert first == second


def test_the_environment_names_no_hostname_path_or_user(tmp_path: Path) -> None:
    """The minimise rule, as a negative."""
    csv = _held_stream(tmp_path / "held.csv", 6)
    out = tmp_path / "held.sqlite"
    _build(csv, out)

    conn = store.connect(out)
    try:
        recorded = graph.recorded_environment(conn)
    finally:
        conn.close()

    try:
        user = getpass.getuser()
    except (OSError, KeyError):
        user = ""
    values = set(recorded.values())
    for leaked in (platform.node(), str(tmp_path), user):
        if leaked:
            assert leaked not in values


def _forget_meta(path: Path, *keys: str) -> None:
    """Delete `keys` from an artifact's meta table, behind reg's back."""
    conn = sqlite3.connect(path)
    try:
        conn.executemany("DELETE FROM meta WHERE key = ?", [(k,) for k in keys])
        conn.commit()
    finally:
        conn.close()


def test_an_artifact_stating_no_environment_is_a_could_not_evaluate(
    tmp_path: Path,
) -> None:
    """The negative. An absent buildinfo never resolves to the reader's own."""
    csv = _held_stream(tmp_path / "held.csv", 6)
    out = tmp_path / "held.sqlite"
    _build(csv, out)
    _forget_meta(out, *store.ENVIRONMENT_KEYS)

    conn = store.connect(out)
    try:
        with pytest.raises(graph.GraphQueryError) as excinfo:
            graph.recorded_environment(conn)
    finally:
        conn.close()
    assert store.META_ENV_GEOS in str(excinfo.value)


def test_an_artifact_stating_part_of_an_environment_is_a_could_not_evaluate(
    tmp_path: Path,
) -> None:
    """Five keys of six is not five sixths of an answer."""
    csv = _held_stream(tmp_path / "held.csv", 6)
    out = tmp_path / "held.sqlite"
    _build(csv, out)
    _forget_meta(out, store.META_ENV_GEOS)

    conn = store.connect(out)
    try:
        with pytest.raises(graph.GraphQueryError) as excinfo:
            graph.recorded_environment(conn)
    finally:
        conn.close()
    message = str(excinfo.value)
    assert store.META_ENV_GEOS in message
    assert store.META_ENV_SHAPELY in message  # what it *does* state, so a reader
    # can see the block is partial rather than absent.


def test_an_empty_environment_value_is_refused_rather_than_returned(
    tmp_path: Path,
) -> None:
    """An empty machine compares unequal to every environment on earth."""
    csv = _held_stream(tmp_path / "held.csv", 6)
    out = tmp_path / "held.sqlite"
    _build(csv, out)
    raw = sqlite3.connect(out)
    try:
        raw.execute(
            "UPDATE meta SET value = '' WHERE key = ?",
            (store.META_ENV_PLATFORM_MACHINE,),
        )
        raw.commit()
    finally:
        raw.close()

    conn = store.connect(out)
    try:
        with pytest.raises(graph.GraphQueryError) as excinfo:
            graph.recorded_environment(conn)
    finally:
        conn.close()
    assert store.META_ENV_PLATFORM_MACHINE in str(excinfo.value)


def test_a_build_whose_interpreter_cannot_name_its_machine_refuses(
    tmp_path: Path, monkeypatch
) -> None:
    """No environment value is ever synthesised. `platform.machine()` returns an"""
    monkeypatch.setattr(platform, "machine", lambda: "")
    csv = _held_stream(tmp_path / "held.csv", 6)
    out = tmp_path / "held.sqlite"

    with pytest.raises(store.StoreError) as excinfo:
        _build(csv, out)
    message = str(excinfo.value)
    assert store.META_ENV_PLATFORM_MACHINE in message
    assert "platform.machine()" in message
    assert not out.exists()


def test_a_build_whose_environment_probe_raises_refuses_and_says_what_asked(
    tmp_path: Path, monkeypatch
) -> None:
    """The other half of the same rule: a probe that raises is a"""

    def _no_version() -> str:
        raise RuntimeError("no GEOS here")

    monkeypatch.setattr(store, "_geos_version_text", _no_version)
    csv = _held_stream(tmp_path / "held.csv", 6)
    out = tmp_path / "held.sqlite"

    with pytest.raises(store.StoreError) as excinfo:
        _build(csv, out)
    message = str(excinfo.value)
    assert store.META_ENV_GEOS in message
    assert "shapely.geos_version" in message
    assert "no GEOS here" in message
    assert not out.exists()


def test_a_geos_version_this_build_cannot_name_is_refused(monkeypatch) -> None:
    """`shapely.geos_version` is a three-part tuple, and the one thing that must"""
    monkeypatch.setattr(shapely, "geos_version", "3.13.1")
    with pytest.raises(store.StoreError) as excinfo:
        store.build_environment()
    assert "shapely.geos_version" in str(excinfo.value)


def test_two_builds_of_one_stream_are_byte_identical(tmp_path: Path) -> None:
    """Determinism is non-negotiable (AGENTS.md rule 2). CI compares two runs."""
    csv = _held_stream(tmp_path / "held.csv", 20)
    a, b = tmp_path / "a.sqlite", tmp_path / "b.sqlite"
    _build(csv, a)
    _build(csv, b)
    assert a.read_bytes() == b.read_bytes()


def test_two_builds_of_a_moving_stream_are_byte_identical(tmp_path: Path) -> None:
    """The held-still stream never exercises the writes `GEOMETRY_RETENTION`"""
    inside, outside = (0.55, 0.0), (2.4, 0.0)
    frames = _creep_frames(12, lambda i: inside if 3 <= i <= 6 else outside)
    csv = _write_stream(tmp_path / "creep.csv", frames)
    a, b = tmp_path / "a.sqlite", tmp_path / "b.sqlite"
    _build(csv, a)
    _build(csv, b)
    assert a.read_bytes() == b.read_bytes()


def test_building_over_an_existing_artifact_replaces_it(tmp_path: Path) -> None:
    """Merging into a stale schema would describe two runs at once."""
    out = tmp_path / "out.sqlite"
    short = _held_stream(tmp_path / "short.csv", 6)
    long_stream = _write_stream(
        tmp_path / "long.csv", [_frame(i, (2.4 - 0.05 * i, 0.0)) for i in range(12)]
    )
    _build(long_stream, out)
    result = _build(short, out)
    assert result.edges["SEPARATION"] == 2


def test_a_one_frame_stream_is_refused(tmp_path: Path) -> None:
    """Without a frame period the artifact cannot state the resolution its"""
    csv = _write_stream(tmp_path / "one.csv", [_frame(0, (2.0, 0.0))])
    with pytest.raises(GraphBuildError, match="frame period"):
        _build(csv, tmp_path / "one.sqlite")


def test_a_non_uniform_frame_period_is_refused(tmp_path: Path) -> None:
    """`TIME_TOL_S` is a quantum, not a promise of resolution. A stream with no"""
    frames = [
        _frame(0, (2.0, 0.0)),
        _frame(1, (2.0, 0.0)),
        StateFrame(
            t=1.0,  # a 0.96 s gap where the rest are 0.02 s
            q=np.array(Q_HELD),
            qd=np.array(QD_HELD),
            human_pos=np.array([2.0, 0.0]),
            human_vel=np.array([0.0, 0.0]),
            base_vel=None,
            base_pose=None,
            objects=(OBSTACLE,),
        ),
    ]
    csv = _write_stream(tmp_path / "jitter.csv", frames)
    with pytest.raises(GraphBuildError, match="not uniform"):
        _build(csv, tmp_path / "jitter.sqlite")


def test_a_failed_build_leaves_no_artifact_behind(tmp_path: Path) -> None:
    """A half-written graph opens, queries, and answers every question after the"""
    csv = _held_stream(tmp_path / "held.csv", 6)
    out = tmp_path / "partial.sqlite"
    with pytest.raises(ValueError):
        _build(csv, out, n_samples=1)
    assert not out.exists()


def test_a_moving_obstacle_is_refused(tmp_path: Path) -> None:
    """The graph stores static geometry once. That collapse is only sound if the"""
    moved = Obstacle(entity_id="obs_a", kind="crate", cx=1.7, cy=1.2, radius=0.25)
    frames = [_frame(i, (2.0, 0.0)) for i in range(4)]
    frames[2] = StateFrame(
        t=frames[2].t,
        q=frames[2].q,
        qd=frames[2].qd,
        human_pos=frames[2].human_pos,
        human_vel=frames[2].human_vel,
        base_vel=None,
        base_pose=None,
        objects=(moved,),
    )
    csv = _write_stream(tmp_path / "moved.csv", frames)
    with pytest.raises(GraphBuildError, match="obstacle set changed"):
        _build(csv, tmp_path / "moved.sqlite")


def test_an_obstacle_named_like_the_human_is_refused(tmp_path: Path) -> None:
    """Two entities sharing an id merge two histories into an answer about"""
    clash = Obstacle(entity_id=HUMAN_ENTITY_ID, kind="crate", cx=1.6, cy=1.2, radius=0.25)
    frames = [
        StateFrame(
            t=i * DT,
            q=np.array(Q_HELD),
            qd=np.array(QD_HELD),
            human_pos=np.array([2.0, 0.0]),
            human_vel=np.array([0.0, 0.0]),
            base_vel=None,
            base_pose=None,
            objects=(clash,),
        )
        for i in range(4)
    ]
    csv = _write_stream(tmp_path / "clash.csv", frames)
    with pytest.raises(GraphBuildError, match="already uses the entity id"):
        _build(csv, tmp_path / "clash.sqlite")


@pytest.mark.parametrize("bad_radius", [0.0, -0.25])
def test_a_non_positive_human_radius_is_refused(
    tmp_path: Path, bad_radius: float
) -> None:
    """A human of no extent can never contact anything, so every contact"""
    csv = _held_stream(tmp_path / "held.csv", 4)
    with pytest.raises(GraphBuildError, match="human_radius"):
        build(
            csv,
            tmp_path / "held.sqlite",
            LIMITS,
            identity=TEST_IDENTITY,
            disclosures=TEST_DISCLOSURES,
            human_radius=bad_radius,
            **_FAST,
        )


def test_human_radius_has_no_default() -> None:
    """It is not a column in the raw stream, so there is no correct guess."""
    with pytest.raises(TypeError, match="human_radius"):
        build("nowhere.csv", "nowhere.sqlite", LIMITS)  # type: ignore[call-arg]


@pytest.fixture()
def seeded(tmp_path: Path):
    """A store with one node of each kind, so edge tests have endpoints."""
    conn = store.create(tmp_path / "store.sqlite", record_tables=True)
    store.insert_robot_config(
        conn,
        "cfg_0",
        "0.000000,0.000000",
        "0.000000,0.000000",
        base_pose=None,
        base_pose_source=None,
    )
    store.insert_envelope(
        conn,
        "env_0",
        envelope_hash=_HASH_A,
        area=0.25,
        geometry=Point(0.0, 0.0).buffer(0.5),
        config_id="cfg_0",
        horizon=0.2,
        source="computed",
        outer_area=0.5,
        outer_radius=0.95,
        outer_geometry=Point(0.0, 0.0).buffer(0.95),
    )
    store.insert_entity(conn, "obs_a", "crate", geometry=Point(2.0, 0.0).buffer(0.25))
    yield conn
    conn.close()


def test_a_backwards_interval_is_refused(seeded) -> None:
    with pytest.raises(store.StoreError, match="backwards"):
        store.open_edge(
            seeded,
            "HAS_ENVELOPE",
            "cfg_0",
            "env_0",
            1.0,
            t_end=0.5,
            layer="A",
            basis=BASIS,
        )


def test_the_schema_itself_refuses_a_backwards_interval(seeded) -> None:
    """Not only the Python guard: an interval that runs backwards matches no"""
    with pytest.raises(sqlite3.IntegrityError):
        seeded.execute(
            "INSERT INTO edge (type, layer, src_kind, src_key, dst_kind, "
            "dst_key, t_start, t_end) VALUES "
            "('HAS_ENVELOPE','A','RobotConfig',?,'Envelope',?, 1.0, 0.0)",
            (store.node_key(seeded, "cfg_0"), store.node_key(seeded, "env_0")),
        )


def test_the_schema_refuses_an_untagged_layer(seeded) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        seeded.execute(
            "INSERT INTO edge (type, layer, src_kind, src_key, dst_kind, "
            "dst_key, t_start, t_end) VALUES "
            "('HAS_ENVELOPE','?','RobotConfig',?,'Envelope',?, 0.0, 1.0)",
            (store.node_key(seeded, "cfg_0"), store.node_key(seeded, "env_0")),
        )


def test_extending_an_edge_backwards_is_refused(seeded) -> None:
    edge_id = store.open_edge(
        seeded, "HAS_ENVELOPE", "cfg_0", "env_0", 0.0, layer="A", basis=BASIS
    )
    store.extend_edge(seeded, edge_id, 2.0)
    with pytest.raises(store.StoreError, match="backwards"):
        store.extend_edge(seeded, edge_id, 1.0)


def test_an_unknown_edge_type_is_refused(seeded) -> None:
    """Not a default layer and not a silent skip: adding an edge type is a"""
    with pytest.raises(store.StoreError, match="not an edge type"):
        store.layer_of("CONTAINS")
    with pytest.raises(store.StoreError, match="not an edge type"):
        store.open_edge(seeded, "CONTAINS", "cfg_0", "env_0", 0.0)


def test_a_missing_metric_is_refused(seeded) -> None:
    """An INTERSECTS with a NULL overlap_area compares false against every"""
    with pytest.raises(store.StoreError, match="overlap_area"):
        store.open_edge(seeded, "INTERSECTS", "env_0", "obs_a", 0.0)
    with pytest.raises(store.StoreError, match="min_distance"):
        store.open_edge(seeded, "SEPARATION", "cfg_0", "obs_a", 0.0)


def test_a_metric_on_an_edge_that_does_not_carry_one_is_refused(seeded) -> None:
    with pytest.raises(store.StoreError, match="does not carry"):
        store.open_edge(
            seeded, "CONTACT", "cfg_0", "obs_a", 0.0, min_distance=0.5
        )


def test_an_edge_to_a_missing_node_is_refused(seeded) -> None:
    """A dangling reference returns nothing from every join, and nothing is"""
    with pytest.raises(store.StoreError, match="no Entity node"):
        store.open_edge(
            seeded, "SEPARATION", "cfg_0", "obs_nope", 0.0, min_distance=0.5
        )


def test_a_content_id_reused_for_different_contents_is_refused(seeded) -> None:
    """Node ids are content hashes. A collision would merge two histories."""
    with pytest.raises(store.StoreError, match="different"):
        store.insert_robot_config(
            seeded,
            "cfg_0",
            "9.999999,0.000000",
            "0.0,0.0",
            base_pose=None,
            base_pose_source=None,
        )


def test_reinserting_an_identical_node_is_a_no_op(seeded) -> None:
    store.insert_robot_config(
        seeded,
        "cfg_0",
        "0.000000,0.000000",
        "0.000000,0.000000",
        base_pose=None,
        base_pose_source=None,
    )
    assert seeded.execute("SELECT count(*) AS n FROM robot_config").fetchone()["n"] == 1


def test_storing_an_empty_geometry_is_refused(seeded) -> None:
    """Read back it is a region of no extent, which clears every intersection"""
    with pytest.raises(store.StoreError, match="empty"):
        store.to_wkb(Polygon())


def test_storing_an_invalid_geometry_is_refused(seeded) -> None:
    with pytest.raises(store.StoreError, match="invalid"):
        store.to_wkb(Polygon([(0, 0), (1, 1), (1, 0), (0, 1)]))


def test_an_out_of_vocabulary_envelope_source_is_refused(seeded) -> None:
    """An unrecognised source would make a clamped bound indistinguishable from"""
    with pytest.raises(store.StoreError, match="vocabulary"):
        store.insert_envelope(
            seeded,
            "env_1",
            envelope_hash=_HASH_B,
            area=0.25,
            geometry=Point(0.0, 0.0).buffer(0.5),
            config_id="cfg_0",
            horizon=0.2,
            source="guessed",
            outer_area=None,
            outer_radius=None,
            outer_geometry=None,
        )


def _envelope_rows(path: Path) -> list[sqlite3.Row]:
    """Every envelope row, with `envelope_id` and `config_id` resolved."""
    conn = store.connect(path)
    try:
        return list(
            conn.execute(
                "SELECT e.envelope_key AS envelope_key, "
                "n.node_id AS envelope_id, "
                "lower(hex(e.envelope_hash)) AS envelope_hash, "
                "e.area AS area, e.geometry_wkb AS geometry_wkb, "
                "e.config_key AS config_key, c.node_id AS config_id, "
                "e.horizon AS horizon, e.source AS source, "
                "e.outer_area AS outer_area, e.outer_radius AS outer_radius, "
                "e.outer_wkb AS outer_wkb "
                "FROM envelope e JOIN node n ON n.node_key = e.envelope_key "
                "LEFT JOIN node c ON c.node_key = e.config_key "
                "ORDER BY e.envelope_key"
            ).fetchall()
        )
    finally:
        conn.close()


def _entity_row(conn: sqlite3.Connection, entity_id: str) -> sqlite3.Row | None:
    """One entity row by its readable id, through `node` (issue #55)."""
    return conn.execute(
        "SELECT e.*, n.node_id AS entity_id FROM entity e "
        "JOIN node n ON n.node_key = e.entity_key WHERE n.node_id = ?",
        (entity_id,),
    ).fetchone()


def _frames_with_geometry(path: Path) -> set[int]:
    """Frame ids whose envelope row holds a polygon, via the HAS_ENVELOPE edges."""
    conn = store.connect(path)
    try:
        rows = conn.execute(
            "SELECT edge.t_start AS t_start, e.geometry_wkb AS geometry_wkb "
            "FROM edge JOIN envelope e ON e.envelope_key = edge.dst_key "
            "WHERE edge.type = 'HAS_ENVELOPE' ORDER BY edge.t_start"
        ).fetchall()
    finally:
        conn.close()
    return {
        int(round(row["t_start"] / DT))
        for row in rows
        if row["geometry_wkb"] is not None
    }


def _frames_with_envelope(path: Path) -> set[int]:
    """Frame ids the artifact retains an `Envelope` row for, via HAS_ENVELOPE."""
    conn = store.connect(path)
    try:
        rows = conn.execute(
            "SELECT t_start, t_end FROM edge WHERE type = 'HAS_ENVELOPE'"
        ).fetchall()
    finally:
        conn.close()
    return {
        frame_id
        for row in rows
        for frame_id in range(
            int(round(row["t_start"] / DT)), int(round(row["t_end"] / DT)) + 1
        )
    }


def _creep_frames(n_frames: int, human_at: Callable[[int], tuple[float, float]]):
    """A stream whose envelope changes materially every frame."""
    return [
        _frame(i, human_at(i), q=(1e-6 * i, 0.0), qd=(0.0, 0.0))
        for i in range(n_frames)
    ]


def _sliding_frames(n_frames: int):
    """A creeping arm with the human inside the envelope, sliding out of it."""
    return _creep_frames(n_frames, lambda i: (0.95 - 0.03 * i, 0.0))


def test_geometry_is_stored_only_at_transitions_and_the_ends(tmp_path: Path) -> None:
    """The rule, asserted as the exact set of frames it names."""
    n_frames = 12
    inside, outside = (0.55, 0.0), (2.4, 0.0)
    frames = _creep_frames(n_frames, lambda i: inside if 3 <= i <= 6 else outside)
    csv = _write_stream(tmp_path / "creep.csv", frames)
    out = tmp_path / "creep.sqlite"
    _build(csv, out)

    intersects = _edges(out, edge_type="INTERSECTS", dst_id=HUMAN_ENTITY_ID)
    assert len(intersects) == 1, (
        "precondition failed: the human was expected to intersect the envelope "
        "over exactly one interval, so that the transition frames are 3 and 6."
    )
    assert intersects[0]["t_start"] == pytest.approx(quantize_time(3 * DT))
    assert intersects[0]["t_end"] == pytest.approx(quantize_time(6 * DT))

    assert len(set(_envelope_digests(frames))) == n_frames, (
        "precondition failed: the envelope did not change every frame, so a "
        "single row could serve several of them and the frame a polygon belongs "
        "to would be ambiguous."
    )
    assert _frames_with_geometry(out) == {0, 3, 6, n_frames - 1}

    assert _frames_with_envelope(out) == {0, 3, 6, n_frames - 1}


def test_an_overlap_that_moves_a_quantum_is_not_a_transition(tmp_path: Path) -> None:
    """The rule counts *relationships* starting and ending, not edge rows."""
    n_frames = 12
    frames = _sliding_frames(n_frames)
    csv = _write_stream(tmp_path / "slide.csv", frames)
    out = tmp_path / "slide.sqlite"
    _build(csv, out)

    rows = _edges(out, edge_type="INTERSECTS", dst_id=HUMAN_ENTITY_ID)
    assert len(rows) > 2, (
        "precondition failed: the overlap area did not move enough quanta to "
        "reopen the INTERSECTS edge, so this test cannot distinguish the two "
        "readings of 'an edge starts or ends'."
    )
    assert rows[0]["t_start"] == pytest.approx(0.0), (
        "precondition failed: the human was expected to be inside the envelope "
        "from the first frame, so that no relationship begins mid-run."
    )
    assert max(r["t_end"] for r in rows) == pytest.approx(
        quantize_time((n_frames - 1) * DT)
    ), "precondition failed: the relationship ceased to hold before the run ended"

    assert _frames_with_geometry(out) == {0, n_frames - 1}


def test_the_outer_boundary_is_retained_exactly_where_the_geometry_is(
    tmp_path: Path,
) -> None:
    """The rule, as the coincidence of two sets over a run that has both kinds."""
    frames = _sliding_frames(12)
    csv = _write_stream(tmp_path / "slide.csv", frames)
    out = tmp_path / "slide.sqlite"
    _build(csv, out)

    rows = _envelope_rows(out)
    kept = [row for row in rows if row["geometry_wkb"] is not None]
    discarded = [row for row in rows if row["geometry_wkb"] is None]
    assert kept and discarded, (
        "precondition failed: this run has only one kind of envelope row, so "
        "the rule and 'a boundary everywhere' are indistinguishable on it."
    )
    for row in rows:
        expected = row["geometry_wkb"] is not None and row["outer_area"] is not None
        assert (row["outer_wkb"] is not None) is expected, str(row["envelope_id"])


def test_a_retained_boundary_is_the_outer_set_of_its_own_row(
    tmp_path: Path,
) -> None:
    """It is *this* frame's outer region, and it over-covers *this* frame's"""
    frames = _creep_frames(12, lambda i: (0.55, 0.0) if 3 <= i <= 6 else (2.4, 0.0))
    csv = _write_stream(tmp_path / "bracket.csv", frames)
    out = tmp_path / "bracket.sqlite"
    _build(csv, out)

    rows = [r for r in _envelope_rows(out) if r["outer_wkb"] is not None]
    assert rows, "precondition failed: this run retained no boundary at all"
    for row in rows:
        outer = store.from_wkb(row["outer_wkb"])
        inner = store.from_wkb(row["geometry_wkb"])
        assert quantize_area(outer.area) == pytest.approx(float(row["outer_area"]))
        assert outer.contains(inner), str(row["envelope_id"])


def test_a_row_the_rule_covers_and_carrying_no_boundary_is_refused(
    seeded,
) -> None:
    """THE FIRST NEGATIVE. The write is refused, not completed and reported."""
    with pytest.raises(store.StoreError, match="outer boundary"):
        store.insert_envelope(
            seeded,
            "env_covered_no_boundary",
            envelope_hash=_HASH_D,
            area=0.25,
            geometry=Point(0.0, 0.0).buffer(0.5),
            config_id="cfg_0",
            horizon=0.2,
            source="computed",
            outer_area=0.5,
            outer_radius=0.95,
            outer_geometry=None,
        )
    assert store.envelope_row(seeded, "env_covered_no_boundary") is None

    store.insert_envelope(
        seeded,
        "env_covered",
        envelope_hash=_HASH_D,
        area=0.25,
        geometry=Point(0.0, 0.0).buffer(0.5),
        config_id="cfg_0",
        horizon=0.2,
        source="computed",
        outer_area=0.5,
        outer_radius=0.95,
        outer_geometry=Point(0.0, 0.0).buffer(0.95),
    )
    with pytest.raises(sqlite3.IntegrityError):
        seeded.execute(
            "UPDATE envelope SET outer_wkb = NULL WHERE envelope_key = "
            "(SELECT node_key FROM node WHERE node_id = 'env_covered')"
        )


def test_a_row_the_rule_excludes_carries_no_boundary(seeded) -> None:
    """THE CRY-WOLF CONTROL, and the reason the first negative is not enough."""
    store.insert_envelope(
        seeded,
        "env_excluded",
        envelope_hash=_HASH_D,
        area=0.25,
        geometry=None,
        config_id="cfg_0",
        horizon=0.2,
        source="computed",
        outer_area=0.5,
        outer_radius=0.95,
        outer_geometry=None,
    )
    assert store.envelope_row(seeded, "env_excluded")["outer_wkb"] is None

    with pytest.raises(store.StoreError, match="keeps no inner polygon"):
        store.insert_envelope(
            seeded,
            "env_excluded_with_boundary",
            envelope_hash=_HASH_C,
            area=0.25,
            geometry=None,
            config_id="cfg_0",
            horizon=0.2,
            source="computed",
            outer_area=0.5,
            outer_radius=0.95,
            outer_geometry=Point(0.0, 0.0).buffer(0.95),
        )
    with pytest.raises(store.StoreError, match="no outer_area beside it"):
        store.insert_envelope(
            seeded,
            "env_declared_with_boundary",
            envelope_hash=_HASH_C,
            area=0.25,
            geometry=Point(0.0, 0.0).buffer(0.5),
            config_id="cfg_0",
            horizon=0.2,
            source="declared",
            outer_area=None,
            outer_radius=None,
            outer_geometry=Point(0.0, 0.0).buffer(0.95),
        )


def test_every_retained_envelope_carries_its_scalars(tmp_path: Path) -> None:
    """The half of the rule that is easy to lose: the scalars are not discarded."""
    n_frames = 12
    frames = _sliding_frames(n_frames)
    csv = _write_stream(tmp_path / "scalars.csv", frames)
    out = tmp_path / "scalars.sqlite"
    _build(csv, out)

    rows = _envelope_rows(out)
    assert len(rows) > len(_frames_with_geometry(out)), (
        "precondition failed: every retained row kept its polygon, so this says "
        "nothing about what a row without one still carries."
    )
    # Content-derived ids, so distinct rows are distinct envelopes.
    assert len({row["envelope_hash"] for row in rows}) == len(rows)
    for row in rows:
        assert row["envelope_hash"]
        assert row["area"] > 0.0
        assert row["horizon"] == pytest.approx(_FAST["horizon"])
        assert row["source"] == graph.ENVELOPE_SOURCE
        assert row["geometry_wkb"] is not None or row["config_id"] is not None


def test_envelope_at_recomputes_the_stored_polygon_exactly(tmp_path: Path) -> None:
    """**THE GATE.** If recomputation and storage disagree, the discard is not"""
    n_frames = 12
    inside, outside = (0.55, 0.0), (2.4, 0.0)
    frames = _creep_frames(n_frames, lambda i: inside if 3 <= i <= 6 else outside)
    csv = _write_stream(tmp_path / "creep.csv", frames)
    out = tmp_path / "creep.sqlite"
    _build(csv, out)

    stored = {
        str(row["envelope_id"]): store.from_wkb(row["geometry_wkb"])
        for row in _envelope_rows(out)
        if row["geometry_wkb"] is not None
    }
    assert stored, "precondition failed: no geometry was stored at all"

    blanked = tmp_path / "blanked.sqlite"
    blanked.write_bytes(out.read_bytes())
    conn = store.connect(blanked)
    try:
        conn.execute("UPDATE envelope SET geometry_wkb = NULL, outer_wkb = NULL")
        conn.commit()
        for envelope_id, polygon in stored.items():
            edge = conn.execute(
                "SELECT t_start FROM edge WHERE type = 'HAS_ENVELOPE' "
                "AND dst_key = ?",
                (store.node_key(conn, envelope_id),),
            ).fetchone()
            assert edge is not None
            recomputed = graph.envelope_at(conn, edge["t_start"])
            assert shapely.equals_exact(recomputed, polygon, tolerance=0.0), (
                "recomputation did not reproduce the polygon the artifact stored "
                f"at t={edge['t_start']}; the discard is not lossless."
            )
    finally:
        conn.close()


def test_envelope_at_answers_the_same_way_whether_stored_or_recomputed(
    tmp_path: Path,
) -> None:
    """A caller cannot tell which happened, except by timing."""
    n_frames = 8
    frames = _sliding_frames(n_frames)
    csv = _write_stream(tmp_path / "slide.csv", frames)
    out = tmp_path / "slide.sqlite"
    _build(csv, out)

    retained = _frames_with_envelope(out)
    conn = store.connect(out)
    try:
        discarded = conn.execute(
            "SELECT count(*) AS n FROM envelope WHERE geometry_wkb IS NULL"
        ).fetchone()["n"]
        assert discarded > 0, "precondition failed: nothing was discarded"
        assert len(retained) > discarded > 0, (
            "precondition failed: the retained frames and the stored polygons "
            "are the same set, so recomputation is never exercised."
        )
        for frame_id in sorted(retained):
            polygon = graph.envelope_at(conn, quantize_time(frame_id * DT))
            row = conn.execute(
                "SELECT e.area AS area FROM envelope e JOIN edge ON "
                "edge.dst_key = e.envelope_key WHERE edge.type = 'HAS_ENVELOPE' "
                "AND edge.t_start = ?",
                (quantize_time(frame_id * DT),),
            ).fetchone()
            assert not polygon.is_empty
            assert quantize_area(polygon.area) == pytest.approx(row["area"])
    finally:
        conn.close()


def test_geometry_rows_are_far_fewer_than_frames_in_a_moving_scenario(
    tmp_path: Path,
) -> None:
    """THE MEASUREMENT, on the case the held-still test cannot speak for."""
    csv = tmp_path / "sustained_overlap.csv"
    simulate("sustained_overlap", SIM_SEED, csv)
    out = tmp_path / "sustained_overlap.sqlite"
    world = SCENARIOS["sustained_overlap"].world
    result = build(
        csv,
        out,
        world.limits,
        identity=TEST_IDENTITY,
        disclosures=TEST_DISCLOSURES,
        human_radius=world.human_radius,
        **_FAST,
    )

    rows = _envelope_rows(out)
    with_geometry = [row for row in rows if row["geometry_wkb"] is not None]

    assert len(rows) * 2 < result.frames, (
        f"{len(rows)} envelope rows for {result.frames} frames; emit-on-change "
        "is not reaching the nodes (issue #29)."
    )
    assert len(with_geometry) * 10 < result.frames, (
        f"{len(with_geometry)} of {result.frames} frames kept their envelope "
        "geometry; the per-frame storage issue #28 measured is back."
    )
    # Every retained envelope can still be answered, stored or not.
    conn = store.connect(out)
    try:
        for row in _edges(out, edge_type="HAS_ENVELOPE"):
            assert not graph.envelope_at(conn, row["t_start"]).is_empty
    finally:
        conn.close()


@pytest.mark.parametrize("n_frames", [12, 30])
def test_a_stream_that_changes_every_frame_still_emits_a_row_per_frame(
    tmp_path: Path, n_frames: int
) -> None:
    """**THE NEGATIVE TEST FOR ISSUE #29.** Fewer rows must mean less happened."""
    frames = [
        _frame(i, (2.4 - 0.03 * i, 0.0), q=(1e-6 * i, 0.0), qd=(0.0, 0.0))
        for i in range(n_frames)
    ]
    csv = _write_stream(tmp_path / f"walk_{n_frames}.csv", frames)
    result = _build(csv, tmp_path / f"walk_{n_frames}.sqlite")

    human = _edges(tmp_path / f"walk_{n_frames}.sqlite", edge_type="SEPARATION",
                   dst_id=HUMAN_ENTITY_ID)
    assert len(human) == n_frames, (
        f"the human moved 3 cm per frame — three quanta — over {n_frames} frames "
        f"and the artifact holds {len(human)} separation intervals. Transitions "
        "are being folded away, which is deletion and not compression."
    )
    assert all(row["t_start"] == row["t_end"] for row in human)
    assert result.nodes["RobotConfig"] == n_frames


@pytest.mark.parametrize("n_frames", [8, 12])
def test_envelope_rows_track_the_frames_when_the_overlap_changes_every_frame(
    tmp_path: Path, n_frames: int
) -> None:
    """The same negative for the `Envelope` row, which is what issue #29 moved."""
    frames = _sliding_frames(n_frames)
    csv = _write_stream(tmp_path / f"slide_{n_frames}.csv", frames)
    out = tmp_path / f"slide_{n_frames}.sqlite"
    result = _build(csv, out)

    assert result.edges["INTERSECTS"] == n_frames, (
        "precondition failed: the overlap did not move a quantum every frame, so "
        "this fixture is not the every-frame-changes case."
    )
    assert result.nodes["Envelope"] == n_frames
    assert _frames_with_envelope(out) == set(range(n_frames))


def test_the_separation_timeline_answers_every_frame_within_tolerance(
    tmp_path: Path,
) -> None:
    """**THE GATE ON ISSUE #29.** The supported query still answers, frame by frame."""
    scn = SCENARIOS["sustained_overlap"]
    csv = tmp_path / "sustained_overlap.csv"
    simulate(scn.name, SIM_SEED, csv)
    out = tmp_path / "sustained_overlap.sqlite"
    build(
        csv,
        out,
        scn.world.limits,
        identity=TEST_IDENTITY,
        disclosures=TEST_DISCLOSURES,
        human_radius=scn.world.human_radius,
        **_FAST,
    )

    intervals = _edges(out, edge_type="SEPARATION", dst_id=HUMAN_ENTITY_ID)
    assert intervals, "precondition failed: no separation intervals for the human"

    for frame in read_frames(csv):
        t = quantize_time(frame.t)
        covering = [r for r in intervals if r["t_start"] <= t <= r["t_end"]]
        assert covering, (
            f"no SEPARATION interval covers t={t}. The graph cannot answer query "
            "1 at a frame of the run it was built from; a row that should have "
            "been kept was dropped."
        )
        body = unary_union(link_polygons(frame.proprio(), scn.world.limits, ORIGIN_FRAME))
        truth = float(body.distance(scn.world.human_polygon(frame.human_pos)))
        assert abs(float(covering[0]["min_distance"]) - truth) <= DISTANCE_TOL_M, (
            f"at t={t} the graph says {covering[0]['min_distance']} m and the raw "
            f"stream says {truth} m, outside the {DISTANCE_TOL_M} m budget "
            "docs/lossiness.md allocates for query 1."
        )


_RESOLVED_DT = 1.0 / TIME_BASE_MAX_RATE_HZ

_COLLAPSED_DT = 1.0 / (2.0 * TIME_BASE_MAX_RATE_HZ)


def _rate_build(tmp_path_factory, dt: float) -> tuple[Path, Path, object]:
    """`near_miss` resampled at `dt`, built. Same waypoints, same human walk."""
    scn = replace(SCENARIOS["near_miss"], dt=dt)
    tmp = tmp_path_factory.mktemp(f"rate-{1.0 / dt:g}hz")
    csv = _scenario_stream(scn, dt, tmp / "near_miss.csv")
    out = tmp / "near_miss.sqlite"
    build(
        csv,
        out,
        scn.world.limits,
        human_radius=scn.world.human_radius,
        identity=TEST_IDENTITY,
        disclosures=TEST_DISCLOSURES,
        **_FAST,
    )
    return csv, out, scn


@pytest.fixture(scope="module")
def resolved_rate(tmp_path_factory):
    """The run at `TIME_BASE_MAX_RATE_HZ`. Module-scoped: it is a full scenario."""
    return _rate_build(tmp_path_factory, _RESOLVED_DT)


@pytest.fixture(scope="module")
def collapsed_rate(tmp_path_factory):
    """The same run at twice `TIME_BASE_MAX_RATE_HZ`."""
    return _rate_build(tmp_path_factory, _COLLAPSED_DT)


def _timeline_error(csv: Path, out: Path, scn) -> tuple[float, float]:
    """`(worst per-frame Δ, worst Δ allowing ±TIME_TOL_S)` for query 1."""
    intervals = sorted(
        (float(r["t_start"]), float(r["t_end"]), float(r["min_distance"]))
        for r in _edges(out, edge_type="SEPARATION", dst_id=HUMAN_ENTITY_ID)
    )
    assert intervals, "precondition failed: no separation intervals for the human"

    truth: list[tuple[float, float]] = []
    for frame in read_frames(csv):
        body = unary_union(link_polygons(frame.proprio(), scn.world.limits, ORIGIN_FRAME))
        truth.append(
            (
                float(frame.t),
                float(body.distance(scn.world.human_polygon(frame.human_pos))),
            )
        )

    worst = 0.0
    worst_with_slack = 0.0
    for t_raw, d_raw in truth:
        t = quantize_time(t_raw)
        covering = [iv for iv in intervals if iv[0] <= t <= iv[1]]
        assert covering, f"no SEPARATION interval covers t={t}"
        answered = covering[0][2]
        worst = max(worst, abs(answered - d_raw))
        near = [
            abs(answered - d)
            for t_other, d in truth
            if abs(t_other - t) <= TIME_TOL_S + 1e-12
        ]
        worst_with_slack = max(worst_with_slack, min(near))
    return worst, worst_with_slack


def test_at_the_documented_rate_the_time_base_addresses_every_frame(
    resolved_rate,
) -> None:
    """The positive, at the bound itself: 100 Hz still answers frame by frame."""
    csv, out, scn = resolved_rate
    meta = _meta(out)

    assert meta[graph.META_TIME_BASE_RESOLVES] == graph.TIME_BASE_RESOLVED
    assert int(meta[graph.META_TIME_BASE_INSTANTS]) == int(meta["frame_count"])
    assert meta[graph.META_TIME_BASE_DOMAIN] == graph.TIME_BASE_DOMAIN

    worst, _ = _timeline_error(csv, out, scn)
    assert worst <= DISTANCE_TOL_M, (
        f"at {TIME_BASE_MAX_RATE_HZ:g} Hz the worst per-frame separation error is "
        f"{worst} m against a {DISTANCE_TOL_M} m budget. This is the rate "
        "docs/lossiness.md says its per-frame predicates hold to, so either the "
        "graph regressed or the documented range is wrong — not a tolerance to "
        "widen either way."
    )


def test_above_the_documented_rate_the_artifact_says_its_time_base_collapsed(
    collapsed_rate,
) -> None:
    """**THE NEGATIVE.** The check is shown able to say no, on both halves."""
    csv, out, scn = collapsed_rate
    meta = _meta(out)
    frames = int(meta["frame_count"])
    instants = int(meta[graph.META_TIME_BASE_INSTANTS])

    assert meta[graph.META_TIME_BASE_RESOLVES] == graph.TIME_BASE_COLLAPSED
    assert instants < frames
    assert instants == pytest.approx(frames / 2.0, abs=1.0)

    worst, _ = _timeline_error(csv, out, scn)
    assert worst > DISTANCE_TOL_M, (
        f"at {2.0 * TIME_BASE_MAX_RATE_HZ:g} Hz the worst per-frame separation "
        f"error is {worst} m, inside the {DISTANCE_TOL_M} m budget. Either the "
        "time base stopped collapsing frames — in which case the range in "
        "docs/lossiness.md is now wrong in the artifact's favour and should be "
        "re-measured — or this check has stopped being able to fail."
    )


def test_the_time_base_miss_is_quantization_and_not_sampling(
    resolved_rate, collapsed_rate
) -> None:
    """Which of the two diagnoses it is, as an assertion rather than as prose."""
    fast_csv, fast_out, fast_scn = collapsed_rate
    _, slow_out, _ = resolved_rate

    fast_rows = _edges(fast_out, edge_type="SEPARATION", dst_id=HUMAN_ENTITY_ID)
    slow_rows = _edges(slow_out, edge_type="SEPARATION", dst_id=HUMAN_ENTITY_ID)
    assert len(fast_rows) == len(slow_rows), (
        f"{len(fast_rows)} SEPARATION intervals at "
        f"{2.0 * TIME_BASE_MAX_RATE_HZ:g} Hz against {len(slow_rows)} at "
        f"{TIME_BASE_MAX_RATE_HZ:g} Hz. If the faster run retains more, the miss "
        "is not purely a limit of the time base and docs/limitations.md §5's "
        "diagnosis needs redoing."
    )

    worst, worst_with_slack = _timeline_error(fast_csv, fast_out, fast_scn)
    assert worst > DISTANCE_TOL_M >= worst_with_slack, (
        f"per-frame error {worst} m, error allowing ±TIME_TOL_S "
        f"{worst_with_slack} m, budget {DISTANCE_TOL_M} m. The diagnosis in "
        "docs/limitations.md §5 is that the values are right and their instants "
        "are ambiguous; if the slack column also leaves the budget, some value in "
        "the artifact is not a separation this run ever had, and that is a "
        "different defect."
    )


# --- the negatives: what envelope_at refuses rather than approximates ------


def test_envelope_at_refuses_an_instant_with_no_envelope(tmp_path: Path) -> None:
    """THE NEGATIVE TEST for the reader. An instant the artifact says nothing"""
    n_frames = 8
    frames = _creep_frames(n_frames, lambda i: (2.4, 0.0))
    csv = _write_stream(tmp_path / "creep.csv", frames)
    out = tmp_path / "creep.sqlite"
    _build(csv, out)

    conn = store.connect(out)
    try:
        # Well past the end of the run...
        with pytest.raises(graph.GraphQueryError, match="no envelope"):
            graph.envelope_at(conn, 99.0)
        with pytest.raises(graph.GraphQueryError, match="no envelope"):
            graph.envelope_at(conn, 0.01)
    finally:
        conn.close()


def test_envelope_at_refuses_a_frame_the_artifact_does_not_retain(
    tmp_path: Path,
) -> None:
    """THE NEGATIVE TEST FOR ISSUE #29'S READER SIDE."""
    n_frames = 12
    frames = _creep_frames(n_frames, lambda i: (2.4, 0.0))
    assert len(set(_envelope_digests(frames))) == n_frames, (
        "precondition failed: the envelope did not change every frame, so an "
        "unretained frame's envelope would be the retained one's and this test "
        "could not tell a refusal from a correct answer."
    )
    csv = _write_stream(tmp_path / "creep.csv", frames)
    out = tmp_path / "creep.sqlite"
    _build(csv, out)

    retained = _frames_with_envelope(out)
    assert retained == {0, n_frames - 1}, (
        "precondition failed: this run was expected to retain only its two ends"
    )

    conn = store.connect(out)
    try:
        for frame_id in range(1, n_frames - 1):
            with pytest.raises(graph.GraphQueryError, match="no envelope"):
                graph.envelope_at(conn, quantize_time(frame_id * DT))
        for frame_id in sorted(retained):
            assert not graph.envelope_at(
                conn, quantize_time(frame_id * DT)
            ).is_empty
    finally:
        conn.close()


def test_the_artifact_states_the_rule_its_absences_follow(tmp_path: Path) -> None:
    """A reader holding only the file must be able to read the gaps."""
    csv = _held_stream(tmp_path / "held.csv", 6)
    out = tmp_path / "held.sqlite"
    _build(csv, out)

    conn = store.connect(out)
    try:
        meta = store.all_meta(conn)
    finally:
        conn.close()

    assert meta[graph.META_ENVELOPE_RETENTION] == graph.ENVELOPE_RETENTION
    assert meta[graph.META_GEOMETRY_RETENTION] == graph.GEOMETRY_RETENTION
    # It has to name what a reader would otherwise have to guess at.
    assert "envelope_at" in meta[graph.META_ENVELOPE_RETENTION]


def test_there_is_no_per_frame_node_kind() -> None:
    """The vocabulary itself, independent of any run (issue #29)."""
    assert "Timestep" not in store.NODE_TABLES
    assert not hasattr(store, "insert_timestep")
    assert store.EDGE_SPECS["HAS_ENVELOPE"].src_kind == "RobotConfig"
    for edge_type, spec in store.EDGE_SPECS.items():
        for kind in (spec.src_kind, spec.dst_kind):
            for one in {kind} if isinstance(kind, str) else kind:
                assert one in store.NODE_TABLES, edge_type


def test_envelope_at_refuses_when_a_parameter_it_needs_is_missing(
    tmp_path: Path,
) -> None:
    """THE NEGATIVE TEST for the recomputation contract, and it is the"""
    n_frames = 8
    frames = _sliding_frames(n_frames)
    csv = _write_stream(tmp_path / "slide.csv", frames)
    out = tmp_path / "slide.sqlite"
    _build(csv, out)

    conn = store.connect(out)
    try:
        discarded = conn.execute(
            "SELECT t_start FROM edge WHERE type = 'HAS_ENVELOPE' AND dst_key "
            "IN (SELECT envelope_key FROM envelope WHERE geometry_wkb IS NULL) "
            "ORDER BY t_start"
        ).fetchone()
        assert discarded is not None, "precondition failed: nothing was discarded"
        conn.execute("DELETE FROM meta WHERE key = ?", (graph.META_N_SAMPLES,))
        conn.commit()
        with pytest.raises(graph.GraphQueryError, match=graph.META_N_SAMPLES):
            graph.envelope_at(conn, discarded["t_start"])
    finally:
        conn.close()


def test_envelope_at_refuses_when_the_config_it_names_is_gone(tmp_path: Path) -> None:
    """The other half of the same refusal: the inputs are recorded, but the"""
    n_frames = 8
    frames = _sliding_frames(n_frames)
    csv = _write_stream(tmp_path / "slide.csv", frames)
    out = tmp_path / "slide.sqlite"
    _build(csv, out)

    conn = store.connect(out)
    try:
        row = conn.execute(
            "SELECT edge.t_start AS t_start, e.config_key AS config_key "
            "FROM envelope e JOIN edge ON edge.dst_key = e.envelope_key "
            "WHERE e.geometry_wkb IS NULL AND edge.type = 'HAS_ENVELOPE' "
            "ORDER BY edge.t_start"
        ).fetchone()
        assert row is not None, "precondition failed: nothing was discarded"
        conn.execute(
            "DELETE FROM robot_config WHERE config_key = ?", (row["config_key"],)
        )
        conn.commit()
        with pytest.raises(graph.GraphQueryError, match="not in this artifact"):
            graph.envelope_at(conn, row["t_start"])
    finally:
        conn.close()


def _restate_meta(path: Path, **values: str) -> None:
    """Rewrite meta keys behind reg's back, to synthesise a foreign artifact."""
    conn = sqlite3.connect(path)
    try:
        for key, value in values.items():
            updated = conn.execute(
                "UPDATE meta SET value = ? WHERE key = ?", (value, key)
            ).rowcount
            assert updated == 1, f"precondition failed: no meta row {key!r}"
        conn.commit()
    finally:
        conn.close()


def _discarded_envelope(path: Path) -> tuple[float, str]:
    """`(t_start, envelope_id)` of a retained row whose polygon was discarded."""
    conn = store.connect(path)
    try:
        row = conn.execute(
            "SELECT edge.t_start AS t_start, node.node_id AS envelope_id "
            "FROM envelope e "
            "JOIN edge ON edge.dst_key = e.envelope_key "
            "JOIN node ON node.node_key = e.envelope_key "
            "WHERE e.geometry_wkb IS NULL AND edge.type = 'HAS_ENVELOPE' "
            "ORDER BY edge.t_start"
        ).fetchone()
    finally:
        conn.close()
    assert row is not None, "precondition failed: nothing was discarded"
    return float(row["t_start"]), str(row["envelope_id"])


def _sliding_artifact(tmp_path: Path, name: str = "slide") -> Path:
    csv = _write_stream(tmp_path / f"{name}.csv", _sliding_frames(8))
    out = tmp_path / f"{name}.sqlite"
    _build(csv, out)
    return out


def test_a_recompute_on_the_recording_environment_answers_as_it_always_did(
    tmp_path: Path,
) -> None:
    """**THE CRY-WOLF CONTROL, and it is the first test for a reason.**"""
    out = _sliding_artifact(tmp_path)
    t, _ = _discarded_envelope(out)

    conn = store.connect(out)
    try:
        assert graph.recompute_environment_differences(conn) == ()
        polygon = graph.envelope_at(conn, t)
    finally:
        conn.close()
    assert not polygon.is_empty
    assert polygon.area > 0.0


@pytest.mark.parametrize("key", graph.RECOMPUTE_ENVIRONMENT_KEYS)
def test_a_recompute_off_the_recording_environment_is_refused(
    tmp_path: Path, key: str
) -> None:
    """**THE NEGATIVE.** Each triggering key, one at a time."""
    out = _sliding_artifact(tmp_path)
    t, envelope_id = _discarded_envelope(out)
    _restate_meta(out, **{key: "not-this-machine"})

    conn = store.connect(out)
    try:
        differences = graph.recompute_environment_differences(conn)
        assert [name for name, _, _ in differences] == [key]
        with pytest.raises(graph.GraphQueryError) as excinfo:
            graph.envelope_at(conn, t)
    finally:
        conn.close()

    message = str(excinfo.value)
    assert key in message
    assert "not-this-machine" in message  # what the file says
    assert store.build_environment()[key] in message  # what this reader is
    assert envelope_id in message


def test_the_refusal_does_not_say_which_difference_moved_the_geometry(
    tmp_path: Path,
) -> None:
    """The overclaim check, and it is the whole reason this is a separate test."""
    out = _sliding_artifact(tmp_path)
    t, _ = _discarded_envelope(out)
    _restate_meta(out, **{store.META_ENV_GEOS: "0.0.0"})

    conn = store.connect(out)
    try:
        with pytest.raises(graph.GraphQueryError) as excinfo:
            graph.envelope_at(conn, t)
    finally:
        conn.close()

    message = str(excinfo.value).lower()
    assert "could-not-evaluate" in message
    assert "not a differ" in message
    assert "not which difference would move the geometry" in message
    for overclaim in (
        "caused",
        "because the",
        "corrupt",
        "tampered",
        "the geometry changed",
        "is wrong",
        "invalid",
    ):
        assert overclaim not in message, (
            f"the refusal says {overclaim!r}, which attributes something this "
            "comparison of version strings cannot attribute"
        )


@pytest.mark.parametrize("key", graph.RECORDED_ONLY_ENVIRONMENT_KEYS)
def test_a_difference_in_a_recorded_only_key_alone_still_recomputes(
    tmp_path: Path, key: str
) -> None:
    """The other side of the decision, pinned in the direction easy to widen."""
    out = _sliding_artifact(tmp_path)
    t, _ = _discarded_envelope(out)
    _restate_meta(out, **{key: "0.0.1-not-this-one"})

    conn = store.connect(out)
    try:
        assert graph.recompute_environment_differences(conn) == ()
        assert graph.envelope_at(conn, t).area > 0.0
        assert graph.recorded_environment(conn)[key] == "0.0.1-not-this-one"
    finally:
        conn.close()


def test_numpy_is_compared_and_at_its_full_version(tmp_path: Path) -> None:
    """Issue #241's decision, named rather than left to a parametrization."""
    assert store.META_ENV_NUMPY in graph.RECOMPUTE_ENVIRONMENT_KEYS

    out = _sliding_artifact(tmp_path)
    t, envelope_id = _discarded_envelope(out)
    running = store.build_environment()[store.META_ENV_NUMPY]
    patched = f"{running}.99"  # a patch away, and no further
    assert patched.startswith(running) and patched != running
    _restate_meta(out, **{store.META_ENV_NUMPY: patched})

    conn = store.connect(out)
    try:
        differences = graph.recompute_environment_differences(conn)
        assert [name for name, _, _ in differences] == [store.META_ENV_NUMPY]
        with pytest.raises(graph.GraphQueryError) as excinfo:
            graph.envelope_at(conn, t)
    finally:
        conn.close()

    message = str(excinfo.value)
    assert store.META_ENV_NUMPY in message  # named like the others
    assert patched in message  # what the file says
    assert running in message  # what this reader is
    assert envelope_id in message


def _partition_verdict(
    recorded: tuple[str, ...],
    compared: tuple[str, ...],
    recorded_only: tuple[str, ...],
) -> tuple[str, list[str]]:
    """Do the two stated lists partition the recorded keys, exactly?"""
    problems: list[str] = []
    unclassified = [key for key in recorded if key not in compared + recorded_only]
    if unclassified:
        problems.append(
            f"recorded and in neither list: {unclassified}. A key here is "
            "recorded and not compared without anybody having decided that — "
            "the state issue #241 found env_numpy_version in. Put it in "
            "graph.RECOMPUTE_ENVIRONMENT_KEYS or in "
            "graph.RECORDED_ONLY_ENVIRONMENT_KEYS, with the reason."
        )
    both = [key for key in compared if key in recorded_only]
    if both:
        problems.append(f"in both lists at once: {both}")
    unrecorded = [key for key in compared + recorded_only if key not in recorded]
    if unrecorded:
        problems.append(
            f"classified and not recorded: {unrecorded}. Nothing writes it, so "
            "a comparison against it can never be satisfied."
        )
    return ("DISAGREE", problems) if problems else ("AGREE", [])


def test_the_recorded_keys_are_partitioned_into_compared_and_recorded_only() -> None:
    """**The recorded-but-not-compared set is stated, not derived** (issue #241)."""
    verdict, problems = _partition_verdict(
        store.ENVIRONMENT_KEYS,
        graph.RECOMPUTE_ENVIRONMENT_KEYS,
        graph.RECORDED_ONLY_ENVIRONMENT_KEYS,
    )
    assert verdict == "AGREE", problems
    assert graph.RECOMPUTE_ENVIRONMENT_KEYS
    assert graph.RECORDED_ONLY_ENVIRONMENT_KEYS


@pytest.mark.parametrize(
    ("compared", "recorded_only", "expected"),
    [
        (("a", "b"), (), "in neither list"),
        (("a",), ("a", "b", "c"), "in both lists at once"),
        (("a", "b", "c", "d"), (), "classified and not recorded"),
    ],
    ids=["unclassified", "in-both", "not-recorded"],
)
def test_the_partition_check_can_fail(
    compared: tuple[str, ...], recorded_only: tuple[str, ...], expected: str
) -> None:
    """**THE NEGATIVE**, one per way the split can go wrong."""
    verdict, problems = _partition_verdict(("a", "b", "c"), compared, recorded_only)
    assert verdict == "DISAGREE"
    assert any(expected in problem for problem in problems)


def test_an_artifact_recording_no_environment_is_a_distinct_third_state(
    tmp_path: Path,
) -> None:
    """Every artifact written before issue #200 reads this way."""
    out = _sliding_artifact(tmp_path)
    t, envelope_id = _discarded_envelope(out)
    _forget_meta(out, *store.ENVIRONMENT_KEYS)

    conn = store.connect(out)
    try:
        with pytest.raises(graph.GraphQueryError) as excinfo:
            graph.envelope_at(conn, t)
    finally:
        conn.close()

    message = str(excinfo.value)
    assert envelope_id in message
    assert "third state" in message
    assert "cannot be compared" in message
    assert "not the environment the artifact says computed it" not in message
    assert store.META_ENV_GEOS in message  # it names what is absent


def test_an_artifact_stating_half_an_environment_refuses_the_recompute_too(
    tmp_path: Path,
) -> None:
    """Five keys of six is the third state as well, and the missing one is GEOS."""
    out = _sliding_artifact(tmp_path)
    t, _ = _discarded_envelope(out)
    _forget_meta(out, store.META_ENV_GEOS)

    conn = store.connect(out)
    try:
        with pytest.raises(graph.GraphQueryError) as excinfo:
            graph.envelope_at(conn, t)
    finally:
        conn.close()
    message = str(excinfo.value)
    assert "third state" in message
    assert store.META_ENV_GEOS in message


def test_a_retained_polygon_is_returned_whatever_environment_asks(
    tmp_path: Path,
) -> None:
    """The guard is about recomputation and about nothing else."""
    out = _sliding_artifact(tmp_path)
    conn = store.connect(out)
    try:
        stored = {}
        for edge in store.read_edges(conn, edge_type="HAS_ENVELOPE"):
            row = store.envelope_row(conn, str(edge["dst_id"]))
            if row["geometry_wkb"] is not None:
                stored[float(edge["t_start"])] = store.from_wkb(row["geometry_wkb"])
    finally:
        conn.close()
    assert stored, "precondition failed: no geometry was stored at all"

    t_discarded, _ = _discarded_envelope(out)
    _restate_meta(out, **{store.META_ENV_PLATFORM_MACHINE: "vax-11/780"})

    conn = store.connect(out)
    try:
        for t, polygon in stored.items():
            assert shapely.equals_exact(
                graph.envelope_at(conn, t), polygon, tolerance=0.0
            )
        with pytest.raises(graph.GraphQueryError, match="vax-11/780"):
            graph.envelope_at(conn, t_discarded)
    finally:
        conn.close()


def test_a_reader_that_cannot_state_its_own_environment_refuses(
    tmp_path: Path, monkeypatch
) -> None:
    """The fourth way this can go, and it is about the reader."""
    out = _sliding_artifact(tmp_path)
    t, _ = _discarded_envelope(out)

    def _no_version() -> str:
        raise RuntimeError("no GEOS here")

    monkeypatch.setattr(store, "_geos_version_text", _no_version)
    conn = store.connect(out)
    try:
        with pytest.raises(graph.GraphQueryError) as excinfo:
            graph.envelope_at(conn, t)
    finally:
        conn.close()
    message = str(excinfo.value)
    assert "this interpreter cannot say" in message
    assert "no GEOS here" in message


def test_the_triggering_keys_are_a_subset_of_the_recorded_ones(
    tmp_path: Path,
) -> None:
    """A key that triggers a refusal and is not written is a refusal nobody can"""
    assert set(graph.RECOMPUTE_ENVIRONMENT_KEYS) <= set(store.ENVIRONMENT_KEYS)
    assert set(graph.RECOMPUTE_ENVIRONMENT_KEYS) != set(store.ENVIRONMENT_KEYS)


def test_the_artifact_states_the_frame_its_radii_are_measured_about(
    tmp_path: Path,
) -> None:
    """A retained `outer_radius` is a radius about a centre, and the file names it."""
    csv = _held_stream(tmp_path / "held.csv", 6)
    out = tmp_path / "held.sqlite"
    _build(csv, out)

    conn = store.connect(out)
    try:
        assert (
            store.get_meta(conn, store.META_BASE_FRAME)
            == "0.000000,0.000000,0.000000"
        )
        envelope_id = conn.execute(
            "SELECT n.node_id AS id FROM envelope e "
            "JOIN node n ON n.node_key = e.envelope_key "
            "WHERE e.outer_radius IS NOT NULL ORDER BY e.envelope_key LIMIT 1"
        ).fetchone()["id"]
        assert graph.envelope_frame(conn, envelope_id) == ORIGIN_FRAME
    finally:
        conn.close()


def test_a_radius_whose_frame_the_artifact_does_not_state_is_could_not_evaluate(
    tmp_path: Path,
) -> None:
    """**THE NEGATIVE.** The absence must not resolve to the origin."""
    csv = _held_stream(tmp_path / "held.csv", 6)
    out = tmp_path / "held.sqlite"
    _build(csv, out)

    conn = store.connect(out)
    try:
        envelope_id = conn.execute(
            "SELECT n.node_id AS id FROM envelope e "
            "JOIN node n ON n.node_key = e.envelope_key "
            "WHERE e.outer_radius IS NOT NULL ORDER BY e.envelope_key LIMIT 1"
        ).fetchone()["id"]
        conn.execute("DELETE FROM meta WHERE key = ?", (store.META_BASE_FRAME,))
        conn.commit()
        with pytest.raises(graph.GraphQueryError, match=store.META_BASE_FRAME):
            graph.envelope_frame(conn, envelope_id)

        conn.execute(
            "INSERT INTO meta (key, value) VALUES (?, 'somewhere')",
            (store.META_BASE_FRAME,),
        )
        conn.commit()
        with pytest.raises(
            graph.GraphQueryError, match="not a comma-separated list"
        ):
            graph.envelope_frame(conn, envelope_id)

        conn.execute(
            "UPDATE meta SET value = '0.0,0.0' WHERE key = ?",
            (store.META_BASE_FRAME,),
        )
        conn.commit()
        with pytest.raises(graph.GraphQueryError, match="x,y,theta"):
            graph.envelope_frame(conn, envelope_id)
    finally:
        conn.close()


def test_a_posed_configuration_states_its_own_frame(tmp_path: Path) -> None:
    """And where a configuration says where the base was, that is the centre."""
    conn = _posed_artifact(tmp_path / "posed.sqlite")
    try:
        assert graph.envelope_frame(conn, "env_posed") == BaseFrame(
            x=1.2, y=-0.4, theta=0.3
        )
        assert store.config_base_pose(conn, "cfg_posed") == (
            "1.200000,-0.400000,0.300000",
            "localized",
        )
        assert store.config_base_pose(conn, "cfg_bolted") is None
    finally:
        conn.close()


def _reads_the_centre_itself(source: str) -> bool:
    """Whether a function's body goes to the artifact for the centre itself."""
    tree = ast.parse(textwrap.dedent(source))
    function = tree.body[0]
    body = function.body
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
    ):
        body = body[1:]
    return any(
        "META_BASE_FRAME" in ast.unparse(node) or "base_pose" in ast.unparse(node)
        for node in body
    )


def test_there_is_one_reader_of_the_frame_a_radius_is_measured_about(
    tmp_path: Path,
) -> None:
    """`envelope_frame` delegates; it does not keep a copy (issue #265)."""
    assert not _reads_the_centre_itself(inspect.getsource(graph.envelope_frame)), (
        "reg.graph.envelope_frame reads the centre out of the artifact itself "
        "again. There is one reader of it and reg.query depends on that, "
        "because reg.query may not import this module at all."
    )

    csv = _held_stream(tmp_path / "held.csv", 6)
    out = tmp_path / "held.sqlite"
    _build(csv, out)
    conn = store.connect(out)
    try:
        ids = [
            str(row["id"])
            for row in conn.execute(
                "SELECT n.node_id AS id FROM envelope e "
                "JOIN node n ON n.node_key = e.envelope_key "
                "WHERE e.outer_radius IS NOT NULL ORDER BY e.envelope_key"
            ).fetchall()
        ]
        assert ids, "precondition failed: this build retained no radius"
        for envelope_id in ids:
            assert graph.envelope_frame(conn, envelope_id) == ORIGIN_FRAME
            assert store.envelope_base_frame(conn, envelope_id) == ORIGIN_FRAME
    finally:
        conn.close()

    conn = _posed_artifact(tmp_path / "posed.sqlite")
    try:
        assert graph.envelope_frame(conn, "env_posed") == store.envelope_base_frame(
            conn, "env_posed"
        )
    finally:
        conn.close()


def test_the_one_reader_check_can_say_no() -> None:
    """**THE NEGATIVE.** Feed the checker the copy it exists to catch."""
    delegating = (
        "def envelope_frame(conn, envelope_id):\n"
        '    """Reads meta[base_frame], or the row\'s base_pose."""\n'
        "    return store.envelope_base_frame(conn, envelope_id)\n"
    )
    assert not _reads_the_centre_itself(delegating)

    copied = (
        "def envelope_frame(conn, envelope_id):\n"
        "    row = store.envelope_row(conn, envelope_id)\n"
        "    if row['base_pose'] is not None:\n"
        "        return BaseFrame(0.0, 0.0, 0.0)\n"
        "    return store.get_meta(conn, store.META_BASE_FRAME)\n"
    )
    assert _reads_the_centre_itself(copied)


def test_a_radius_is_stored_with_its_frame_or_it_is_not_stored(seeded) -> None:
    """The schema-level half: no configuration, no radius."""
    with pytest.raises(store.StoreError, match="no config_id"):
        store.insert_envelope(
            seeded,
            "env_frameless",
            envelope_hash=_HASH_C,
            area=0.25,
            geometry=Point(0.0, 0.0).buffer(0.5),
            config_id=None,
            horizon=0.2,
            source="computed",
            outer_area=0.5,
            outer_radius=0.95,
            outer_geometry=Point(0.0, 0.0).buffer(0.95),
        )
    with pytest.raises(sqlite3.IntegrityError):
        seeded.execute(
            "INSERT INTO envelope (envelope_key, envelope_hash, area, "
            "geometry_wkb, horizon, source, outer_area, outer_radius) "
            "VALUES (98, X'" + _HASH_C.upper() + "', 0.25, X'00', 0.2, "
            "'computed', 0.5, 0.95)"
        )


def test_the_pose_reads_back_the_digits_it_was_given(seeded) -> None:
    """Text, for the reason `q` is text, and with no quantizer between."""
    pose = "1.234567,-0.000001,3.141593"
    store.insert_robot_config(
        seeded,
        "cfg_posed",
        "0.100000,0.200000",
        "0.000000,0.000000",
        base_pose=pose,
        base_pose_source="dead_reckoned",
    )
    assert store.config_base_pose(seeded, "cfg_posed") == (pose, "dead_reckoned")

    nearby = "1.234568,-0.000001,3.141593"
    assert abs(float(nearby.split(",")[0]) - float(pose.split(",")[0])) < DISTANCE_TOL_M
    store.insert_robot_config(
        seeded,
        "cfg_posed_nearby",
        "0.100000,0.200000",
        "0.000000,0.000000",
        base_pose=nearby,
        base_pose_source="dead_reckoned",
    )
    assert store.config_base_pose(seeded, "cfg_posed_nearby") == (
        nearby,
        "dead_reckoned",
    )


def test_a_pose_without_a_provenance_is_refused_and_so_is_the_reverse(
    seeded,
) -> None:
    """NEGATIVE, both directions, and the vocabulary with them."""
    for pose, source in (
        ("1.0,2.0,0.0", None),
        (None, "localized"),
    ):
        with pytest.raises(store.StoreError, match="Both, or neither"):
            store.insert_robot_config(
                seeded,
                f"cfg_{pose}_{source}",
                "0.0,0.0",
                "0.0,0.0",
                base_pose=pose,
                base_pose_source=source,
            )
    with pytest.raises(store.StoreError, match="not in the vocabulary"):
        store.insert_robot_config(
            seeded,
            "cfg_unknown_source",
            "0.0,0.0",
            "0.0,0.0",
            base_pose="1.0,2.0,0.0",
            base_pose_source="guessed",
        )
    assert store.node_counts(seeded)["RobotConfig"] == 1, (
        "a refused configuration was half-written, so the refusals above are "
        "reports about a row that exists"
    )


def test_a_run_cannot_claim_both_a_bolted_base_and_a_pose(tmp_path: Path) -> None:
    """The two frame statements are exclusive, and the store says so."""
    conn = store.create(tmp_path / "bolted.sqlite", record_tables=False)
    try:
        store.put_meta(conn, store.META_BASE_FRAME, "0.000000,0.000000,0.000000")
        with pytest.raises(store.StoreError, match=store.META_BASE_FRAME):
            store.insert_robot_config(
                conn,
                "cfg_posed",
                "0.0,0.0",
                "0.0,0.0",
                base_pose="1.0,2.0,0.0",
                base_pose_source="localized",
            )
        # The control: with no such claim in the file, the same row is written.
        conn.execute("DELETE FROM meta WHERE key = ?", (store.META_BASE_FRAME,))
        assert store.insert_robot_config(
            conn,
            "cfg_posed",
            "0.0,0.0",
            "0.0,0.0",
            base_pose="1.0,2.0,0.0",
            base_pose_source="localized",
        )
    finally:
        conn.close()


def test_envelope_at_refuses_to_recompute_for_a_base_that_moved(
    tmp_path: Path,
) -> None:
    """**THE REFUSAL THIS SCHEMA BUMP IS FOR.** The recompute argument's condition."""
    n_frames = 8
    csv = _write_stream(tmp_path / "slide.csv", _sliding_frames(n_frames))
    out = tmp_path / "slide.sqlite"
    _build(csv, out)

    conn = store.connect(out)
    try:
        row = conn.execute(
            "SELECT edge.t_start AS t_start, e.config_key AS config_key "
            "FROM envelope e JOIN edge ON edge.dst_key = e.envelope_key "
            "WHERE e.geometry_wkb IS NULL AND edge.type = 'HAS_ENVELOPE' "
            "ORDER BY edge.t_start"
        ).fetchone()
        assert row is not None, "precondition failed: nothing was discarded"
        assert graph.envelope_at(conn, row["t_start"]).area > 0.0

        conn.execute(
            "UPDATE robot_config SET base_pose = ?, base_pose_source = ? "
            "WHERE config_key = ?",
            ("2.500000,1.000000,0.000000", "localized", row["config_key"]),
        )
        conn.commit()
        with pytest.raises(graph.GraphQueryError, match="base_pose") as excinfo:
            graph.envelope_at(conn, row["t_start"])
        assert "retain the polygon" in str(excinfo.value), str(excinfo.value)
    finally:
        conn.close()


def test_the_version_gate_says_what_changed(tmp_path: Path) -> None:
    """A refusal a reader can act on names the change, not just the number."""
    csv = _held_stream(tmp_path / "held.csv", 6)
    out = tmp_path / "held.sqlite"
    _build(csv, out)

    conn = store.connect(out)
    try:
        conn.execute(
            "UPDATE meta SET value = ? WHERE key = ?",
            ("9", store.META_SCHEMA_VERSION),
        )
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(store.StoreError) as excinfo:
        store.connect(out)
    message = str(excinfo.value)
    assert "v10" in message, message
    assert "base_pose" in message and "base_frame" in message, message

    conn = sqlite3.connect(out)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute(
            "UPDATE meta SET value = ? WHERE key = ?",
            ("banana", store.META_SCHEMA_VERSION),
        )
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(store.StoreError, match="cannot say what changed"):
        store.connect(out)


def test_every_schema_version_since_the_first_names_what_it_changed() -> None:
    """A bump that forgets its line narrows the refusal above without saying so."""
    assert set(store.SCHEMA_CHANGES) == set(range(2, store.SCHEMA_VERSION + 1)), (
        "SCHEMA_CHANGES does not name every version from 2 to "
        f"{store.SCHEMA_VERSION}. The version gate quotes this table, so a "
        "missing line is a refusal that cannot say what a reader would have got "
        "wrong."
    )
    assert all(
        isinstance(line, str) and line.strip() for line in store.SCHEMA_CHANGES.values()
    )


def test_an_envelope_with_neither_geometry_nor_config_is_refused(seeded) -> None:
    """A row that holds no region and names nothing to recompute one from"""
    with pytest.raises(store.StoreError, match="neither geometry nor"):
        store.insert_envelope(
            seeded,
            "env_empty",
            envelope_hash=_HASH_C,
            area=0.25,
            geometry=None,
            config_id=None,
            horizon=0.2,
            source="computed",
            outer_area=0.5,
            outer_radius=0.95,
            outer_geometry=None,
        )
    with pytest.raises(sqlite3.IntegrityError):
        seeded.execute(
            "INSERT INTO envelope (envelope_key, envelope_hash, area, horizon, "
            "source) VALUES (99, X'" + _HASH_C.upper() + "', 0.25, 0.2, "
            "'computed')"
        )


def test_attaching_a_different_geometry_to_one_envelope_id_is_refused(
    seeded,
) -> None:
    """The id is content-derived from the envelope hash, so two distinct"""
    inner, outer = Point(0.0, 0.0).buffer(0.5), Point(0.0, 0.0).buffer(0.95)
    store.attach_envelope_geometry(seeded, "env_0", inner, outer)
    with pytest.raises(store.StoreError, match="different geometry"):
        store.attach_envelope_geometry(
            seeded, "env_0", Point(1.0, 0.0).buffer(0.5), outer
        )
    with pytest.raises(store.StoreError, match="different outer boundary"):
        store.attach_envelope_geometry(
            seeded, "env_0", inner, Point(1.0, 0.0).buffer(0.95)
        )
    with pytest.raises(store.StoreError, match="no envelope"):
        store.attach_envelope_geometry(seeded, "env_nope", inner, outer)


def test_geometry_attached_later_fills_a_row_written_without_it(seeded) -> None:
    """The write order the retention rule forces: a row exists before the run"""
    store.insert_envelope(
        seeded,
        "env_late",
        envelope_hash=_HASH_D,
        area=0.25,
        geometry=None,
        config_id="cfg_0",
        horizon=0.2,
        source="computed",
        outer_area=0.5,
        outer_radius=0.95,
        outer_geometry=None,
    )
    row = store.envelope_row(seeded, "env_late")
    assert row["geometry_wkb"] is None and row["outer_wkb"] is None
    with pytest.raises(store.StoreError, match="outer boundary is retained"):
        store.attach_envelope_geometry(
            seeded, "env_late", Point(0.0, 0.0).buffer(0.5), None
        )
    store.attach_envelope_geometry(
        seeded, "env_late", Point(0.0, 0.0).buffer(0.5), Point(0.0, 0.0).buffer(0.95)
    )
    row = store.envelope_row(seeded, "env_late")
    assert row["geometry_wkb"] is not None and row["outer_wkb"] is not None
    assert store.envelope_row(seeded, "env_missing") is None


def test_conflicting_provenance_is_refused(seeded) -> None:
    """One artifact describes one run; the last writer must not win silently."""
    store.put_meta(seeded, "seed", "0")
    store.put_meta(seeded, "seed", "0")
    with pytest.raises(store.StoreError, match="already"):
        store.put_meta(seeded, "seed", "1")


def test_connect_refuses_a_file_that_is_not_an_evidence_graph(tmp_path: Path) -> None:
    """Reading a foreign file with this schema's column meanings returns"""
    stray = tmp_path / "stray.sqlite"
    stray.write_bytes(b"not a database")
    with pytest.raises(store.StoreError):
        store.connect(stray)
    with pytest.raises(store.StoreError, match="no such file"):
        store.connect(tmp_path / "absent.sqlite")


def test_connect_refuses_an_unknown_schema_version(tmp_path: Path) -> None:
    path = tmp_path / "future.sqlite"
    conn = store.create(path, record_tables=False)
    conn.execute(
        "UPDATE meta SET value = ? WHERE key = ?",
        (str(store.SCHEMA_VERSION + 1), store.META_SCHEMA_VERSION),
    )
    conn.commit()
    conn.close()
    with pytest.raises(store.StoreError, match="schema version"):
        store.connect(path)


def test_read_edges_refuses_an_unknown_type_rather_than_returning_nothing(
    seeded,
) -> None:
    """An empty list is a could-not-evaluate and must not read as 'no such"""
    with pytest.raises(store.StoreError, match="not an edge type"):
        store.read_edges(seeded, edge_type="CONTAINS")


def test_cli_builds_end_to_end(tmp_path: Path, capsys) -> None:
    csv = _held_stream(tmp_path / "held.csv", 8)
    out = tmp_path / "held.sqlite"
    code = graph.main(
        [
            "build",
            str(csv),
            "--out",
            str(out),
            "--horizon",
            "0.1",
            "--n-samples",
            "4",
            "--substep-dt",
            "0.05",
            *IDENTITY_ARGV,
            *DISCLOSURE_ARGV,
        ]
    )
    assert code == 0
    assert out.exists()
    captured = capsys.readouterr()
    assert "frames=8" in captured.out
    assert captured.err == ""
    assert _edges(out)


def test_cli_says_so_when_the_stream_is_faster_than_the_time_quantum(
    tmp_path: Path, capsys
) -> None:
    """The `no` case of `TIME_BASE_DOMAIN`, said where a person will see it."""
    dt = _COLLAPSED_DT
    frames = [replace(_frame(i, (2.0, 0.0)), t=i * dt) for i in range(8)]
    csv = _write_stream(tmp_path / "fast.csv", frames)
    out = tmp_path / "fast.sqlite"
    code = graph.main(
        ["build", str(csv), "--out", str(out), "--horizon", "0.1",
         "--n-samples", "4", "--substep-dt", "0.05", *IDENTITY_ARGV,
         *DISCLOSURE_ARGV]
    )
    assert code == 0
    assert out.exists()
    captured = capsys.readouterr()
    assert "frames=8" in captured.out
    assert graph.META_TIME_BASE_DOMAIN in captured.err
    assert f"{TIME_BASE_MAX_RATE_HZ:g} Hz" in captured.err
    assert _meta(out)[graph.META_TIME_BASE_RESOLVES] == graph.TIME_BASE_COLLAPSED


def test_cli_refuses_a_stream_that_does_not_say_what_produced_it(
    tmp_path: Path, capsys
) -> None:
    """The limits and the human radius are not in the stream's columns. Without"""
    csv = _write_stream(
        tmp_path / "bare.csv", [_frame(i, (2.0, 0.0)) for i in range(4)], scenario=None
    )
    code = graph.main(
        [
            "build",
            str(csv),
            "--out",
            str(tmp_path / "bare.sqlite"),
            *IDENTITY_ARGV,
            *DISCLOSURE_ARGV,
        ]
    )
    assert code == graph.EXIT_USAGE
    assert "provenance" in capsys.readouterr().err


def test_cli_refuses_an_unknown_scenario(tmp_path: Path, capsys) -> None:
    csv = _write_stream(
        tmp_path / "odd.csv",
        [_frame(i, (2.0, 0.0)) for i in range(4)],
        scenario="not_a_scenario",
    )
    code = graph.main(
        [
            "build",
            str(csv),
            "--out",
            str(tmp_path / "odd.sqlite"),
            *IDENTITY_ARGV,
            *DISCLOSURE_ARGV,
        ]
    )
    assert code == graph.EXIT_USAGE
    assert "does not know" in capsys.readouterr().err


def test_cli_requires_an_output_path(tmp_path: Path) -> None:
    csv = _held_stream(tmp_path / "held.csv", 4)
    with pytest.raises(SystemExit) as excinfo:
        graph.main(["build", str(csv)])
    assert excinfo.value.code == graph.EXIT_USAGE


def _occurrences(path: Path, **filters) -> list[sqlite3.Row]:
    conn = store.connect(path)
    try:
        return store.read_occurrences(conn, **filters)
    finally:
        conn.close()


@pytest.mark.parametrize("n_frames", [12, 40, 200])
def test_occurrence_rows_do_not_grow_with_frame_count(
    tmp_path: Path, n_frames: int
) -> None:
    """THE INVARIANT THIS LAYER EXISTS FOR, and it is the strong form."""
    frames = [
        _frame(i, (2.4 - 0.03 * (i % 5), 0.0), q=(1e-6 * i, 0.0), qd=(0.0, 0.0))
        for i in range(n_frames)
    ]
    csv = _write_stream(tmp_path / f"shuffle_{n_frames}.csv", frames)
    out = tmp_path / f"shuffle_{n_frames}.sqlite"
    result = _build(csv, out)

    human = _edges(out, edge_type="SEPARATION", dst_id=HUMAN_ENTITY_ID)
    assert len(human) == n_frames, (
        "precondition failed: the edge layer is not emitting per frame on this "
        "stream, so there is no per-frame growth for the occurrence layer to "
        "not have."
    )
    assert result.nodes["RobotConfig"] == n_frames

    kinds = [str(row["type"]) for row in _occurrences(out)]
    assert sorted(kinds) == [
        "closest_approach",
        "closest_approach",
        "run_began",
        "run_ended",
    ]


def test_an_overlap_that_moves_a_quantum_is_not_an_occurrence(
    tmp_path: Path,
) -> None:
    """The negative of the rule above, on the relationship it is easiest to lose."""
    n_frames = 30
    csv = _write_stream(tmp_path / "slide.csv", _sliding_frames(n_frames))
    out = tmp_path / "slide.sqlite"
    result = _build(csv, out)

    assert result.edges["INTERSECTS"] > 1, (
        "precondition failed: the INTERSECTS edge did not reopen, so there are "
        "no metric steps here to wrongly count as entries."
    )
    entered = _occurrences(out, occurrence_type="envelope_entered")
    assert len(entered) == 1, [dict(r) for r in entered]


def test_the_contact_occurrences_name_the_same_instants_as_the_edge(
    tmp_path: Path,
) -> None:
    """The two layers must agree about when the same event happened."""
    resolution = 0.05
    # The human walks onto the arm, stays a while, and walks off it again.
    frames = [
        _frame(i, (0.5, 0.0) if 4 <= i <= 9 else (2.4, 0.0)) for i in range(16)
    ]
    csv = _write_stream(tmp_path / "touch.csv", frames)
    out = tmp_path / "touch.sqlite"
    _build(csv, out, occurrence_resolution_s=resolution)

    contact = _edges(out, edge_type="CONTACT", dst_id=HUMAN_ENTITY_ID)
    assert len(contact) == 1, "precondition failed: no single contact interval"

    began = _occurrences(out, occurrence_type="contact_began")
    ended = _occurrences(out, occurrence_type="contact_ended")
    assert len(began) == 1 and len(ended) == 1
    assert began[0]["t"] == pytest.approx(
        graph.quantize_occurrence_time(contact[0]["t_start"], resolution)
    )
    assert ended[0]["t"] == pytest.approx(
        graph.quantize_occurrence_time(contact[0]["t_end"], resolution)
    )
    assert began[0]["entity_id"] == HUMAN_ENTITY_ID


def test_a_relationship_still_holding_at_the_end_gets_no_ended_occurrence(
    tmp_path: Path,
) -> None:
    """Silence with a stated meaning, rather than a fabricated end."""
    frames = [_frame(i, (0.5, 0.0) if i >= 4 else (2.4, 0.0)) for i in range(10)]
    csv = _write_stream(tmp_path / "hold.csv", frames)
    out = tmp_path / "hold.sqlite"
    _build(csv, out)

    assert _occurrences(out, occurrence_type="contact_began")
    assert _occurrences(out, occurrence_type="contact_ended") == []
    assert _occurrences(out, occurrence_type="run_ended")
    conn = store.connect(out)
    try:
        rule = store.get_meta(conn, graph.META_OCCURRENCE_RETENTION)
    finally:
        conn.close()
    assert rule is not None and "run_ended bounds it" in rule


def test_the_closest_approach_agrees_with_the_edge_layers_minimum(
    tmp_path: Path,
) -> None:
    """One number, two layers, and they must be the same number."""
    n_frames = 24
    csv = _write_stream(
        tmp_path / "walk.csv",
        _creep_frames(n_frames, lambda i: (2.4 - 0.05 * i, 0.0)),
    )
    out = tmp_path / "walk.sqlite"
    _build(csv, out)

    edges = _edges(out, edge_type="SEPARATION", dst_id=HUMAN_ENTITY_ID)
    smallest = min(float(r["min_distance"]) for r in edges)
    earliest = min(
        float(r["t_start"]) for r in edges if float(r["min_distance"]) == smallest
    )

    closest = _occurrences(
        out, occurrence_type="closest_approach", entity_id=HUMAN_ENTITY_ID
    )
    assert len(closest) == 1
    assert float(closest[0]["value"]) == pytest.approx(smallest)
    assert float(closest[0]["t"]) == pytest.approx(
        graph.quantize_occurrence_time(earliest, graph.OCCURRENCE_TIME_RESOLUTION_S)
    )


def test_every_occurrence_carries_the_dssad_elements(tmp_path: Path) -> None:
    """The data model, per UN R157 and docs/prior-art.md §9."""
    csv = _write_stream(
        tmp_path / "walk.csv", _creep_frames(12, lambda i: (0.95 - 0.03 * i, 0.0))
    )
    out = tmp_path / "walk.sqlite"
    _build(csv, out)

    conn = store.connect(out)
    try:
        rows = store.read_occurrences(conn)
        meta = store.all_meta(conn)
    finally:
        conn.close()

    assert rows, "precondition failed: this run produced no occurrences at all"
    expected = graph.recorder_version(**_FAST)
    for row in rows:
        assert str(row["type"]) in store.OCCURRENCE_SPECS
        assert str(row["reason"]).strip()
        assert row["t"] is not None
        assert str(row["recorder_version"]) == expected
        assert str(row["layer"]) == store.occurrence_layer(str(row["type"]))
        assert str(row["date"]) == TEST_IDENTITY.date(float(row["t"]))
        assert str(row["t_utc"]) == TEST_IDENTITY.timestamp_utc(float(row["t"]))

    assert meta[graph.META_OCCURRENCE_RECORDER_VERSION] == expected
    assert meta[graph.META_OCCURRENCE_RESOLUTION] == repr(
        float(graph.OCCURRENCE_TIME_RESOLUTION_S)
    )
    assert meta[graph.META_OCCURRENCE_RETENTION] == graph.OCCURRENCE_RETENTION
    assert "no date element" not in meta[graph.META_OCCURRENCE_RETENTION]
    assert "date element" in meta[graph.META_OCCURRENCE_RETENTION]
    assert meta[graph.META_RUN_START] == TEST_IDENTITY.run_start_text


def _claims_r157swin_implemented(text: str) -> bool:
    lowered = text.lower()
    if "r157swin" not in lowered:
        return False
    return not _declares_r157swin_unimplemented(text)


def _declares_r157swin_unimplemented(text: str) -> bool:
    lowered = text.lower()
    if "r157swin" not in lowered:
        return False
    return any(
        phrase in lowered
        for phrase in ("not implemented", "unimplemented", "is not it")
    )


def test_the_artifact_does_not_offer_the_recorder_stamp_as_r157swin(
    tmp_path: Path,
) -> None:
    """Issue #109. The one element this project does **not** implement."""
    csv = _write_stream(
        tmp_path / "walk.csv", _creep_frames(12, lambda i: (0.95 - 0.03 * i, 0.0))
    )
    out = tmp_path / "walk.sqlite"
    _build(csv, out)

    conn = store.connect(out)
    try:
        columns = {
            str(row["name"]) for row in conn.execute("PRAGMA table_info(occurrence)")
        }
        schema_sql = "\n".join(
            str(row[0])
            for row in conn.execute(
                "SELECT sql FROM sqlite_master WHERE sql IS NOT NULL"
            )
        )
        meta = store.all_meta(conn)
    finally:
        conn.close()

    assert "recorder_version" in columns
    assert "sw_version" not in columns
    assert not hasattr(graph, "sw_version")
    assert graph.META_OCCURRENCE_RECORDER_VERSION in meta
    assert "occurrence_sw_version" not in meta
    assert not _claims_r157swin_implemented(schema_sql)

    rule = meta[graph.META_OCCURRENCE_RETENTION]
    assert _declares_r157swin_unimplemented(rule), (
        "the artifact's own retention rule has to state that R157SWIN is not "
        "implemented. A reader holding only the file cannot otherwise tell "
        "'this build does not record the element' from 'this run had nothing "
        "to record' — the distinction meta[attestation_records] exists for."
    )
    assert not _claims_r157swin_implemented(rule)


def test_the_r157swin_check_rejects_the_wording_it_was_written_against() -> None:
    """THE NEGATIVE. Fed the pre-#109 text, the predicate above must say no."""
    before = (
        "`sw_version`  DSSAD's **R157SWIN**, the software version identifier "
        "present when the event occurred, in this project's terms: the `reg` "
        "version plus a digest binding the envelope parameters."
    )
    assert _claims_r157swin_implemented(before)
    assert not _declares_r157swin_unimplemented(before)

    # Silence is a could-not-evaluate, and it must not resolve to either answer.
    silent = "an occurrence row carries a flag, a reason, a date and a stamp."
    assert not _claims_r157swin_implemented(silent)
    assert not _declares_r157swin_unimplemented(silent)

    after = (
        "DSSAD's R157SWIN element is NOT implemented here: nothing in this "
        "prototype has a policy version to bind."
    )
    assert _declares_r157swin_unimplemented(after)
    assert not _claims_r157swin_implemented(after)


def test_the_recorder_stamp_changes_when_the_envelope_parameters_do() -> None:
    """The stamp's negative. A stamp that never moved would bind nothing."""
    base = graph.recorder_version(**_FAST)
    assert base != graph.recorder_version(**{**_FAST, "horizon": 0.2})
    assert base != graph.recorder_version(**{**_FAST, "n_samples": 8})
    assert base != graph.recorder_version(**{**_FAST, "seed": 1})
    assert base == graph.recorder_version(**_FAST)


@pytest.mark.parametrize("resolution", [1.0, 0.5, 0.02])
def test_the_timestamp_resolution_is_a_parameter_and_it_bites(
    tmp_path: Path, resolution: float
) -> None:
    """Settable, and settable to something that changes the record."""
    frames = [
        _frame(i, (0.5, 0.0) if 7 <= i <= 15 else (2.4, 0.0)) for i in range(30)
    ]
    csv = _write_stream(tmp_path / "touch.csv", frames)
    out = tmp_path / f"touch_{resolution}.sqlite"
    _build(csv, out, occurrence_resolution_s=resolution)

    rows = _occurrences(out)
    assert rows
    for row in rows:
        t = float(row["t"])
        assert abs(t / resolution - round(t / resolution)) < 1e-9, (
            f"occurrence at t={t} is not a multiple of the {resolution} s "
            "resolution this artifact records itself as having."
        )
    conn = store.connect(out)
    try:
        assert store.get_meta(conn, graph.META_OCCURRENCE_RESOLUTION) == repr(
            float(resolution)
        )
    finally:
        conn.close()


def test_a_finer_resolution_locates_an_event_a_coarse_one_cannot(
    tmp_path: Path,
) -> None:
    """The cost of the coarse timestamp, made visible as a disagreement."""
    frames = [
        _frame(i, (0.5, 0.0) if 42 <= i <= 60 else (2.4, 0.0)) for i in range(90)
    ]
    csv = _write_stream(tmp_path / "touch.csv", frames)
    fine = tmp_path / "fine.sqlite"
    coarse = tmp_path / "coarse.sqlite"
    _build(csv, fine, occurrence_resolution_s=DT)
    _build(csv, coarse, occurrence_resolution_s=1.0)

    t_fine = float(_occurrences(fine, occurrence_type="contact_began")[0]["t"])
    t_coarse = float(_occurrences(coarse, occurrence_type="contact_began")[0]["t"])
    assert t_fine == pytest.approx(42 * DT)
    assert t_coarse == pytest.approx(1.0)
    assert abs(t_coarse - t_fine) > TIME_TOL_S, (
        "the coarse build landed within TIME_TOL_S of the fine one, so this "
        "fixture is not exercising the resolution at all."
    )


@pytest.mark.parametrize("resolution", [0.0, -1.0, float("nan")])
def test_a_resolution_nobody_can_round_to_is_refused(
    tmp_path: Path, resolution: float
) -> None:
    """THE NEGATIVE for the parameter. No fallback to DSSAD's 1.0 s."""
    csv = _held_stream(tmp_path / "held.csv", 6)
    with pytest.raises(GraphBuildError, match="resolution"):
        _build(csv, tmp_path / "held.sqlite", occurrence_resolution_s=resolution)


def test_the_occurrence_layer_is_additive(tmp_path: Path) -> None:
    """It must not have moved one edge, one envelope row or one config."""
    frames = _sliding_frames(20)
    csv = _write_stream(tmp_path / "slide.csv", frames)
    with_layer = _build(csv, tmp_path / "with.sqlite")

    without = tmp_path / "without.sqlite"
    log = graph._OccurrenceLog
    try:
        graph._OccurrenceLog = _SilentOccurrenceLog
        result = _build(csv, without)
    finally:
        graph._OccurrenceLog = log

    assert result.edges == with_layer.edges
    assert result.nodes["Envelope"] == with_layer.nodes["Envelope"]
    assert result.nodes["RobotConfig"] == with_layer.nodes["RobotConfig"]
    assert result.nodes["Entity"] == with_layer.nodes["Entity"]
    assert result.nodes["Occurrence"] == 0
    assert with_layer.nodes["Occurrence"] > 0

    _SURROGATES = ("src_key", "dst_key")

    def rows(path: Path):
        return [
            {k: row[k] for k in row.keys() if k not in _SURROGATES}
            for row in _edges(path)
        ]

    assert rows(without) == rows(tmp_path / "with.sqlite")


class _SilentOccurrenceLog:
    """A drop-in `_OccurrenceLog` that records nothing."""

    def __init__(
        self, conn, *, resolution: float, stamp: str, identity: RunIdentity
    ) -> None:
        graph.quantize_occurrence_time(0.0, resolution)

    def run_began(self, t: float) -> None: ...

    def run_ended(self, t: float) -> None: ...

    def relationship_began(self, edge_type: str, entity_id: str, t: float) -> None: ...

    def relationship_ended(self, edge_type: str, entity_id: str, t: float) -> None: ...

    def separation_observed(self, entity_id: str, **kwargs) -> None: ...

    def closest_approaches(self) -> None: ...


def test_no_edge_type_points_at_an_occurrence() -> None:
    """Additive in the vocabulary too, and asserted against the schema."""
    assert "Occurrence" in store.NODE_TABLES
    for edge_type, spec in store.EDGE_SPECS.items():
        assert spec.src_kind != "Occurrence", edge_type
        assert spec.dst_kind != "Occurrence", edge_type


# --- the negatives: what the occurrence layer refuses ----------------------


def _occurrence_kwargs(**overrides):
    fields = {
        "seq": 0,
        "occurrence_type": "closest_approach",
        "reason": "the smallest separation observed",
        "t": 1.0,
        "date": TEST_IDENTITY.date(1.0),
        "t_utc": TEST_IDENTITY.timestamp_utc(1.0),
        "entity_id": "obs_a",
        "value": 0.4,
        "recorder_version": "reg-test",
    }
    fields.update(overrides)
    return fields


def test_an_out_of_vocabulary_occurrence_is_refused(seeded) -> None:
    """The vocabulary is fixed and small, so an unknown type is a fault."""
    with pytest.raises(store.StoreError, match="not an occurrence type"):
        store.insert_occurrence(
            seeded, "occ_0", **_occurrence_kwargs(occurrence_type="escalation_failure")
        )
    with pytest.raises(store.StoreError, match="not an occurrence type"):
        store.occurrence_layer("veto")


def test_the_schema_itself_refuses_an_unknown_occurrence_type(seeded) -> None:
    """Not only the Python guard. The vocabulary is a CHECK in the file."""
    with pytest.raises(sqlite3.IntegrityError):
        seeded.execute(
            "INSERT INTO occurrence (occurrence_key, seq, type, layer, reason, "
            "t, date, t_utc, recorder_version) VALUES (99, 0, 'veto', 'A', "
            "'because', "
            "1.0, '2026/08/21', '2026-08-21T09:00:01.000000Z', 'v')"
        )


def test_an_occurrence_with_no_reason_is_refused(seeded) -> None:
    """DSSAD records the reason beside the flag. A blank one is not a record."""
    for blank in ("", "   "):
        with pytest.raises(store.StoreError, match="reason"):
            store.insert_occurrence(
                seeded, "occ_0", **_occurrence_kwargs(reason=blank)
            )


def test_an_occurrence_with_no_recorder_version_is_refused(seeded) -> None:
    """An event nobody can attribute to a build of the recorder is not evidence."""
    with pytest.raises(store.StoreError, match="recorder_version"):
        store.insert_occurrence(
            seeded, "occ_0", **_occurrence_kwargs(recorder_version="")
        )


def test_an_entity_occurrence_without_an_entity_is_refused(seeded) -> None:
    with pytest.raises(store.StoreError, match="names an entity"):
        store.insert_occurrence(
            seeded, "occ_0", **_occurrence_kwargs(entity_id=None)
        )


def test_a_run_occurrence_that_names_an_entity_is_refused(seeded) -> None:
    with pytest.raises(store.StoreError, match="names no entity"):
        store.insert_occurrence(
            seeded,
            "occ_0",
            **_occurrence_kwargs(
                occurrence_type="run_began", entity_id="obs_a", value=None
            ),
        )


def test_an_occurrence_naming_an_entity_that_is_not_there_is_refused(seeded) -> None:
    """The same dangling-reference refusal edges get: an occurrence about an"""
    with pytest.raises(store.StoreError, match="no Entity node"):
        store.insert_occurrence(
            seeded, "occ_0", **_occurrence_kwargs(entity_id="obs_nowhere")
        )


def test_a_missing_occurrence_metric_is_refused(seeded) -> None:
    with pytest.raises(store.StoreError, match="min_distance_m"):
        store.insert_occurrence(seeded, "occ_0", **_occurrence_kwargs(value=None))


def test_a_metric_on_an_occurrence_that_carries_none_is_refused(seeded) -> None:
    with pytest.raises(store.StoreError, match="carries no value"):
        store.insert_occurrence(
            seeded,
            "occ_0",
            **_occurrence_kwargs(
                occurrence_type="envelope_entered", value=0.4
            ),
        )


def test_read_occurrences_refuses_an_unknown_type_rather_than_returning_nothing(
    seeded,
) -> None:
    """An empty list for a mistyped type reads as "no such event in this run"."""
    with pytest.raises(store.StoreError, match="not an occurrence type"):
        store.read_occurrences(seeded, occurrence_type="contact_begun")


@pytest.mark.parametrize("bad_date", ["", "2026-08-21", "21/08/2026", "  ", None])
def test_an_occurrence_date_that_is_not_dssads_is_refused(seeded, bad_date) -> None:
    """THE NEGATIVE for the date column (issue #83)."""
    with pytest.raises(store.StoreError, match="yyyy/mm/dd"):
        store.insert_occurrence(seeded, "occ_0", **_occurrence_kwargs(date=bad_date))


@pytest.mark.parametrize(
    "bad_instant",
    [
        "",
        "2026-08-21T09:00:01Z",  # no fractional digits
        "2026-08-21T09:00:01.000000",  # no offset at all
        "2026-08-21T09:00:01.000000+02:00",  # an offset, but not normalised
        "2026/08/21",
        None,
    ],
)
def test_an_occurrence_timestamp_that_is_not_a_utc_instant_is_refused(
    seeded, bad_instant
) -> None:
    """THE NEGATIVE for `t_utc`, and the interesting cases are the near misses."""
    with pytest.raises(store.StoreError, match="t_utc"):
        store.insert_occurrence(
            seeded, "occ_0", **_occurrence_kwargs(t_utc=bad_instant)
        )


def test_the_artifact_says_which_robot_and_which_shift(tmp_path: Path) -> None:
    """"Hand it to an assessor" requires both, and neither is recoverable later."""
    csv = _held_stream(tmp_path / "held.csv", 4)
    out = tmp_path / "held.sqlite"
    _build(csv, out)

    meta = _meta(out)
    assert meta[graph.META_RUN_START] == TEST_IDENTITY.run_start_text
    assert meta[graph.META_UNIT_ID] == TEST_IDENTITY.unit_id
    assert meta[graph.META_OPERATOR_ID] == TEST_IDENTITY.operator_id


def test_the_same_seed_and_the_same_declared_start_give_the_same_bytes(
    tmp_path: Path,
) -> None:
    """AGENTS.md rule 2, over the input that was supposed to make it impossible."""
    csv = _held_stream(tmp_path / "held.csv", 6)
    a = tmp_path / "a.sqlite"
    b = tmp_path / "b.sqlite"
    _build(csv, a)
    _build(csv, b)
    assert a.read_bytes() == b.read_bytes()


def test_a_different_declared_start_gives_different_bytes(tmp_path: Path) -> None:
    """THE OTHER HALF, and without it the test above proves nothing."""
    csv = _held_stream(tmp_path / "held.csv", 6)
    morning = tmp_path / "morning.sqlite"
    afternoon = tmp_path / "afternoon.sqlite"
    _build(csv, morning)
    _build(
        csv,
        afternoon,
        identity=RunIdentity.declare(
            run_start="2026-08-21T15:30:00Z",
            unit_id=TEST_IDENTITY.unit_id,
            operator_id=TEST_IDENTITY.operator_id,
        ),
    )

    assert morning.read_bytes() != afternoon.read_bytes()
    assert _meta(morning)[graph.META_RUN_START] != _meta(afternoon)[graph.META_RUN_START]
    assert {str(r["t_utc"]) for r in _occurrences(morning)}.isdisjoint(
        {str(r["t_utc"]) for r in _occurrences(afternoon)}
    )


def test_the_declared_start_is_not_the_hosts_clock(tmp_path: Path) -> None:
    """The artifact records what it was told, not when it was built."""
    csv = _held_stream(tmp_path / "held.csv", 4)
    out = tmp_path / "held.sqlite"
    declared = RunIdentity.declare(
        run_start="1999-12-31T23:59:59Z",
        unit_id="unit-7",
        operator_id="op-night",
    )
    _build(csv, out, identity=declared)

    assert _meta(out)[graph.META_RUN_START] == "1999-12-31T23:59:59.000000Z"
    assert all(str(r["date"]).startswith("1999/12/31") for r in _occurrences(out))


def test_a_build_with_no_identity_is_refused(tmp_path: Path) -> None:
    """No default, and the refusal names what is missing."""
    csv = _held_stream(tmp_path / "held.csv", 4)
    with pytest.raises(TypeError, match="identity"):
        build(csv, tmp_path / "a.sqlite", LIMITS, human_radius=HUMAN_RADIUS, **_FAST)

    for wrong in (None, "2026-08-21T09:00:00Z", ("unit", "op")):
        with pytest.raises(GraphBuildError, match="RunIdentity"):
            build(
                csv,
                tmp_path / "b.sqlite",
                LIMITS,
                identity=wrong,
                disclosures=TEST_DISCLOSURES,
                human_radius=HUMAN_RADIUS,
                **_FAST,
            )


@pytest.mark.parametrize(
    "stated",
    [
        "given 2026/08/01",
        "not-given",
        "not-applicable no worker is present: this cell runs unstaffed",
    ],
)
def test_every_worker_notice_answer_reaches_the_artifact(
    tmp_path: Path, stated: str
) -> None:
    """All three answers, including both negatives, land verbatim in `meta`."""
    csv = _held_stream(tmp_path / "held.csv", 4)
    out = tmp_path / f"{stated.split()[0]}.sqlite"
    _build(
        csv,
        out,
        disclosures=Disclosures.declare(
            worker_notice=stated,
            dpia_reference=DPIA_NONE,
            operator_id_kind="pseudonym",
        ),
    )

    meta = _meta(out)
    assert meta[graph.META_WORKER_NOTICE] == stated
    assert graph.META_WORKER_NOTICE in meta
    assert meta[graph.META_DPIA_REFERENCE] == DPIA_NONE
    assert meta[graph.META_OPERATOR_ID_KIND] == OperatorIdKind.PSEUDONYM.value


def test_the_disclosures_are_recorded_as_stated(tmp_path: Path) -> None:
    """Two builds differing only in what was stated are two different files."""
    csv = _held_stream(tmp_path / "held.csv", 4)
    stated = tmp_path / "stated.sqlite"
    absent = tmp_path / "absent.sqlite"
    _build(
        csv,
        stated,
        disclosures=Disclosures.declare(
            worker_notice="given 2026/08/01",
            dpia_reference="DPIA-2026-014, in the records of processing",
            operator_id_kind="direct-identifier",
        ),
    )
    _build(csv, absent)

    assert _meta(stated)[graph.META_DPIA_REFERENCE] == (
        "DPIA-2026-014, in the records of processing"
    )
    assert _meta(absent)[graph.META_DPIA_REFERENCE] == DPIA_NONE
    assert (
        _meta(stated)[graph.META_OPERATOR_ID_KIND]
        != _meta(absent)[graph.META_OPERATOR_ID_KIND]
    )
    assert stated.read_bytes() != absent.read_bytes()


def test_a_build_with_no_disclosures_is_refused(tmp_path: Path) -> None:
    """THE NEGATIVE for "required, no default" (issue #125)."""
    csv = _held_stream(tmp_path / "held.csv", 4)
    with pytest.raises(TypeError, match="disclosures"):
        build(
            csv,
            tmp_path / "a.sqlite",
            LIMITS,
            identity=TEST_IDENTITY,
            human_radius=HUMAN_RADIUS,
            **_FAST,
        )

    for wrong in (None, "not-given", ("not-given", "none")):
        with pytest.raises(GraphBuildError, match="Disclosures"):
            build(
                csv,
                tmp_path / "b.sqlite",
                LIMITS,
                identity=TEST_IDENTITY,
                disclosures=wrong,
                human_radius=HUMAN_RADIUS,
                **_FAST,
            )
    assert not (tmp_path / "b.sqlite").exists(), (
        "a refused build must leave no artifact behind"
    )


@pytest.mark.parametrize(
    "omit", ["--worker-notice", "--dpia-reference", "--operator-id-kind"]
)
def test_cli_refuses_a_build_with_no_disclosure(
    tmp_path: Path, capsys, omit: str
) -> None:
    """One case per flag, and the message names the flag that is missing."""
    csv = _held_stream(tmp_path / "held.csv", 4)
    out = tmp_path / "held.sqlite"
    argv = ["build", str(csv), "--out", str(out), *IDENTITY_ARGV, *DISCLOSURE_ARGV]
    at = argv.index(omit)
    del argv[at : at + 2]

    with pytest.raises(SystemExit) as excinfo:
        graph.main(argv)
    assert excinfo.value.code == graph.EXIT_USAGE
    assert omit in capsys.readouterr().err
    assert not out.exists()


def test_cli_records_the_stated_negatives(tmp_path: Path, capsys) -> None:
    """The explicit negatives build, and the file says them."""
    csv = _held_stream(tmp_path / "held.csv", 4)
    out = tmp_path / "held.sqlite"
    code = graph.main(
        [
            "build",
            str(csv),
            "--out",
            str(out),
            *IDENTITY_ARGV,
            "--worker-notice",
            WorkerNoticeStatus.NOT_GIVEN.value,
            "--dpia-reference",
            DPIA_NONE,
            "--operator-id-kind",
            OperatorIdKind.DIRECT_IDENTIFIER.value,
        ]
    )
    assert code == graph.EXIT_OK
    meta = _meta(out)
    assert meta[graph.META_WORKER_NOTICE] == WorkerNoticeStatus.NOT_GIVEN.value
    assert meta[graph.META_DPIA_REFERENCE] == DPIA_NONE
    assert meta[graph.META_OPERATOR_ID_KIND] == (
        OperatorIdKind.DIRECT_IDENTIFIER.value
    )


@pytest.mark.parametrize(
    "flag, value, says",
    [
        ("--worker-notice", "informed", "worker-notice status"),
        ("--worker-notice", "given last summer", "date"),
        ("--operator-id-kind", "anonymous", "operator_id_kind"),
        ("--dpia-reference", "   ", "dpia_reference"),
    ],
)
def test_cli_refuses_a_disclosure_it_cannot_read(
    tmp_path: Path, capsys, flag: str, value: str, says: str
) -> None:
    """Supplied but unusable is its own outcome, and it is not a pass."""
    csv = _held_stream(tmp_path / "held.csv", 4)
    out = tmp_path / "held.sqlite"
    argv = ["build", str(csv), "--out", str(out), *IDENTITY_ARGV, *DISCLOSURE_ARGV]
    argv[argv.index(flag) + 1] = value

    assert graph.main(argv) == graph.EXIT_USAGE
    assert says in capsys.readouterr().err
    assert not out.exists()


FIXTURE_KEYRING = Keyring.from_material(
    policy=bytes(range(32)), enforcement=bytes(range(32, 64))
)

FIXTURE_REPLAN_S = 0.5
FIXTURE_HORIZON_S = 0.5
FIXTURE_WATCHDOG_S = 1.0


def _keyring_file(tmp_path: Path) -> Path:
    return write_keyring(FIXTURE_KEYRING, tmp_path / "keyring.json")


def _records_for(csv: Path, scn, tmp_path: Path) -> AttestationRecords:
    """The record stream for a stream, through the CLI's own producer."""
    return graph.attestation_from_stream(
        csv,
        scn,
        keyring_path=_keyring_file(tmp_path),
        replan_interval_s=FIXTURE_REPLAN_S,
        declaration_horizon_s=FIXTURE_HORIZON_S,
        watchdog_period_s=FIXTURE_WATCHDOG_S,
        substep_dt=_FAST["substep_dt"],
    )


@pytest.fixture(scope="module")
def attested(tmp_path_factory) -> tuple[Path, AttestationRecords]:
    """`declared_violation`, built with its own record stream. One build, shared."""
    tmp = tmp_path_factory.mktemp("attested")
    scn = SCENARIOS["declared_violation"]
    csv = _scenario_stream(scn, scn.dt, tmp / "dv.csv")
    records = _records_for(csv, scn, tmp)
    out = tmp / "dv.sqlite"
    build(
        csv,
        out,
        scn.world.limits,
        identity=TEST_IDENTITY,
        disclosures=TEST_DISCLOSURES,
        human_radius=scn.world.human_radius,
        records=records,
        **_FAST,
    )
    return out, records


def _held_attested(tmp_path: Path, n_frames: int = 8) -> tuple[Path, AttestationRecords]:
    """A short held stream and its record stream. The cheap fixture."""
    csv = _held_stream(tmp_path / "held.csv", n_frames)
    return csv, _records_for(csv, SCENARIOS["contact"], tmp_path)


def _rows(path: Path, sql: str) -> list[sqlite3.Row]:
    conn = store.connect(path)
    try:
        return list(conn.execute(sql).fetchall())
    finally:
        conn.close()


def _meta(path: Path) -> dict[str, str]:
    conn = store.connect(path)
    try:
        return store.all_meta(conn)
    finally:
        conn.close()


# --- the property this issue exists for -----------------------------------


def test_adjudicated_keeps_every_verdict(attested) -> None:
    """THE TEST OF THIS ISSUE, on the real fixture and not a synthetic pair."""
    out, records = attested

    outcomes = Counter(v.outcome for v in records.verdicts)
    assert outcomes["PERMIT"] and outcomes["CLAMP"], (
        f"precondition failed: {outcomes}. This fixture is supposed to be "
        "permitted and then clamped; without both, the property below is not "
        "being tested at all."
    )

    edges = _edges(out, edge_type="ADJUDICATED")
    named = [v for v in records.verdicts if v.declaration_id is not None]
    assert len(edges) == len(named), (
        f"{len(edges)} ADJUDICATED edges for {len(named)} verdicts that named a "
        "declaration. One per verdict, never one per declaration."
    )
    assert len(edges) > len(records.declarations)

    by_declaration: dict[str, set[str]] = {}
    verdict_outcomes = {v.verdict_id: v.outcome for v in records.verdicts}
    for row in edges:
        by_declaration.setdefault(str(row["dst_id"]), set()).add(
            verdict_outcomes[str(row["src_id"])]
        )
    both = sorted(k for k, o in by_declaration.items() if len(o) > 1)
    assert both, (
        "no declaration in the artifact is adjudicated more than one way. The "
        "run contains one; a schema that cannot express it has lost when the "
        "violation began, which is the demo sentence's second clause."
    )
    assert {"PERMIT", "CLAMP"} <= by_declaration[both[0]]


def test_the_records_survive_persistence_byte_for_byte(attested) -> None:
    """A record read back out of SQLite is the record that was signed."""
    out, records = attested
    conn = store.connect(out)
    try:
        assert store.read_declarations(conn) == list(records.declarations)
        assert store.read_verdicts(conn) == list(records.verdicts)
    finally:
        conn.close()


def test_the_records_still_verify_under_the_keys_that_signed_them(attested) -> None:
    """The point of storing the MAC at all, per record type."""
    out, _ = attested
    conn = store.connect(out)
    try:
        declarations = store.read_declarations(conn)
        verdicts = store.read_verdicts(conn)
    finally:
        conn.close()

    assert declarations and verdicts
    for declaration in declarations:
        assert (
            verify_declaration(declaration, FIXTURE_KEYRING.key("policy")).state
            is MacState.VALID
        )
        assert verify_declaration(declaration, None).state is MacState.COULD_NOT_EVALUATE
    for verdict in verdicts:
        assert (
            verify_verdict(verdict, FIXTURE_KEYRING.key("enforcement")).state
            is MacState.VALID
        )
        assert verify_verdict(verdict, None).state is MacState.COULD_NOT_EVALUATE


def test_record_timestamps_are_not_quantized_on_the_way_in(attested) -> None:
    """The edge layer's endpoints are observations; a record's `t` is signed."""
    out, records = attested
    edges = {str(r["src_id"]): r for r in _edges(out, edge_type="DECLARED")}
    for declaration in records.declarations:
        row = edges[declaration.declaration_id]
        assert row["t_start"] == declaration.t_issued
        assert row["t_end"] == declaration.t_issued + declaration.horizon


def test_every_attestation_edge_is_layer_a_and_names_no_entity(attested) -> None:
    """docs/sufficiency.md §2, asserted on a real artifact rather than argued."""
    out, _ = attested
    attestation = ("DECLARED", "ADJUDICATED", "ENFORCED", "FOLLOWS")
    seen = 0
    for edge_type in attestation:
        rows = _edges(out, edge_type=edge_type)
        seen += len(rows)
        for row in rows:
            assert row["layer"] == "A", edge_type
            assert row["src_kind"] != "Entity"
            assert row["dst_kind"] != "Entity"
    assert seen, "no attestation edges were written; this test proved nothing"

    for row in _edges(out, layer="B"):
        assert "Entity" in (row["src_kind"], row["dst_kind"])


def test_follows_links_two_chains_and_not_one(attested) -> None:
    """Declarations chain under the policy key, verdicts under enforcement's."""
    out, records = attested
    rows = _edges(out, edge_type="FOLLOWS")
    assert len(rows) == (len(records.declarations) - 1) + (len(records.verdicts) - 1)
    kinds = Counter((str(r["src_kind"]), str(r["dst_kind"])) for r in rows)
    assert set(kinds) == {("Declaration", "Declaration"), ("Verdict", "Verdict")}
    assert kinds[("Declaration", "Declaration")] == len(records.declarations) - 1

    # Every link is the one the record itself carries, resolved to a row.
    by_id = {d.declaration_id: d for d in records.declarations}
    by_id.update({v.verdict_id: v for v in records.verdicts})
    for row in rows:
        successor = by_id[str(row["src_id"])]
        predecessor = by_id[str(row["dst_id"])]
        assert successor.prev_hash == chain_hash(predecessor, predecessor.prev_hash)


def test_the_declared_and_the_clamped_bound_are_separate_rows(attested) -> None:
    """docs/lossiness.md Retained #8: "a clamp is only legible if the declared"""
    out, records = attested
    rows = {str(r["source"]): r for r in _envelope_rows(out)}
    assert {"computed", "declared", "clamped"} <= set(rows)
    assert rows["declared"]["envelope_hash"] == rows["clamped"]["envelope_hash"]
    assert rows["declared"]["envelope_id"] != rows["clamped"]["envelope_id"]

    assert rows["declared"]["horizon"] == FIXTURE_HORIZON_S
    assert rows["clamped"]["horizon"] is None

    for source in ("declared", "clamped"):
        assert rows[source]["geometry_wkb"] is not None
        assert rows[source]["config_id"] is None
    stored = store.from_wkb(rows["declared"]["geometry_wkb"])
    assert stored.equals(records.declarations[0].envelope())


def test_the_outer_bracket_is_retained_for_computed_envelopes_only(attested) -> None:
    """Issue #82: the artifact carries the other side of the bracket."""
    out, _ = attested
    rows = _envelope_rows(out)
    by_source = {str(r["source"]): [] for r in rows}
    for row in rows:
        by_source[str(row["source"])].append(row)
    assert {"computed", "declared", "clamped"} <= set(by_source)

    for row in by_source["computed"]:
        assert row["outer_area"] is not None and row["outer_radius"] is not None
        assert row["outer_area"] >= row["area"], (
            "the outer set does not contain the sampled one, so the two are not "
            "a bracket and reporting them together would be misleading."
        )
        assert 0.0 < row["outer_radius"] <= computed_bound(SCENARIOS[
            "declared_violation"
        ].world.limits) + 1e-9, (
            "the retained radius is outside the workspace disc, which the outer "
            "set is intersected with; tightening a bound cannot loosen it."
        )
    for source in ("declared", "clamped"):
        for row in by_source[source]:
            assert row["outer_area"] is None and row["outer_radius"] is None


def test_the_retained_bracket_is_the_region_enforcement_would_compute(attested) -> None:
    """The scalars are not a summary of something else: they are that region."""
    out, _ = attested
    conn = store.connect(out)
    try:
        substep = float(store.get_meta(conn, graph.META_SUBSTEP_DT))
        row = conn.execute(
            "SELECT e.area AS area, e.horizon AS horizon, "
            "e.outer_area AS outer_area, e.outer_radius AS outer_radius, "
            "c.q AS q, c.qd AS qd "
            "FROM envelope e JOIN robot_config c ON c.config_key = e.config_key "
            "WHERE e.source = 'computed' ORDER BY e.envelope_key LIMIT 1"
        ).fetchone()
    finally:
        conn.close()

    limits = SCENARIOS["declared_violation"].world.limits
    state = ProprioState(
        t=0.0,
        q=np.asarray([float(v) for v in str(row["q"]).split(",")]),
        qd=np.asarray([float(v) for v in str(row["qd"]).split(",")]),
        base_vel=None,
    )
    region = outer_envelope(
        state, limits, float(row["horizon"]), ORIGIN_FRAME, substep
    )
    assert row["outer_area"] == pytest.approx(quantize_area(region.area))
    assert row["outer_radius"] == pytest.approx(
        quantize_distance(outer_radius(region, ORIGIN_FRAME))
    )


def test_the_retained_bracket_is_a_fixed_base_bracket_and_cannot_pretend_otherwise(
    attested,
) -> None:
    """The recompute argument holds because the demo robot cannot drive (#163)."""
    limits = SCENARIOS["declared_violation"].world.limits
    assert all(
        float(getattr(limits, name)) == 0.0 for name in type(limits).BASE_BOUND_FIELDS
    ), (
        "the demo world's base can move. Every retained outer bracket is then a "
        "region computed for a vehicle whose velocity the artifact never "
        "recorded, and docs/limitations.md §9 and §10 are stale."
    )
    assert "nonholonomic" not in outer_envelope_looseness(limits), (
        "the demo world publishes the mobile caveat, so a reader of a "
        "fixed-base artifact is being told about looseness it does not have."
    )

    out, _ = attested
    conn = store.connect(out)
    try:
        substep = float(store.get_meta(conn, graph.META_SUBSTEP_DT))
        row = conn.execute(
            "SELECT e.horizon AS horizon, c.q AS q, c.qd AS qd "
            "FROM envelope e JOIN robot_config c ON c.config_key = e.config_key "
            "WHERE e.source = 'computed' ORDER BY e.envelope_key LIMIT 1"
        ).fetchone()
    finally:
        conn.close()

    state = ProprioState(
        t=0.0,
        q=np.asarray([float(v) for v in str(row["q"]).split(",")]),
        qd=np.asarray([float(v) for v in str(row["qd"]).split(",")]),
        base_vel=None,
    )
    mobile = replace(
        limits,
        base_v_max=0.8,
        base_a_max=1.5,
        base_omega_max=1.2,
        base_alpha_max=2.5,
    )
    with pytest.raises(ValueError, match="base_vel is None"):
        outer_envelope(state, mobile, float(row["horizon"]), ORIGIN_FRAME, substep)


def test_an_outer_bracket_on_something_that_is_not_a_reachable_set_is_refused(
    seeded,
) -> None:
    """NEGATIVE, both directions. A number nothing computed must not get in."""
    with pytest.raises(store.StoreError, match="computed envelope"):
        store.insert_envelope(
            seeded,
            "env_declared_bracket",
            envelope_hash=_HASH_B,
            area=0.25,
            geometry=Point(0.0, 0.0).buffer(0.5),
            config_id=None,
            horizon=0.2,
            source="declared",
            outer_area=0.5,
            outer_radius=0.95,
            outer_geometry=Point(0.0, 0.0).buffer(0.95),
        )
    with pytest.raises(store.StoreError, match="computed envelope"):
        store.insert_envelope(
            seeded,
            "env_computed_unbracketed",
            envelope_hash=_HASH_B,
            area=0.25,
            geometry=Point(0.0, 0.0).buffer(0.5),
            config_id="cfg_0",
            horizon=0.2,
            source="computed",
            outer_area=None,
            outer_radius=None,
            outer_geometry=None,
        )


def test_half_a_bracket_is_refused(seeded) -> None:
    """NEGATIVE. One projection without the other reads as a whole answer."""
    with pytest.raises(store.StoreError, match="half a bracket"):
        store.insert_envelope(
            seeded,
            "env_half",
            envelope_hash=_HASH_B,
            area=0.25,
            geometry=Point(0.0, 0.0).buffer(0.5),
            config_id="cfg_0",
            horizon=0.2,
            source="computed",
            outer_area=0.5,
            outer_radius=None,
            outer_geometry=Point(0.0, 0.0).buffer(0.95),
        )


def test_enforced_exists_for_a_clamp_and_for_nothing_else(attested) -> None:
    """A PERMIT bounds nothing; a VETO and a SAFE_STATE permit no action to"""
    out, records = attested
    rows = _edges(out, edge_type="ENFORCED")
    clamps = [v for v in records.verdicts if v.outcome == "CLAMP"]
    assert clamps, "precondition failed: this fixture produced no clamp"
    assert {str(r["src_id"]) for r in rows} == {v.verdict_id for v in clamps}


def test_the_artifact_says_whether_it_was_given_a_record_stream(
    tmp_path: Path,
) -> None:
    """An empty `declaration` table is two different facts and it has to say"""
    csv, records = _held_attested(tmp_path)

    with_records = tmp_path / "with.sqlite"
    _build(csv, with_records, records=records)
    meta = _meta(with_records)
    assert meta[graph.META_ATTESTATION_RECORDS] == "present"
    assert meta[graph.META_DECLARATION_COUNT] == str(len(records.declarations))
    assert meta[graph.META_VERDICT_COUNT] == str(len(records.verdicts))
    assert graph.ATTESTATION_RETENTION == meta[graph.META_ATTESTATION_RETENTION]

    none_given = tmp_path / "none.sqlite"
    _build(csv, none_given)
    meta = _meta(none_given)
    assert meta[graph.META_ATTESTATION_RECORDS] == "absent"
    assert graph.META_DECLARATION_COUNT not in meta

    produced_none = tmp_path / "empty.sqlite"
    result = _build(
        csv,
        produced_none,
        records=AttestationRecords(
            declarations=(), verdicts=(), acknowledgments=()
        ),
    )
    meta = _meta(produced_none)
    assert meta[graph.META_ATTESTATION_RECORDS] == "present"
    assert meta[graph.META_DECLARATION_COUNT] == "0"
    assert result.nodes["Declaration"] == 0


def test_the_attestation_layer_is_deterministic(tmp_path: Path) -> None:
    """AGENTS.md rule 2, over the half of the artifact that carries MACs."""
    csv, records = _held_attested(tmp_path)
    again = _records_for(csv, SCENARIOS["contact"], tmp_path)
    assert again == records, "the producer is not deterministic; the build cannot be"

    a = tmp_path / "a.sqlite"
    b = tmp_path / "b.sqlite"
    _build(csv, a, records=records)
    _build(csv, b, records=again)
    assert a.read_bytes() == b.read_bytes()


# --- the enforcement occurrences ------------------------------------------


def _verdict_chain(specs) -> tuple[Verdict, ...]:
    """A signed, chained verdict stream from `(t, outcome, fault)` triples."""
    clamped = envelope_wkb(Point(0.0, 0.0).buffer(0.5))
    out: list[Verdict] = []
    prev = GENESIS_HASH
    for i, (t, outcome, fault) in enumerate(specs):
        verdict = Verdict(
            verdict_id=f"synthetic-verdict-{i:05d}",
            declaration_id=None,
            seq=i,
            t=t,
            outcome=outcome,
            fault=fault,
            clamped_envelope=clamped if outcome == "CLAMP" else None,
            prev_hash=prev,
            mac=UNSIGNED_MAC,
        )
        signed = sign_verdict(verdict, FIXTURE_KEYRING.key("enforcement"))
        out.append(signed)
        prev = chain_hash(signed, prev)
    return tuple(out)


_OCCURRENCE_WALK = (
    (0.00, "PERMIT", None),
    (0.02, "SAFE_STATE", "watchdog_expiry"),
    (0.04, "SAFE_STATE", "watchdog_expiry"),
    (0.06, "PERMIT", None),
    (0.08, "CLAMP", "declaration_action_mismatch"),
    (0.10, "VETO", "unattributed"),
    (0.12, "SAFE_STATE", "escalation_failure"),
    (0.14, "PERMIT", None),
)
_OCCURRENCE_WALK_EXPECTED = (
    "safe_state_entered",
    "reintegrated",
    "action_clamped",
    "declaration_vetoed",
    "escalation_failed",
    "reintegrated",
)


def test_the_five_enforcement_occurrences_are_emitted(tmp_path: Path) -> None:
    """Every verdict-derived occurrence type, and the two suppressions."""
    csv = _held_stream(tmp_path / "held.csv", 8)
    out = tmp_path / "held.sqlite"
    _build(
        csv,
        out,
        records=AttestationRecords(
            declarations=(), verdicts=_verdict_chain(_OCCURRENCE_WALK),
            acknowledgments=(),
        ),
    )

    enforcement = {
        name
        for name, spec in store.OCCURRENCE_SPECS.items()
        if name
        in (
            "declaration_vetoed",
            "action_clamped",
            "safe_state_entered",
            "reintegrated",
            "escalation_failed",
        )
    }
    got = tuple(
        str(row["type"])
        for row in _occurrences(out)
        if str(row["type"]) in enforcement
    )
    assert got == _OCCURRENCE_WALK_EXPECTED
    assert enforcement <= set(got), "a type in the vocabulary was never reachable"

    for row in _occurrences(out):
        if str(row["type"]) in enforcement:
            assert row["layer"] == "A"
            assert row["entity_id"] is None
            assert str(row["reason"]).strip()


def test_a_permitted_run_produces_no_enforcement_occurrence(tmp_path: Path) -> None:
    """THE NEGATIVE for the rule above, on a stream where nothing goes wrong."""
    csv, records = _held_attested(tmp_path)
    assert {v.outcome for v in records.verdicts} == {"PERMIT"}, (
        "precondition failed: this fixture was supposed to be compliant"
    )

    without = tmp_path / "without.sqlite"
    with_records = tmp_path / "with.sqlite"
    _build(csv, without)
    _build(csv, with_records, records=records)
    assert Counter(str(r["type"]) for r in _occurrences(without)) == Counter(
        str(r["type"]) for r in _occurrences(with_records)
    )


# --- the negatives ---------------------------------------------------------


def test_the_store_does_not_launder_a_bad_mac(tmp_path: Path) -> None:
    """THE NEGATIVE TEST: persistence must not make a broken record verify."""
    csv, records = _held_attested(tmp_path)
    good = records.declarations[0]
    assert (
        verify_declaration(good, FIXTURE_KEYRING.key("policy")).state is MacState.VALID
    )

    flipped = ("0" if good.mac[0] != "0" else "1") + good.mac[1:]
    tampered = replace(good, mac=flipped)

    conn = store.create(tmp_path / "laundry.sqlite", record_tables=True)
    try:
        store.insert_declaration(conn, tampered)
        conn.commit()
        read_back = store.read_declarations(conn)
    finally:
        conn.close()

    assert len(read_back) == 1
    assert read_back[0] == tampered
    assert (
        verify_declaration(read_back[0], FIXTURE_KEYRING.key("policy")).state
        is MacState.INVALID
    )


def test_a_verdict_naming_a_declaration_that_is_not_there_is_refused(
    tmp_path: Path,
) -> None:
    """THE NEGATIVE: an ADJUDICATED edge to nothing is an answer nobody can"""
    csv, records = _held_attested(tmp_path)
    verdict = next(v for v in records.verdicts if v.declaration_id is not None)

    conn = store.create(tmp_path / "dangling.sqlite", record_tables=True)
    try:
        with pytest.raises(store.StoreError, match="no Declaration node"):
            store.insert_verdict(conn, verdict)
    finally:
        conn.close()


def test_a_verdict_naming_no_declaration_is_stored_and_gets_no_edge(
    tmp_path: Path,
) -> None:
    """The other side of it: `declaration_id=None` is a *finding*, not a gap."""
    csv = _held_stream(tmp_path / "held.csv", 8)
    out = tmp_path / "held.sqlite"
    verdicts = _verdict_chain([(0.0, "SAFE_STATE", "watchdog_expiry")])
    result = _build(
        csv,
        out,
        records=AttestationRecords(
            declarations=(), verdicts=verdicts, acknowledgments=()
        ),
    )
    assert result.nodes["Verdict"] == 1
    assert result.edges["ADJUDICATED"] == 0
    conn = store.connect(out)
    try:
        assert store.read_verdicts(conn) == list(verdicts)
    finally:
        conn.close()


@pytest.mark.parametrize("drop", [0, 1])
def test_a_record_stream_that_is_not_one_chain_is_refused(
    tmp_path: Path, drop: int
) -> None:
    """THE NEGATIVE for `FOLLOWS`: no edge is written across a break."""
    csv, records = _held_attested(tmp_path, n_frames=60)
    assert len(records.verdicts) > 3
    broken = tuple(v for i, v in enumerate(records.verdicts) if i != drop)

    with pytest.raises(GraphBuildError, match="genesis|consecutive"):
        _build(
            csv,
            tmp_path / "broken.sqlite",
            records=AttestationRecords(
                declarations=records.declarations, verdicts=broken,
                acknowledgments=(),
            ),
        )
    assert not (tmp_path / "broken.sqlite").exists(), (
        "a refused build must leave no artifact: a half-written one queries "
        "cleanly and is missing everything after the failure."
    )


def test_a_record_that_was_altered_after_signing_breaks_its_successors_link(
    tmp_path: Path,
) -> None:
    """The same check, doing the job it is really there for."""
    csv, records = _held_attested(tmp_path, n_frames=60)
    altered = list(records.verdicts)
    altered[1] = replace(altered[1], t=altered[1].t + 1.0)

    with pytest.raises(GraphBuildError, match="consecutive"):
        _build(
            csv,
            tmp_path / "altered.sqlite",
            records=AttestationRecords(
                declarations=records.declarations, verdicts=tuple(altered),
                acknowledgments=(),
            ),
        )


def test_records_must_be_records(tmp_path: Path) -> None:
    """An object that resembles a record has not been through the validation"""
    with pytest.raises(GraphBuildError, match="not a Declaration"):
        AttestationRecords(declarations=("decl-0",), verdicts=(), acknowledgments=())
    with pytest.raises(GraphBuildError, match="must be a tuple"):
        AttestationRecords(declarations=[], verdicts=(), acknowledgments=())
    csv = _held_stream(tmp_path / "held.csv", 4)
    with pytest.raises(GraphBuildError, match="AttestationRecords or None"):
        _build(csv, tmp_path / "held.sqlite", records=("not", "records"))


def _chain_across_an_acknowledgment() -> tuple[Verdict, Acknowledgment, Verdict]:
    """A real enforcement chain with an acknowledgment in the middle of it."""
    key = FIXTURE_KEYRING.key("enforcement")
    passivating = sign_verdict(
        Verdict(
            verdict_id="synthetic-verdict-00000",
            declaration_id=None,
            seq=0,
            t=0.00,
            outcome="VETO",
            fault="no_declaration",
            clamped_envelope=None,
            prev_hash=GENESIS_HASH,
            mac=UNSIGNED_MAC,
        ),
        key,
    )
    ack = sign_acknowledgment(
        Acknowledgment(
            ack_id="synthetic-ack-00000",
            verdict_id=passivating.verdict_id,
            seq=1,
            t=0.02,
            fault="no_declaration",
            reason="operator inspected the cell and cleared it to resume",
            prev_hash=chain_hash(passivating, passivating.prev_hash),
            mac=UNSIGNED_MAC,
        ),
        key,
    )
    resumed = sign_verdict(
        Verdict(
            verdict_id="synthetic-verdict-00002",
            declaration_id=None,
            seq=2,
            t=0.04,
            outcome="PERMIT",
            fault=None,
            clamped_envelope=None,
            prev_hash=chain_hash(ack, ack.prev_hash),
            mac=UNSIGNED_MAC,
        ),
        key,
    )
    return passivating, ack, resumed


def test_an_acknowledgment_is_not_a_verdict(tmp_path: Path) -> None:
    """THE REFUSAL THAT SURVIVED ISSUE #247, unchanged and for its own reason."""
    _, ack, _ = _chain_across_an_acknowledgment()
    assert (
        verify_acknowledgment(ack, FIXTURE_KEYRING.key("enforcement")).state
        is MacState.VALID
    ), "the record offered below must be a valid one, or the refusal is about the MAC"
    with pytest.raises(GraphBuildError, match="not a Verdict"):
        AttestationRecords(declarations=(), verdicts=(ack,), acknowledgments=())


def test_a_run_containing_an_acknowledgment_is_stored(tmp_path: Path) -> None:
    """WHAT ISSUE #247 CHANGED: the same three records now build (issue #110)."""
    csv = _held_stream(tmp_path / "held.csv", 4)
    passivating, ack, resumed = _chain_across_an_acknowledgment()
    out = tmp_path / "across.sqlite"

    result = _build(
        csv,
        out,
        records=AttestationRecords(
            declarations=(),
            verdicts=(passivating, resumed),
            acknowledgments=(ack,),
        ),
    )
    assert result.nodes["Acknowledgment"] == 1
    assert result.nodes["Verdict"] == 2
    assert result.edges["ACKNOWLEDGED"] == 1
    assert result.edges["FOLLOWS"] == 2

    edge = _edges(out, edge_type="ACKNOWLEDGED")[0]
    assert (edge["src_id"], edge["dst_id"]) == (ack.ack_id, passivating.verdict_id)
    assert edge["src_kind"] == "Acknowledgment"
    assert edge["dst_kind"] == "Verdict"
    assert edge["layer"] == "A", (
        "an acknowledgment is attestation-shaped, not perception-shaped "
        "(docs/sufficiency.md §5.10)"
    )

    conn = _conn(out)
    try:
        assert store.get_meta(conn, "acknowledgment_count") == "1"
        stored = store.read_acknowledgments(conn)
    finally:
        conn.close()
    assert [a.ack_id for a in stored] == [ack.ack_id]
    assert stored[0] == ack, "the record is stored verbatim or it is not evidence"


def test_an_acknowledgment_dropped_from_the_stream_is_still_refused(
    tmp_path: Path,
) -> None:
    """THE NEGATIVE, and it is the old refusal doing its remaining job."""
    csv = _held_stream(tmp_path / "held.csv", 4)
    passivating, _, resumed = _chain_across_an_acknowledgment()

    _build(
        csv,
        tmp_path / "before.sqlite",
        records=AttestationRecords(
            declarations=(), verdicts=(passivating,), acknowledgments=()
        ),
    )
    assert (tmp_path / "before.sqlite").exists(), (
        "the control build failed, so the refusal below proves nothing about "
        "the acknowledgment"
    )

    with pytest.raises(GraphBuildError, match="consecutive"):
        _build(
            csv,
            tmp_path / "across.sqlite",
            records=AttestationRecords(
                declarations=(), verdicts=(passivating, resumed),
                acknowledgments=(),
            ),
        )
    assert not (tmp_path / "across.sqlite").exists(), (
        "a refused build must leave no artifact behind"
    )


def test_an_acknowledgment_naming_a_verdict_the_artifact_lacks_is_refused(
    tmp_path: Path,
) -> None:
    """THE OTHER NEGATIVE, one level down: `store.insert_acknowledgment` refuses."""
    _, ack, _ = _chain_across_an_acknowledgment()
    conn = store.create(tmp_path / "records.sqlite", record_tables=True)
    try:
        with pytest.raises(store.StoreError, match="Verdict"):
            store.insert_acknowledgment(conn, ack)
    finally:
        conn.close()


def _modules_calling(method: str) -> list[str]:
    """Which modules of the package contain a call to `Enforcer.<method>`."""
    return sorted(
        path.name
        for path in Path(graph.__file__).parent.glob("*.py")
        if f".{method}(" in path.read_text()
    )


def test_the_package_produces_an_acknowledgment() -> None:
    """THE INVERSE OF THE OLD CLAIM, and it is the defect issue #247 closed."""
    assert "graph.py" in _modules_calling("adjudicate"), (
        "the search found no caller of Enforcer.adjudicate either, so it cannot "
        "be trusted to find a caller of Enforcer.acknowledge"
    )
    assert "graph.py" in _modules_calling("acknowledge"), (
        f"{_modules_calling('acknowledge')} call Enforcer.acknowledge, and the "
        "record-stream producer is not among them. No fixture can then produce "
        "one, and 'was the passivation acknowledged' goes back to being a "
        "question this artifact cannot be asked (issue #247)."
    )


def test_a_shipped_fixture_produces_an_acknowledgment(tmp_path: Path) -> None:
    """THE EXERCISABLE HALF, and the specific defect issue #247 exists to close."""
    scn = replace(SCENARIOS["stale_declaration"], dt=0.05)
    csv = _scenario_stream(scn, scn.dt, tmp_path / "stale.csv")
    records = _records_for(csv, scn, tmp_path)
    assert len(records.acknowledgments) == 1, (
        "the shipped fixture produced no acknowledgment, so nothing below "
        "exercises the query this issue added"
    )
    ack = records.acknowledgments[0]
    passivating = {v.verdict_id for v in records.verdicts if v.outcome == "VETO"}
    assert ack.verdict_id in passivating, (
        "the acknowledgment names a verdict that did not passivate the run"
    )

    out = tmp_path / "stale.sqlite"
    result = _build(csv, out, records=records)
    assert result.nodes["Acknowledgment"] == 1
    assert result.edges["ACKNOWLEDGED"] == 1

    conn = _conn(out)
    try:
        assert store.read_acknowledgments(conn) == [ack]
    finally:
        conn.close()

    control_scn = replace(SCENARIOS["no_declaration"], dt=0.05)
    control_csv = _scenario_stream(
        control_scn, control_scn.dt, tmp_path / "control.csv"
    )
    control = _records_for(control_csv, control_scn, tmp_path)
    assert control.acknowledgments == (), (
        "a fixture that states no acknowledged_at produced one anyway, so the "
        "assertion above is not about this fixture"
    )


def test_a_clamped_envelope_carrying_a_horizon_is_refused(seeded) -> None:
    """THE NEGATIVE for the nullable column: the two directions are tied."""
    disc = Point(0.0, 0.0).buffer(0.4)
    with pytest.raises(store.StoreError, match="clamped bound"):
        store.insert_envelope(
            seeded,
            "env_clamped",
            envelope_hash=_HASH_B,
            area=0.5,
            geometry=disc,
            config_id=None,
            horizon=0.2,
            source="clamped",
            outer_area=None,
            outer_radius=None,
            outer_geometry=None,
        )
    with pytest.raises(store.StoreError, match="clamped bound"):
        store.insert_envelope(
            seeded,
            "env_declared",
            envelope_hash=_HASH_B,
            area=0.5,
            geometry=disc,
            config_id=None,
            horizon=None,
            source="declared",
            outer_area=None,
            outer_radius=None,
            outer_geometry=None,
        )


def test_a_follows_edge_must_say_which_records_it_joins(seeded) -> None:
    """THE NEGATIVE for the one polymorphic edge type. No likeliest kind."""
    with pytest.raises(store.StoreError, match="has to be stated"):
        store.open_edge(seeded, "FOLLOWS", "a", "b", 0.0)
    with pytest.raises(store.StoreError, match="cannot run from"):
        store.open_edge(
            seeded, "FOLLOWS", "a", "b", 0.0, src_kind="Envelope", dst_kind="Envelope"
        )
    # And the converse: a fixed-endpoint type does not take one either.
    with pytest.raises(store.StoreError, match="always runs from"):
        store.open_edge(
            seeded, "HAS_ENVELOPE", "cfg_0", "env_0", 0.0, src_kind="Verdict"
        )


# --- the CLI ---------------------------------------------------------------


def test_cli_builds_the_attestation_layer(tmp_path: Path, capsys) -> None:
    """The deliverable end to end: a stream and a keyring in, records out."""
    csv = _held_stream(tmp_path / "held.csv", 8)
    out = tmp_path / "held.sqlite"
    code = graph.main(
        [
            "build",
            str(csv),
            "--out",
            str(out),
            "--horizon",
            "0.1",
            "--n-samples",
            "4",
            "--substep-dt",
            "0.05",
            "--keyring",
            str(_keyring_file(tmp_path)),
            "--replan-interval",
            str(FIXTURE_REPLAN_S),
            "--declaration-horizon",
            str(FIXTURE_HORIZON_S),
            "--watchdog-period",
            str(FIXTURE_WATCHDOG_S),
            *IDENTITY_ARGV,
            *DISCLOSURE_ARGV,
        ]
    )
    assert code == 0
    conn = store.connect(out)
    try:
        assert store.read_declarations(conn)
        assert store.read_verdicts(conn)
    finally:
        conn.close()
    assert _meta(out)[graph.META_ATTESTATION_RECORDS] == "present"


@pytest.mark.parametrize(
    "omit",
    ["--replan-interval", "--declaration-horizon", "--watchdog-period"],
)
def test_cli_refuses_a_keyring_without_the_parameters_it_needs(
    tmp_path: Path, omit: str
) -> None:
    """THE NEGATIVE for the never-invent-a-default rule at the CLI."""
    csv = _held_stream(tmp_path / "held.csv", 4)
    argv = [
        "build",
        str(csv),
        "--out",
        str(tmp_path / "held.sqlite"),
        "--keyring",
        str(_keyring_file(tmp_path)),
        "--replan-interval",
        "0.5",
        "--declaration-horizon",
        "0.5",
        "--watchdog-period",
        "1.0",
        *IDENTITY_ARGV,
        *DISCLOSURE_ARGV,
    ]
    at = argv.index(omit)
    del argv[at : at + 2]
    with pytest.raises(SystemExit) as excinfo:
        graph.main(argv)
    assert excinfo.value.code == graph.EXIT_USAGE
    assert not (tmp_path / "held.sqlite").exists()


def test_cli_refuses_the_parameters_without_a_keyring(tmp_path: Path) -> None:
    """The other direction: nothing signs a declaration without a keyring, so"""
    csv = _held_stream(tmp_path / "held.csv", 4)
    with pytest.raises(SystemExit) as excinfo:
        graph.main(
            [
                "build",
                str(csv),
                "--out",
                str(tmp_path / "held.sqlite"),
                "--replan-interval",
                "0.5",
                *IDENTITY_ARGV,
                *DISCLOSURE_ARGV,
            ]
        )
    assert excinfo.value.code == graph.EXIT_USAGE


@pytest.mark.parametrize(
    "omit", ["--run-start", "--unit-id", "--operator-id"]
)
def test_cli_refuses_a_build_with_no_identity(
    tmp_path: Path, capsys, omit: str
) -> None:
    """THE NEGATIVE for "required, no default" (issue #83)."""
    csv = _held_stream(tmp_path / "held.csv", 4)
    out = tmp_path / "held.sqlite"
    argv = ["build", str(csv), "--out", str(out), *IDENTITY_ARGV, *DISCLOSURE_ARGV]
    at = argv.index(omit)
    del argv[at : at + 2]

    with pytest.raises(SystemExit) as excinfo:
        graph.main(argv)
    assert excinfo.value.code == graph.EXIT_USAGE
    assert omit in capsys.readouterr().err
    assert not out.exists()


def test_cli_refuses_a_run_start_that_is_not_an_instant(
    tmp_path: Path, capsys
) -> None:
    """Supplied but unusable is its own outcome, and it is not a pass."""
    csv = _held_stream(tmp_path / "held.csv", 4)
    out = tmp_path / "held.sqlite"
    code = graph.main(
        [
            "build",
            str(csv),
            "--out",
            str(out),
            "--run-start",
            "2026-08-21T09:00:00",
            "--unit-id",
            "unit-7",
            "--operator-id",
            "op-day",
            *DISCLOSURE_ARGV,
        ]
    )
    assert code == graph.EXIT_USAGE
    assert "offset" in capsys.readouterr().err
    assert not out.exists()


def test_cli_refuses_a_blank_identifier(tmp_path: Path, capsys) -> None:
    """A blank id reads as an absent one in every `meta` dump, having been"""
    csv = _held_stream(tmp_path / "held.csv", 4)
    out = tmp_path / "held.sqlite"
    code = graph.main(
        [
            "build",
            str(csv),
            "--out",
            str(out),
            "--run-start",
            "2026-08-21T09:00:00Z",
            "--unit-id",
            "   ",
            "--operator-id",
            "op-day",
            *DISCLOSURE_ARGV,
        ]
    )
    assert code == graph.EXIT_USAGE
    assert "unit_id" in capsys.readouterr().err
    assert not out.exists()


def test_cli_refuses_a_keyring_it_cannot_read(tmp_path: Path, capsys) -> None:
    """A could-not-evaluate, named, and no artifact written."""
    csv = _held_stream(tmp_path / "held.csv", 4)
    bad = tmp_path / "not-a-keyring.json"
    bad.write_text("{}\n", encoding="utf-8")
    code = graph.main(
        [
            "build",
            str(csv),
            "--out",
            str(tmp_path / "held.sqlite"),
            "--keyring",
            str(bad),
            "--replan-interval",
            "0.5",
            "--declaration-horizon",
            "0.5",
            "--watchdog-period",
            "1.0",
            *IDENTITY_ARGV,
            *DISCLOSURE_ARGV,
        ]
    )
    assert code == graph.EXIT_USAGE
    assert "keyring" in capsys.readouterr().err
    assert not (tmp_path / "held.sqlite").exists()


def test_the_artifact_is_written_at_the_page_size_the_store_states(
    tmp_path: Path,
) -> None:
    """The header says what `reg.store.PAGE_SIZE` says, on a real build."""
    csv = _held_stream(tmp_path / "held.csv", 6)
    out = tmp_path / "held.sqlite"
    _build(csv, out)

    conn = store.connect(out)
    try:
        assert int(conn.execute("PRAGMA page_size").fetchone()[0]) == store.PAGE_SIZE
    finally:
        conn.close()

    assert 512 <= store.PAGE_SIZE <= 65536
    assert store.PAGE_SIZE & (store.PAGE_SIZE - 1) == 0


def test_create_refuses_a_page_size_that_did_not_take(
    tmp_path: Path, monkeypatch
) -> None:
    """THE NEGATIVE for the check above. Feed it a page size SQLite will not use."""
    monkeypatch.setattr(store, "PAGE_SIZE", 1000)
    with pytest.raises(store.StoreError, match="page size"):
        store.create(tmp_path / "wrong-page-size.sqlite", record_tables=False)


def test_a_store_created_without_the_record_tables_does_not_have_them(
    tmp_path: Path,
) -> None:
    conn = store.create(tmp_path / "none.sqlite", record_tables=False)
    try:
        assert store.has_record_tables(conn) is False
        tables = {
            str(row["name"])
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert not tables & store.RECORD_TABLE_NAMES
        # Everything else is still there: this is two tables, not a level.
        assert {
            "meta",
            "node",
            "envelope",
            "entity",
            "robot_config",
            "edge",
            "occurrence",
        } <= tables
    finally:
        conn.close()

    with_records = store.create(tmp_path / "with.sqlite", record_tables=True)
    try:
        assert store.has_record_tables(with_records) is True
    finally:
        with_records.close()


def test_half_a_record_layer_is_a_could_not_evaluate(tmp_path: Path) -> None:
    """NEGATIVE. One table without the other is neither state, so it is refused."""
    conn = store.create(tmp_path / "half.sqlite", record_tables=True)
    try:
        conn.execute("DROP TABLE declaration")
        conn.commit()
        with pytest.raises(store.StoreError, match="both tables or neither"):
            store.has_record_tables(conn)
    finally:
        conn.close()


def test_the_record_layer_refuses_rather_than_answering_from_a_missing_table(
    tmp_path: Path,
) -> None:
    """NEGATIVE. Every way into the record tables says what is missing."""
    csv, records = _held_attested(tmp_path)
    conn = store.create(tmp_path / "none.sqlite", record_tables=False)
    try:
        for call in (
            lambda: store.read_declarations(conn),
            lambda: store.read_verdicts(conn),
            lambda: store.insert_declaration(conn, records.declarations[0]),
            lambda: store.insert_verdict(conn, records.verdicts[0]),
        ):
            with pytest.raises(store.StoreError, match="attestation_records"):
                call()

        store.insert_envelope(
            conn,
            "env_0",
            envelope_hash=_HASH_A,
            area=0.25,
            geometry=Point(0.0, 0.0).buffer(0.5),
            config_id=None,
            horizon=0.2,
            source="declared",
            outer_area=None,
            outer_radius=None,
            outer_geometry=None,
        )
        with pytest.raises(store.StoreError, match="attestation_records"):
            store.open_edge(conn, "DECLARED", "dec_0", "env_0", 0.0)
    finally:
        conn.close()


def test_node_counts_names_every_kind_even_where_the_table_is_absent(
    tmp_path: Path,
) -> None:
    """A missing key is indistinguishable from a genuine zero, so there are none."""
    csv, records = _held_attested(tmp_path)

    without = _build(csv, tmp_path / "without.sqlite")
    assert set(without.nodes) == set(store.NODE_TABLES)
    assert without.nodes["Declaration"] == 0
    assert without.nodes["Verdict"] == 0
    assert _meta(tmp_path / "without.sqlite")[graph.META_ATTESTATION_RECORDS] == "absent"

    with_records = _build(csv, tmp_path / "with.sqlite", records=records)
    assert set(with_records.nodes) == set(store.NODE_TABLES)
    assert with_records.nodes["Declaration"] == len(records.declarations)
    assert with_records.nodes["Verdict"] == len(records.verdicts)
    assert _meta(tmp_path / "with.sqlite")[graph.META_ATTESTATION_RECORDS] == "present"


def test_the_record_tables_follow_the_record_stream_and_nothing_else(
    tmp_path: Path,
) -> None:
    """`record_tables` is exactly `records is not None`, on both sides."""
    csv, records = _held_attested(tmp_path)
    cases = {
        "absent.sqlite": (None, False),
        "empty.sqlite": (
            AttestationRecords(declarations=(), verdicts=(), acknowledgments=()),
            True,
        ),
        "full.sqlite": (records, True),
    }
    for name, (given, expected) in cases.items():
        out = tmp_path / name
        _build(csv, out, records=given)
        conn = store.connect(out)
        try:
            assert store.has_record_tables(conn) is expected, name
        finally:
            conn.close()


def test_a_record_signed_before_the_change_still_verifies_after_it(
    tmp_path: Path,
) -> None:
    """**THE NEGATIVE FOR THE WHOLE CHANGE.** The MAC preimage must not move."""
    csv, records = _held_attested(tmp_path)
    declaration = records.declarations[0]
    verdict = next(v for v in records.verdicts if v.declaration_id is not None)
    clamp = next(
        (v for v in records.verdicts if v.clamped_envelope is not None), None
    )

    conn = store.create(tmp_path / "signed.sqlite", record_tables=True)
    try:
        for record in records.declarations:
            store.insert_declaration(conn, record)
        for record in records.verdicts:
            store.insert_verdict(conn, record)
        conn.commit()
        read_declarations = store.read_declarations(conn)
        read_verdicts = store.read_verdicts(conn)
    finally:
        conn.close()

    by_id = {d.declaration_id: d for d in read_declarations}
    assert by_id[declaration.declaration_id] == declaration
    assert (
        verify_declaration(
            by_id[declaration.declaration_id], FIXTURE_KEYRING.key("policy")
        ).state
        is MacState.VALID
    )

    verdicts_by_id = {v.verdict_id: v for v in read_verdicts}
    assert verdicts_by_id[verdict.verdict_id] == verdict
    # The one field that now travels through a join rather than a column.
    assert (
        verdicts_by_id[verdict.verdict_id].declaration_id == verdict.declaration_id
    )
    assert (
        verify_verdict(
            verdicts_by_id[verdict.verdict_id], FIXTURE_KEYRING.key("enforcement")
        ).state
        is MacState.VALID
    )

    assert len(read_declarations) == len(records.declarations)
    assert len(read_verdicts) == len(records.verdicts)
    assert read_declarations == sorted(
        records.declarations, key=lambda d: (d.seq, d.declaration_id)
    )
    assert read_verdicts == sorted(
        records.verdicts, key=lambda v: (v.seq, v.verdict_id)
    )
    if clamp is not None:
        assert (
            verdicts_by_id[clamp.verdict_id].clamped_envelope
            == clamp.clamped_envelope
        )


def test_the_four_tamper_modes_are_still_detected(tmp_path: Path) -> None:
    """**THE NEGATIVE FOR THE ENCODING.** Issue #49's four faults, after #55."""
    from reg.chain import ChainState, tamper, verify_chain

    csv, records = _held_attested(tmp_path, n_frames=12)
    out = tmp_path / "attested.sqlite"
    _build(csv, out, records=records)

    conn = store.connect(out)
    try:
        assert verify_chain(conn, FIXTURE_KEYRING).state is ChainState.VERIFIED, (
            "precondition failed: the untampered artifact does not verify, so a "
            "BROKEN verdict below would prove nothing"
        )
    finally:
        conn.close()

    faults = {
        "field": "declaration:first:horizon=9.5",
        "mac": f"declaration:first:mac={'0' * 64}",
        "prev_hash": f"verdict:last:prev_hash={'0' * 64}",
        "delete": "verdict:last:delete",
    }
    for name, spec in faults.items():
        copy = tmp_path / f"tampered-{name}.sqlite"
        report = tamper(out, copy, spec)
        conn = store.connect(copy)
        try:
            result = verify_chain(conn, FIXTURE_KEYRING)
        finally:
            conn.close()
        assert result.state is ChainState.BROKEN, f"{name} went undetected"
        named = {f.record_id for f in result.failures if f.record_id is not None}
        assert report.record_id in named, f"{name} did not name the record"


def test_the_edge_table_holds_no_identifier_text(tmp_path: Path) -> None:
    """The change, asserted structurally rather than assumed from a byte count."""
    csv, records = _held_attested(tmp_path)
    out = tmp_path / "shape.sqlite"
    _build(csv, out, records=records)

    conn = store.connect(out)
    try:
        columns = {
            str(row["name"]): str(row["type"]).upper()
            for row in conn.execute("PRAGMA table_info(edge)")
        }
        assert columns["src_key"] == "INTEGER"
        assert columns["dst_key"] == "INTEGER"
        assert "src_id" not in columns and "dst_id" not in columns

        # Nothing of any width but an integer reached the endpoint columns.
        assert conn.execute(
            "SELECT count(*) AS n FROM edge WHERE typeof(src_key) != 'integer' "
            "OR typeof(dst_key) != 'integer'"
        ).fetchone()["n"] == 0

        assert conn.execute(
            "SELECT count(*) AS n FROM edge e "
            "LEFT JOIN node s ON s.node_key = e.src_key "
            "LEFT JOIN node d ON d.node_key = e.dst_key "
            "WHERE s.node_id IS NULL OR d.node_id IS NULL"
        ).fetchone()["n"] == 0

        # And the three indexes issue #55 must not drop are all still there.
        indexes = {
            str(row["name"])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index' "
                "AND tbl_name = 'edge'"
            )
        }
        assert {"edge_by_layer", "edge_by_type_dst", "edge_by_interval"} <= indexes
    finally:
        conn.close()


def test_the_envelope_hash_is_thirty_two_bytes_and_reads_back_as_hex(
    tmp_path: Path,
) -> None:
    """Stored narrow, handed back wide. The digest on the wire does not change."""
    csv = _held_stream(tmp_path / "held.csv", 6)
    out = tmp_path / "held.sqlite"
    _build(csv, out)

    conn = store.connect(out)
    try:
        raw = conn.execute(
            "SELECT envelope_hash FROM envelope LIMIT 1"
        ).fetchone()["envelope_hash"]
        assert isinstance(raw, bytes)
        assert len(raw) == store.HASH_BYTES
    finally:
        conn.close()

    rows = _envelope_rows(out)
    assert rows
    for row in rows:
        digest = row["envelope_hash"]
        assert isinstance(digest, str)
        assert len(digest) == 2 * store.HASH_BYTES
        assert store.to_hash(digest).hex() == digest
        if row["geometry_wkb"] is not None:
            assert digest == envelope_hash(store.from_wkb(row["geometry_wkb"]))


def test_a_hash_that_is_not_a_full_width_digest_is_refused(seeded) -> None:
    """THE NEGATIVE for the codec. Each of these compares unequal to a real"""
    for bad, why in (
        ("abc", "not 32 bytes"),
        ("a1" * 16, "half width"),
        ("a1" * 33, "over width"),
        ("zz" * 32, "not hex"),
        (("a1" * 32).upper(), "uppercase, so it would not survive the round trip"),
    ):
        with pytest.raises(store.StoreError):
            store.to_hash(bad)
        with pytest.raises(store.StoreError):
            store.insert_envelope(
                seeded,
                f"env_{why}",
                envelope_hash=bad,
                area=0.25,
                geometry=Point(0.0, 0.0).buffer(0.5),
                config_id="cfg_0",
                horizon=0.2,
                source="computed",
                outer_area=0.5,
                outer_radius=0.95,
                outer_geometry=Point(0.0, 0.0).buffer(0.95),
            )
    with pytest.raises(store.StoreError, match="32"):
        store.from_hash(b"\x00" * 16)
    with pytest.raises(store.StoreError, match="from_hash"):
        store.from_hash("a1" * 32)  # type: ignore[arg-type]

    # And the schema refuses it too, not only the Python guard.
    with pytest.raises(sqlite3.IntegrityError):
        seeded.execute(
            "INSERT INTO envelope (envelope_key, envelope_hash, area, horizon, "
            "source, geometry_wkb) VALUES (98, X'00FF', 0.25, 0.2, 'computed', "
            "X'00')"
        )


def test_one_id_cannot_name_two_different_kinds_of_node(seeded) -> None:
    """THE NEGATIVE for the shared identity table."""
    with pytest.raises(store.StoreError, match="already the id of a"):
        store.insert_entity(seeded, "cfg_0", "crate", geometry=Point(3.0, 0.0).buffer(0.2))
    with pytest.raises(store.StoreError, match="already the id of a"):
        store.insert_robot_config(
            seeded,
            "env_0",
            "0.0,0.0",
            "0.0,0.0",
            base_pose=None,
            base_pose_source=None,
        )
    # And nothing was half-written: the RobotConfig is still a RobotConfig.
    assert store.node_key(seeded, "cfg_0") is not None
    assert (
        seeded.execute(
            "SELECT count(*) AS n FROM entity WHERE entity_key = ?",
            (store.node_key(seeded, "cfg_0"),),
        ).fetchone()["n"]
        == 0
    )


def test_node_key_refuses_to_resolve_an_id_the_artifact_never_held(seeded) -> None:
    """`None`, and never a plausible integer. `0` is a usable `node_key`, so an"""
    assert store.node_key(seeded, "nothing_here") is None
    assert store.node_id_of(seeded, 999_999) is None
    assert store.node_key(seeded, "cfg_0") == store.node_key(seeded, "cfg_0")
    assert store.node_id_of(seeded, store.node_key(seeded, "cfg_0")) == "cfg_0"


def test_dropping_a_node_kind_takes_its_identity_with_it(tmp_path: Path) -> None:
    """`drop_nodes` is for `reg.bench`'s coarser views, and it must not leave"""
    csv = _held_stream(tmp_path / "held.csv", 6)
    out = tmp_path / "held.sqlite"
    _build(csv, out)

    conn = store.connect(out)
    try:
        before = conn.execute("SELECT count(*) AS n FROM node").fetchone()["n"]
        envelopes = store.node_counts(conn)["Envelope"]
        assert envelopes > 0, "precondition failed: nothing to drop"
        conn.execute("DELETE FROM edge")
        store.drop_nodes(conn, "Envelope")
        after = conn.execute("SELECT count(*) AS n FROM node").fetchone()["n"]
        assert after == before - envelopes
        assert store.node_counts(conn)["Envelope"] == 0
        with pytest.raises(store.StoreError, match="not a node kind"):
            store.drop_nodes(conn, "Timestep")
    finally:
        conn.close()


def _posed_frame(frame_id: int, x: float, y: float = 0.0, theta: float = 0.0):
    """A frame that states where the base was. Layer B, and now writable."""
    from reg.types import BasePose, PoseSource

    return StateFrame(
        t=frame_id * DT,
        q=np.array(Q_HELD, dtype=float),
        qd=np.array(QD_HELD, dtype=float),
        human_pos=np.array([2.0, 0.0], dtype=float),
        human_vel=np.array([0.0, 0.0], dtype=float),
        base_vel=None,
        base_pose=BasePose(x=x, y=y, theta=theta, source=PoseSource.DEAD_RECKONED),
        objects=(OBSTACLE,),
    )


def _driven_stream(path: Path, n_frames: int = 6, *, theta: float = 0.0):
    """A run whose base drives along +x, one pose per frame."""
    return _write_stream(
        path, [_posed_frame(i, 0.05 * i, theta=theta) for i in range(n_frames)]
    )


def _config_rows(path: Path) -> list[sqlite3.Row]:
    """Every `robot_config` row with its readable id, in insertion order."""
    conn = store.connect(path)
    try:
        return list(
            conn.execute(
                "SELECT n.node_id AS config_id, rc.q AS q, rc.qd AS qd, "
                "rc.base_pose AS base_pose, "
                "rc.base_pose_source AS base_pose_source "
                "FROM robot_config rc JOIN node n ON n.node_key = rc.config_key "
                "ORDER BY rc.config_key"
            )
        )
    finally:
        conn.close()


def test_a_stream_that_states_a_base_pose_builds_and_the_pose_arrives(
    tmp_path: Path,
) -> None:
    """The refusal issue #177 put here is replaced by the thing it waited for."""
    csv = _driven_stream(tmp_path / "posed.csv")
    out = tmp_path / "posed.sqlite"
    _build(csv, out)
    assert out.exists()

    rows = _config_rows(out)
    assert rows, "precondition failed: the build retained no configuration at all"
    poses = {str(row["base_pose"]) for row in rows}
    assert poses <= {f"{0.05 * i:.6f},0.000000,0.000000" for i in range(6)}, poses
    assert len(poses) > 1, (
        "every retained configuration states the same pose, so this run does "
        "not exercise a base that moved"
    )
    for row in rows:
        assert row["base_pose"] is not None, row["config_id"]
        assert row["base_pose_source"] == "dead_reckoned", row["config_id"]

    conn = store.connect(out)
    try:
        assert store.get_meta(conn, store.META_BASE_FRAME) is None, (
            "a run whose base drove states no meta[base_frame]: it would be a "
            "second, contradictory claim about where the base was, and every "
            "retained outer_radius would be a radius about whichever centre the "
            "reader picked"
        )
    finally:
        conn.close()


def test_a_fixed_base_stream_still_writes_no_pose_and_states_its_base_frame(
    tmp_path: Path,
) -> None:
    """**The control.** Every fixture in this repository is bolted down."""
    csv = _held_stream(tmp_path / "held.csv", 6)
    out = tmp_path / "held.sqlite"
    _build(csv, out)

    rows = _config_rows(out)
    assert rows, "precondition failed: the build retained no configuration at all"
    for row in rows:
        assert row["base_pose"] is None, row["config_id"]
        assert row["base_pose_source"] is None, row["config_id"]

    conn = store.connect(out)
    try:
        bolted = store.get_meta(conn, store.META_BASE_FRAME)
        assert bolted == "0.000000,0.000000,0.000000", bolted
    finally:
        conn.close()


def test_the_pose_is_part_of_a_configuration_identity(tmp_path: Path) -> None:
    """A vehicle driving with a frozen arm is in a different place every frame."""
    frames = [_posed_frame(i, 0.05 * i) for i in range(6)]
    assert len({_joint_pair(f) for f in frames}) == 1, (
        "precondition failed: the arm moved, so distinct config ids would prove "
        "nothing about the pose"
    )
    csv = _write_stream(tmp_path / "frozen-arm.csv", frames)
    out = tmp_path / "frozen-arm.sqlite"
    _build(csv, out)

    rows = _config_rows(out)
    assert len({row["config_id"] for row in rows}) == len(rows)
    assert len({row["base_pose"] for row in rows}) == len(rows)


def _joint_pair(frame: StateFrame) -> tuple[tuple[float, ...], tuple[float, ...]]:
    return tuple(float(v) for v in frame.q), tuple(float(v) for v in frame.qd)


def _envelope_rows_with_pose(path: Path) -> list[sqlite3.Row]:
    """Every envelope row beside the base pose of the configuration it names."""
    conn = store.connect(path)
    try:
        return list(
            conn.execute(
                "SELECT n.node_id AS envelope_id, c.node_id AS config_id, "
                "e.geometry_wkb AS geometry_wkb, rc.base_pose AS base_pose "
                "FROM envelope e "
                "JOIN node n ON n.node_key = e.envelope_key "
                "LEFT JOIN robot_config rc ON rc.config_key = e.config_key "
                "LEFT JOIN node c ON c.node_key = e.config_key "
                "ORDER BY e.envelope_key"
            ).fetchall()
        )
    finally:
        conn.close()


def test_every_posed_envelope_row_carries_its_geometry(tmp_path: Path) -> None:
    """`GEOMETRY_RETENTION`'s posed clause, asserted against the file."""
    csv = _driven_stream(tmp_path / "posed.csv")
    out = tmp_path / "posed.sqlite"
    _build(csv, out)

    rows = _envelope_rows_with_pose(out)
    assert rows, "precondition failed: the build retained no envelope at all"
    posed = [row for row in rows if row["base_pose"] is not None]
    assert len(posed) == len(rows), (
        "precondition failed: this run states a pose on every frame, so every "
        "retained envelope should rest on a posed configuration"
    )
    for row in posed:
        assert row["geometry_wkb"] is not None, (
            f"envelope {row['envelope_id']} states "
            f"base_pose={row['base_pose']} and carries no geometry. Nothing in "
            "the file can recover that polygon: every term of the recomputation "
            "is body-frame and envelope_at refuses a posed configuration."
        )


def test_the_retained_polygon_is_the_body_frame_one_placed_at_the_pose(
    tmp_path: Path,
) -> None:
    """**What makes retaining it worth anything.** The region is in the room."""
    x, y, theta = 0.7, -0.4, 0.3
    held = _write_stream(
        tmp_path / "held.csv", [_frame(i, (2.0, 0.0)) for i in range(6)]
    )
    posed = _write_stream(
        tmp_path / "posed.csv",
        [_posed_frame(i, x, y=y, theta=theta) for i in range(6)],
    )
    held_out, posed_out = tmp_path / "held.sqlite", tmp_path / "posed.sqlite"
    _build(held, held_out)
    _build(posed, posed_out)

    body_frame = graph.envelope_at(_conn(held_out), 0.0)
    room_frame = graph.envelope_at(_conn(posed_out), 0.0)

    from shapely.affinity import affine_transform

    cos, sin = np.cos(theta), np.sin(theta)
    expected = affine_transform(body_frame, (cos, -sin, sin, cos, x, y))
    assert room_frame.equals_exact(expected, 0.0), (
        "the retained polygon is not the body-frame envelope placed at the "
        "pose. A region about the wrong centre is not a looser answer than the "
        "right one; it is an answer about somewhere else."
    )
    assert not room_frame.equals(body_frame), (
        "precondition failed: the pose used here does not move the region, so "
        "the assertion above would hold for a builder that ignored it"
    )


def test_the_retained_outer_boundary_is_placed_at_the_pose_too(
    tmp_path: Path,
) -> None:
    """The same failure one region out, and the retained boundary is new"""
    x, y, theta = 0.7, -0.4, 0.3
    held = _write_stream(
        tmp_path / "held.csv", [_frame(i, (2.0, 0.0)) for i in range(6)]
    )
    posed = _write_stream(
        tmp_path / "posed.csv",
        [_posed_frame(i, x, y=y, theta=theta) for i in range(6)],
    )
    held_out, posed_out = tmp_path / "held.sqlite", tmp_path / "posed.sqlite"
    _build(held, held_out)
    _build(posed, posed_out)

    def first_boundary(path: Path):
        rows = [r for r in _envelope_rows(path) if r["outer_wkb"] is not None]
        assert rows, f"{path.name} retained no outer boundary to compare"
        return store.from_wkb(rows[0]["outer_wkb"]), store.from_wkb(
            rows[0]["geometry_wkb"]
        )

    body_frame, body_inner = first_boundary(held_out)
    room_frame, room_inner = first_boundary(posed_out)

    from shapely.affinity import affine_transform

    cos, sin = np.cos(theta), np.sin(theta)
    expected = affine_transform(body_frame, (cos, -sin, sin, cos, x, y))
    assert room_frame.equals_exact(expected, 0.0), (
        "the retained outer boundary is not the body-frame set placed at the "
        "pose. A region the robot provably could not leave, stated about a "
        "point the robot was not at, is not a bound on anything."
    )
    assert not room_frame.equals(body_frame), (
        "precondition failed: the pose used here does not move the region, so "
        "the assertion above would hold for a builder that ignored it"
    )
    assert room_frame.contains(room_inner) and body_frame.contains(body_inner)


def test_the_separation_of_a_posed_run_is_measured_from_where_the_base_was(
    tmp_path: Path,
) -> None:
    """The other half of *in the room*, on the edges a report actually reads."""
    frames = [_posed_frame(i, 0.05 * i) for i in range(6)]
    csv = _write_stream(tmp_path / "approach.csv", frames)
    out = tmp_path / "approach.sqlite"
    _build(csv, out)

    distances = [
        float(row["min_distance"])
        for row in _edges(out, edge_type="SEPARATION", dst_id=HUMAN_ENTITY_ID)
    ]
    assert len(distances) >= 2, distances
    assert distances == sorted(distances, reverse=True), (
        "the human is straight ahead and the base drove towards it, so the "
        f"reported separation must fall: {distances}"
    )
    assert distances[0] - distances[-1] == pytest.approx(0.25, abs=2 * DISTANCE_TOL_M)


def test_a_has_envelope_edge_over_a_posed_configuration_is_layer_b(
    tmp_path: Path,
) -> None:
    """The room-frame taint, followed by the builder rather than met by it."""
    posed = _driven_stream(tmp_path / "posed.csv")
    posed_out = tmp_path / "posed.sqlite"
    _build(posed, posed_out)
    edges = _edges(posed_out, edge_type="HAS_ENVELOPE")
    assert edges, "precondition failed: no HAS_ENVELOPE edge was written"
    assert {row["layer"] for row in edges} == {"B"}

    held = _held_stream(tmp_path / "held.csv", 6)
    held_out = tmp_path / "held.sqlite"
    _build(held, held_out)
    control = _edges(held_out, edge_type="HAS_ENVELOPE")
    assert control, "precondition failed: no HAS_ENVELOPE edge in the control"
    assert {row["layer"] for row in control} == {"A"}, (
        "the control is not Layer A, so the assertion above would hold for a "
        "builder that tagged every envelope edge B"
    )


def test_envelope_at_reads_a_posed_polygon_back_and_never_recomputes_one(
    tmp_path: Path,
) -> None:
    """The retained polygon is returned, and the refusal behind it is intact."""
    csv = _driven_stream(tmp_path / "posed.csv")
    out = tmp_path / "posed.sqlite"
    _build(csv, out)

    conn = _conn(out)
    stored = graph.envelope_at(conn, 0.0)
    assert not stored.is_empty

    def _never(*args: object, **kwargs: object):
        raise AssertionError(
            "envelope_at recomputed a polygon for a posed configuration"
        )

    original = graph.compute_envelope
    graph.compute_envelope = _never  # type: ignore[assignment]
    try:
        assert graph.envelope_at(conn, 0.0).equals_exact(stored, 0.0)
    finally:
        graph.compute_envelope = original  # type: ignore[assignment]

    conn.execute("UPDATE envelope SET geometry_wkb = NULL, outer_wkb = NULL")
    with pytest.raises(graph.GraphQueryError, match="base_pose") as refusal:
        graph.envelope_at(conn, 0.0)
    assert "GEOMETRY_RETENTION" in str(refusal.value)
    conn.close()


def test_the_geometry_retention_rule_states_the_posed_condition() -> None:
    """A rule text that omitted the posed case would misdescribe every mobile"""
    rule = graph.GEOMETRY_RETENTION
    assert "base_pose" in rule, rule
    assert "body-frame" in rule, rule


def test_a_posed_artifact_carries_the_stated_rule_in_its_meta(
    tmp_path: Path,
) -> None:
    """...and the artifact built from a posed stream carries exactly that text."""
    csv = _driven_stream(tmp_path / "posed.csv")
    out = tmp_path / "posed.sqlite"
    _build(csv, out)
    conn = store.connect(out)
    try:
        meta = store.all_meta(conn)
    finally:
        conn.close()
    assert meta[graph.META_GEOMETRY_RETENTION] == graph.GEOMETRY_RETENTION


def test_reg_query_answers_the_standard_questions_over_a_posed_artifact(
    tmp_path: Path,
) -> None:
    """An artifact that parses and answers nothing is not an artifact."""
    from reg import query

    csv = _driven_stream(tmp_path / "posed.csv")
    out = tmp_path / "posed.sqlite"
    _build(csv, out)

    conn = store.connect(out)
    try:
        answers = {
            "min_separation": query.min_separation(conn, HUMAN_ENTITY_ID),
            "time_of_closest_approach": query.time_of_closest_approach(
                conn, HUMAN_ENTITY_ID
            ),
            "separation_timeline": query.separation_timeline(conn, HUMAN_ENTITY_ID),
            "did_contact_occur": query.did_contact_occur(conn, HUMAN_ENTITY_ID),
            "reachable_entities": query.reachable_entities(conn, 0.0, 0.1),
        }
    finally:
        conn.close()
    unanswered = {
        name: answer.reason
        for name, answer in answers.items()
        if not answer.answered
    }
    assert not unanswered, unanswered


def test_a_posed_envelope_row_with_no_geometry_is_refused(
    tmp_path: Path,
) -> None:
    """**NEGATIVE.** The rule in `meta`, shown able to fail."""
    conn = store.create(tmp_path / "hand.sqlite", record_tables=False)
    try:
        store.insert_robot_config(
            conn,
            "cfg_posed",
            "0.000000,0.000000",
            "0.000000,0.000000",
            base_pose="1.200000,-0.400000,0.300000",
            base_pose_source="localized",
        )
        store.insert_envelope(
            conn,
            "env_posed",
            envelope_hash=_HASH_A,
            area=0.25,
            geometry=None,
            config_id="cfg_posed",
            horizon=0.2,
            source="computed",
            outer_area=0.5,
            outer_radius=0.95,
            outer_geometry=None,
        )
        with pytest.raises(GraphBuildError, match="no geometry") as refusal:
            graph._refuse_a_posed_envelope_row_with_no_geometry(conn, "hand.csv")
        message = str(refusal.value)
        assert "env_posed" in message and "cfg_posed" in message, message

        store.attach_envelope_geometry(
            conn, "env_posed", Point(1.2, -0.4).buffer(0.5), Point(1.2, -0.4).buffer(0.95)
        )
        graph._refuse_a_posed_envelope_row_with_no_geometry(conn, "hand.csv")
    finally:
        conn.close()


def test_a_bolted_row_with_no_geometry_is_not_refused(tmp_path: Path) -> None:
    """And the check must not cry wolf. A NULL geometry on a configuration that"""
    conn = store.create(tmp_path / "hand.sqlite", record_tables=False)
    try:
        store.insert_robot_config(
            conn,
            "cfg_bolted",
            "0.000000,0.000000",
            "0.000000,0.000000",
            base_pose=None,
            base_pose_source=None,
        )
        store.insert_envelope(
            conn,
            "env_bolted",
            envelope_hash=_HASH_A,
            area=0.25,
            geometry=None,
            config_id="cfg_bolted",
            horizon=0.2,
            source="computed",
            outer_area=0.5,
            outer_radius=0.95,
            outer_geometry=None,
        )
        graph._refuse_a_posed_envelope_row_with_no_geometry(conn, "hand.csv")
    finally:
        conn.close()


def test_a_pose_whose_source_is_absent_is_refused_and_not_written_as_null() -> None:
    """**NEGATIVE.** `BasePose` requires a `PoseSource`, and *cannot happen* is"""
    from reg.types import BasePose, PoseSource

    pose = BasePose(x=1.2, y=-0.4, theta=0.3, source=PoseSource.LOCALIZED)
    assert graph._pose_columns(pose, "a frame") == (
        "1.200000,-0.400000,0.300000",
        "localized",
    )
    assert graph._pose_columns(None, "a frame") == (None, None)

    object.__setattr__(pose, "source", None)
    with pytest.raises(GraphBuildError, match="PoseSource") as refusal:
        graph._pose_columns(pose, "the frame at t=0.4")
    assert "the frame at t=0.4" in str(refusal.value)

    object.__setattr__(pose, "source", "localized")
    with pytest.raises(GraphBuildError, match="PoseSource"):
        graph._pose_columns(pose, "the frame at t=0.4")


def test_a_stream_that_records_a_pose_on_only_some_frames_is_refused(
    tmp_path: Path,
) -> None:
    """**NEGATIVE.** Where the base was is a whole-run fact in this schema."""
    frames = tuple(
        [_posed_frame(i, 0.05 * i) for i in range(4)]
        + [_frame(i, (2.0, 0.0)) for i in range(4, 6)]
    )
    with pytest.raises(GraphBuildError, match="base pose") as refusal:
        graph._refuse_a_stream_whose_pose_recording_is_partial(
            frames, "partial.csv"
        )
    message = str(refusal.value)
    assert "frame 4" in message, message

    assert graph._refuse_a_stream_whose_pose_recording_is_partial(
        frames[:4], "posed.csv"
    )
    assert not graph._refuse_a_stream_whose_pose_recording_is_partial(
        frames[4:], "bolted.csv"
    )


def test_a_stream_that_states_only_a_base_velocity_still_builds(
    tmp_path: Path,
) -> None:
    """**The positive control for the refusal above**, and it is not a formality:"""
    from reg.types import BaseVelocity, VelocitySource

    frames = [
        replace_base_vel(
            _frame(i, (2.0, 0.0)),
            BaseVelocity(
                vx=0.0, vy=0.0, omega=0.0, source=VelocitySource.PROPRIOCEPTIVE
            ),
        )
        for i in range(6)
    ]
    csv = _write_stream(tmp_path / "moving.csv", frames)
    out = tmp_path / "moving.sqlite"
    _build(csv, out)
    assert out.exists()


def replace_base_vel(frame: StateFrame, base_vel) -> StateFrame:
    """`frame` with its base velocity replaced. `StateFrame` is frozen."""
    return StateFrame(
        t=frame.t,
        q=frame.q,
        qd=frame.qd,
        human_pos=frame.human_pos,
        human_vel=frame.human_vel,
        base_vel=base_vel,
        base_pose=frame.base_pose,
        objects=frame.objects,
    )


def test_a_fixed_base_build_still_states_no_pose_on_any_config(
    tmp_path: Path,
) -> None:
    """The other side of the refusal, and the half every published figure rests"""
    csv = _held_stream(tmp_path / "held.csv", 8)
    out = tmp_path / "held.sqlite"
    _build(csv, out)

    conn = store.connect(out)
    try:
        row = conn.execute(
            "SELECT count(*) AS n, count(base_pose) AS posed, "
            "count(base_pose_source) AS sourced FROM robot_config"
        ).fetchone()
        assert row["n"] > 0, "precondition failed: no configs to check"
        assert row["posed"] == 0
        assert row["sourced"] == 0
    finally:
        conn.close()


_MOBILE_FAST = {"horizon": 0.1, "n_samples": 4, "seed": 0, "substep_dt": 0.05}


def _build_mobile(name: str, tmp_path: Path, **overrides):
    """Simulate one shipped mobile fixture and build it. Returns `(csv, out)`."""
    scn = MOBILE_SCENARIOS[name]
    csv = tmp_path / f"{name}.csv"
    out = tmp_path / f"{name}.sqlite"
    simulate(name, SIM_SEED, csv)
    build(
        csv,
        out,
        scn.world.limits,
        identity=TEST_IDENTITY,
        disclosures=TEST_DISCLOSURES,
        human_radius=scn.world.human_radius,
        **{**_MOBILE_FAST, **overrides},
    )
    return csv, out


@pytest.fixture(scope="module")
def transit_artifact(tmp_path_factory) -> Path:
    """One build of `mobile_transit`, shared: the stream is 251 frames."""
    work = tmp_path_factory.mktemp("mobile")
    return _build_mobile("mobile_transit", work)[1]


@pytest.mark.parametrize("name", list(MOBILE_SCENARIOS))
def test_every_mobile_fixture_builds_an_artifact_that_states_where_it_drove(
    tmp_path: Path, name: str
) -> None:
    """The acceptance criterion, per fixture: the run reaches the file."""
    csv, out = _build_mobile(name, tmp_path)

    written = {
        f"{f.base_pose.x:.6f},{f.base_pose.y:.6f},{f.base_pose.theta:.6f}"
        for f in read_frames(csv)
    }
    assert len(written) > 1, f"precondition failed: {name}'s base did not move"

    rows = _config_rows(out)
    assert rows, "the build retained no configuration at all"
    assert {str(row["base_pose"]) for row in rows} <= written, (
        "a configuration states a pose that is in no frame of the stream"
    )
    assert len({row["base_pose"] for row in rows}) > 1, (
        "every retained configuration states the same pose, so this artifact "
        "does not record a base that moved"
    )
    for row in rows:
        assert row["base_pose_source"] == "dead_reckoned", row["config_id"]

    conn = store.connect(out)
    try:
        assert store.get_meta(conn, store.META_BASE_FRAME) is None, (
            "a run whose base drove states no meta[base_frame]: bolted here and "
            "localized there are two claims about one run"
        )
    finally:
        conn.close()


def test_a_bolted_fixture_built_the_same_way_states_its_base_frame_instead(
    tmp_path: Path,
) -> None:
    """**The control, and it is one of the eleven.**"""
    csv = tmp_path / "contact.csv"
    out = tmp_path / "contact.sqlite"
    simulate("contact", SIM_SEED, csv)
    build(
        csv,
        out,
        LIMITS,
        identity=TEST_IDENTITY,
        disclosures=TEST_DISCLOSURES,
        human_radius=HUMAN_RADIUS,
        **_MOBILE_FAST,
    )

    rows = _config_rows(out)
    assert rows
    assert {row["base_pose"] for row in rows} == {None}
    assert {row["base_pose_source"] for row in rows} == {None}

    conn = store.connect(out)
    try:
        assert store.get_meta(conn, store.META_BASE_FRAME) == "0.000000,0.000000,0.000000"
    finally:
        conn.close()


def test_a_mobile_fixtures_envelope_edges_are_layer_b_and_carry_their_geometry(
    transit_artifact: Path,
) -> None:
    """The two rules issue #191 built, over a fixture rather than a probe."""
    edges = _edges(transit_artifact, edge_type="HAS_ENVELOPE")
    assert edges, "the build wrote no HAS_ENVELOPE edge"
    assert {row["layer"] for row in edges} == {"B"}

    rows = _envelope_rows_with_pose(transit_artifact)
    assert rows, "the build retained no envelope at all"
    for row in rows:
        assert row["base_pose"] is not None, row["envelope_id"]
        assert row["geometry_wkb"] is not None, (
            f"envelope {row['envelope_id']} states base_pose={row['base_pose']} "
            "and carries no geometry, so nothing in the file can recover it"
        )


def test_a_mobile_fixtures_retained_regions_are_in_the_room_it_drove_through(
    transit_artifact: Path,
) -> None:
    """**What makes the artifact worth keeping.** The region is where the robot was."""
    rows = _envelope_rows_with_pose(transit_artifact)
    reach = float(np.sum(MOBILE_SCENARIOS["mobile_transit"].world.limits.link_lengths))

    centres = []
    for row in rows:
        x, y, _theta = (float(v) for v in str(row["base_pose"]).split(","))
        polygon = store.from_wkb(row["geometry_wkb"])
        centroid = polygon.centroid
        assert Point(x, y).distance(centroid) <= reach, (
            f"envelope {row['envelope_id']} is centred {Point(x, y).distance(centroid):.3f} m "
            f"from the pose its row states; a region about the wrong point is "
            "not a looser answer than the right one"
        )
        centres.append(centroid.x)

    assert max(centres) - min(centres) > 0.5, (
        "every retained region sits at the same x, so the stored geometry did "
        "not follow the base across the room"
    )


def test_two_builds_of_a_mobile_fixture_are_byte_identical(tmp_path: Path) -> None:
    """AGENTS.md rule 2, on the path this tier added."""
    csv, first = _build_mobile("mobile_frozen_arm", tmp_path)
    second = tmp_path / "again.sqlite"
    scn = MOBILE_SCENARIOS["mobile_frozen_arm"]
    build(
        csv,
        second,
        scn.world.limits,
        identity=TEST_IDENTITY,
        disclosures=TEST_DISCLOSURES,
        human_radius=scn.world.human_radius,
        **_MOBILE_FAST,
    )
    assert first.read_bytes() == second.read_bytes()


_META_SOURCE_PROVENANCE = "source_provenance"


@pytest.fixture(scope="module")
def derived_velocity_built(tmp_path_factory) -> tuple[Path, Path]:
    """One build of `mobile_derived_velocity`: `(csv, sqlite)`."""
    work = tmp_path_factory.mktemp("mobile-derived")
    return _build_mobile("mobile_derived_velocity", work)


def test_the_stream_carries_the_perceived_provenance_the_artifact_does_not(
    derived_velocity_built,
) -> None:
    """First half of §11's finding: **the provenance is recorded**."""
    csv, _ = derived_velocity_built
    frames = list(read_frames(csv))
    assert frames, "the producer wrote no frames"
    assert {f.base_vel.source for f in frames} == {VelocitySource.DERIVED}


def test_the_envelope_tag_of_a_perceived_base_velocity_now_follows_it(
    derived_velocity_built, transit_artifact: Path
) -> None:
    """**THE REPAIR, ASSERTED WHERE THE DEFECT WAS** (issue #252)."""
    _, derived = derived_velocity_built
    limits = MOBILE_SCENARIOS["mobile_derived_velocity"].world.limits
    transit_limits = MOBILE_SCENARIOS["mobile_transit"].world.limits

    assert envelope_layer(limits, VelocitySource.DERIVED, posed=False) == "B", (
        "envelope_layer answers `A` for a run whose base velocity is DERIVED. "
        "That is the defect docs/limitations.md §11 recorded and issue #252 "
        "closed: the tag is the weakest of its inputs, and a rate assembled by "
        "looking at the room is not a Layer A input"
    )
    assert (
        envelope_layer(transit_limits, VelocitySource.PROPRIOCEPTIVE, posed=False)
        == "A"
    )

    derived_edges = _edges(derived, edge_type="HAS_ENVELOPE")
    transit_edges = _edges(transit_artifact, edge_type="HAS_ENVELOPE")
    assert derived_edges and transit_edges
    assert {row["layer"] for row in derived_edges} == {"B"}
    assert Counter(row["layer"] for row in derived_edges) == Counter(
        row["layer"] for row in transit_edges
    ), (
        "the two runs' envelope tags now differ. Both runs drove, so a posed "
        "configuration already makes every one of these edges `B`; the velocity "
        "moves the *basis* and not the tag, and a tag that moved here would mean "
        "one of the two runs has stopped recording its pose"
    )


def test_the_artifact_now_records_what_each_tag_was_computed_from(
    derived_velocity_built, transit_artifact: Path
) -> None:
    """**The cost §11 stated, paid** (issues #229, #252)."""
    _, derived = derived_velocity_built

    differing = _tables_that_differ(derived, transit_artifact)
    assert differing == {"meta", store.EDGE_BASIS_TABLE}, (
        f"the two builds differ in {sorted(differing)}. Since issue #252 the "
        f"base velocity's provenance reaches exactly one table, "
        f"{store.EDGE_BASIS_TABLE}; a difference anywhere else means it has "
        "started moving the geometry or the tag, and a difference in *neither* "
        "means the artifact has stopped recording it again"
    )

    derived_meta = _meta_rows(derived)
    transit_meta = _meta_rows(transit_artifact)
    keys = {k for k in set(derived_meta) | set(transit_meta)
            if derived_meta.get(k) != transit_meta.get(k)}
    assert keys == {_META_SOURCE_PROVENANCE}, (
        f"the two builds' meta differs in {sorted(keys)}; the provenance is "
        "recorded per edge and not per run, so meta must still differ only in "
        "the name of the run that was built"
    )
    assert "mobile_derived_velocity" in derived_meta[_META_SOURCE_PROVENANCE]
    assert "derived" not in transit_meta[_META_SOURCE_PROVENANCE], (
        "the control names this fixture too, so the assertion above says "
        "nothing about which run was built"
    )

    derived_rows = _basis_rows(derived)
    transit_rows = _basis_rows(transit_artifact)
    assert derived_rows and transit_rows
    velocity = {
        name: {
            (row["value"], row["layer"])
            for row in rows
            if row["input"] == store.BASIS_BASE_VEL_SOURCE
        }
        for name, rows in (("derived", derived_rows), ("transit", transit_rows))
    }
    assert velocity["derived"] == {("derived", "B")}, velocity["derived"]
    assert velocity["transit"] == {("proprioceptive", "A")}, velocity["transit"]
    other = {
        name: sorted(
            (row["edge_id"], row["seq"], row["input"], row["value"], row["layer"])
            for row in rows
            if row["input"] != store.BASIS_BASE_VEL_SOURCE
        )
        for name, rows in (("derived", derived_rows), ("transit", transit_rows))
    }
    assert other["derived"] == other["transit"], (
        "the two bases differ somewhere other than the velocity row. The runs "
        "differ in one field of one stream, so a second difference is a build "
        "that has stopped being the comparison this fixture pair is for"
    )


def _basis_rows(path: Path) -> list[dict[str, object]]:
    """Every `edge_layer_basis` row in an artifact, as plain dicts."""
    conn = store.connect(path)
    try:
        return [
            dict(row)
            for row in conn.execute(
                f"SELECT edge_id, seq, input, value, provenance, layer "
                f"FROM {store.EDGE_BASIS_TABLE} ORDER BY edge_id, seq"
            )
        ]
    finally:
        conn.close()


def _tables_that_differ(left: Path, right: Path) -> set[str]:
    """Every table whose full contents differ between two artifacts."""
    def contents(path: Path) -> dict[str, list[tuple]]:
        conn = store.connect(path)
        try:
            names = sorted(
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            )
            return {
                name: [tuple(row) for row in conn.execute(f"SELECT * FROM {name}")]
                for name in names
            }
        finally:
            conn.close()

    a, b = contents(left), contents(right)
    assert set(a) == set(b), "the two builds do not even have the same tables"
    return {name for name in a if a[name] != b[name]}


def _meta_rows(path: Path) -> dict[str, str]:
    conn = store.connect(path)
    try:
        return {str(row[0]): str(row[1]) for row in conn.execute(
            "SELECT key, value FROM meta"
        )}
    finally:
        conn.close()


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("separation_timeline", (HUMAN_ENTITY_ID,)),
        ("min_separation", (HUMAN_ENTITY_ID,)),
        ("time_of_closest_approach", (HUMAN_ENTITY_ID,)),
        ("did_contact_occur", (HUMAN_ENTITY_ID,)),
        ("frames_at_risk", (HUMAN_ENTITY_ID, 0.5)),
        ("first_envelope_intersection", (HUMAN_ENTITY_ID,)),
        ("reachable_entities", (0.0, 5.0)),
    ],
)
def test_the_standard_questions_are_answered_over_the_derived_velocity_artifact(
    derived_velocity_built, name: str, arguments: tuple
) -> None:
    """The other acceptance criterion: the fixture is a run, not a curiosity."""
    from reg import query

    _, artifact = derived_velocity_built
    conn = store.connect(artifact)
    try:
        answer = getattr(query, name)(conn, *arguments)
    finally:
        conn.close()
    assert answer.verdict == query.ANSWERED, f"{name}: {answer.reason}"
    assert answer.value is not None
