"""The layer boundary, tested rather than asserted in a comment."""

from __future__ import annotations

import dataclasses
import importlib
import pkgutil
import re
import sqlite3
from pathlib import Path
from types import ModuleType

import numpy as np
import pytest
from shapely.geometry import Point

import reg
from reg import graph, store
from reg.chain import GENESIS_HASH, UNSIGNED_MAC
from reg.declare import Declaration, envelope_wkb
from reg.identity import DPIA_NONE, Disclosures, RunIdentity
from reg.envelope import (
    envelope_hash,
    envelope_layer,
    envelope_layer_basis,
    outer_envelope,
    outer_radius,
)
from reg.stream import write_frames
from reg.types import (
    BasePose,
    BaseVelocity,
    Limits,
    LimitSource,
    Obstacle,
    PoseSource,
    ProprioState,
    StateFrame,
    VelocitySource,
)

# Anything matching one of these in a Layer A structure means the world leaked in.
WORLD_WORDS = ("human", "obstacle", "object", "entity", "goal", "target", "scene")

_BOUNDS = {
    "q_min": np.array([-np.pi, -2.6]),
    "q_max": np.array([np.pi, 2.6]),
    "qd_max": np.array([2.0, 2.5]),
    "qdd_max": np.array([8.0, 10.0]),
    "link_lengths": np.array([0.5, 0.4]),
    "link_radius": 0.05,
    "base_v_max": 0.0,
    "base_a_max": 0.0,
    "base_omega_max": 0.0,
    "base_alpha_max": 0.0,
}
DATASHEET_LIMITS = Limits(**_BOUNDS, source=LimitSource.PROPRIOCEPTIVE)
SSM_LIMITS = Limits(**_BOUNDS, source=LimitSource.DERIVED)

BASIS_DATASHEET = envelope_layer_basis(DATASHEET_LIMITS, None)
BASIS_SSM = envelope_layer_basis(SSM_LIMITS, None)

_IDENTITY = RunIdentity.declare(
    run_start="2026-08-21T09:00:00Z",
    unit_id="unit-layer-boundary",
    operator_id="op-test",
)
_DISCLOSURES = Disclosures.declare(
    worker_notice="not-given",
    dpia_reference=DPIA_NONE,
    operator_id_kind="pseudonym",
)
_FAST = {
    "horizon": 0.1,
    "n_samples": 4,
    "seed": 0,
    "substep_dt": 0.05,
    "identity": _IDENTITY,
    "disclosures": _DISCLOSURES,
}
_HUMAN_RADIUS = 0.3


def test_propriostate_cannot_see_the_world() -> None:
    """The negative test: no Layer A field may name anything outside the robot."""
    for f in dataclasses.fields(ProprioState):
        assert not any(w in f.name.lower() for w in WORLD_WORDS), (
            f"ProprioState.{f.name} names something outside the robot. The "
            "envelope is Layer A and must not be able to see the scene; if it "
            "can, the sufficiency argument in Claim 3 does not hold."
        )


LAYER_A_STATE_FIELDS = {"t", "q", "qd", "base_vel"}

POSE_FIELD_NAMES = frozenset(
    {"x", "y", "theta", "pose", "base_pose", "base_x", "base_y", "base_theta"}
)


def layer_a_state_offenders(state_type: type) -> list[str]:
    """Fields of `state_type` that Layer A may not hold, with the reason."""
    offenders: list[str] = []
    for f in dataclasses.fields(state_type):
        where = f"{state_type.__name__}.{f.name}"
        if "BasePose" in str(f.type):
            offenders.append(f"{where}: typed as a room-frame pose")
        elif f.name.lower() in POSE_FIELD_NAMES:
            offenders.append(f"{where}: named for a room-frame pose")
        elif f.name not in LAYER_A_STATE_FIELDS:
            offenders.append(f"{where}: not in LAYER_A_STATE_FIELDS")
    return offenders


def test_propriostate_fields_are_exactly_the_allowed_set() -> None:
    """Stricter than the word check: an allowlist, so a novel name still fails."""
    got = {f.name for f in dataclasses.fields(ProprioState)}
    assert got == LAYER_A_STATE_FIELDS, (
        f"ProprioState fields changed to {sorted(got)}. Widening Layer A is a "
        "decision about what this project can claim, not a refactor — update "
        "docs/sufficiency.md in the same change or revert."
    )
    assert layer_a_state_offenders(ProprioState) == []


def test_the_allowlist_catches_a_pose_smuggled_into_layer_a() -> None:
    """**THE NEGATIVE.** The word check cannot see a pose, so this must."""

    @dataclasses.dataclass(frozen=True)
    class SpelledOutPose:
        t: float
        q: np.ndarray
        qd: np.ndarray
        base_vel: object
        base_x: float
        base_y: float
        base_theta: float

    offenders = layer_a_state_offenders(SpelledOutPose)
    assert [o.split(":")[0] for o in offenders] == [
        "SpelledOutPose.base_x",
        "SpelledOutPose.base_y",
        "SpelledOutPose.base_theta",
    ], f"a pose spelled out as floats was not caught: {offenders}"

    @dataclasses.dataclass(frozen=True)
    class PoseUnderAnAllowedName:
        t: float
        q: np.ndarray
        qd: np.ndarray
        base_vel: BasePose | None  # the name is on the allowlist; the type is not

    offenders = layer_a_state_offenders(PoseUnderAnAllowedName)
    assert offenders == [
        "PoseUnderAnAllowedName.base_vel: typed as a room-frame pose"
    ], (
        "a BasePose-typed field passed the allowlist because its *name* was "
        f"allowed: {offenders}. The name half of this check cannot catch the "
        "type half, and this is the case where only the type is wrong."
    )


def test_the_allowlist_does_not_fire_on_the_field_it_was_widened_for() -> None:
    """And it must not cry wolf: `base_vel` holding a `BaseVelocity` is fine."""

    @dataclasses.dataclass(frozen=True)
    class WithBaseVelocity:
        t: float
        q: np.ndarray
        qd: np.ndarray
        base_vel: BaseVelocity | None

    assert layer_a_state_offenders(WithBaseVelocity) == []


def test_proprio_narrows_a_frame_and_drops_layer_b() -> None:
    frame = StateFrame(
        t=1.5,
        q=np.array([0.1, 0.2]),
        qd=np.array([0.0, 0.0]),
        human_pos=np.array([1.0, 2.0]),
        human_vel=np.array([0.1, 0.0]),
        base_vel=None,
        base_pose=None,
        objects=(Obstacle("obs_0", "box", 1.0, 1.0, 0.2),),
    )
    p = frame.proprio()
    assert p.t == frame.t
    assert np.array_equal(p.q, frame.q)
    # The point of the narrowing: what comes out cannot reach the human at all.
    assert not hasattr(p, "human_pos")


def test_proprio_drops_the_base_pose() -> None:
    """The same narrowing, for the field the word check cannot see (#150)."""
    frame = StateFrame(
        t=0.5,
        q=np.array([0.1, 0.2]),
        qd=np.array([0.0, 0.0]),
        human_pos=np.array([1.0, 2.0]),
        human_vel=np.array([0.0, 0.0]),
        base_vel=BaseVelocity(
            vx=0.4, vy=0.0, omega=0.2, source=VelocitySource.PROPRIOCEPTIVE
        ),
        base_pose=BasePose(x=3.0, y=-1.0, theta=0.7, source=PoseSource.LOCALIZED),
    )
    narrowed = frame.proprio()

    assert narrowed.base_vel == frame.base_vel

    assert not hasattr(narrowed, "base_pose")
    assert "base_pose" not in {f.name for f in dataclasses.fields(narrowed)}
    assert all(
        getattr(narrowed, f.name) is not frame.base_pose
        for f in dataclasses.fields(narrowed)
    )


def test_a_base_velocity_is_frozen_and_has_no_defaults() -> None:
    """The Layer A half of the base, on the same terms as `Limits` and `BasePose`."""
    defaulted = [
        f.name
        for f in dataclasses.fields(BaseVelocity)
        if f.default is not dataclasses.MISSING
        or f.default_factory is not dataclasses.MISSING
    ]
    assert defaulted == []

    vel = BaseVelocity(
        vx=0.4, vy=0.0, omega=0.2, source=VelocitySource.PROPRIOCEPTIVE
    )
    with pytest.raises(dataclasses.FrozenInstanceError):
        vel.vx = 0.0  # type: ignore[misc]

    for f in dataclasses.fields(BaseVelocity):
        assert not any(w in f.name.lower() for w in WORLD_WORDS)


def test_a_base_velocity_cannot_be_built_without_saying_where_it_came_from() -> None:
    """**Negative test.** No default, so omitting `source` is a `TypeError`."""
    with pytest.raises(TypeError, match="source"):
        BaseVelocity(vx=0.4, vy=0.0, omega=0.2)  # type: ignore[call-arg]


@pytest.mark.parametrize(
    "bad", ["proprioceptive", "derived", "visual_odometry", None, 0, True]
)
def test_a_base_velocity_refuses_a_source_that_is_not_a_velocity_source(
    bad: object,
) -> None:
    """**Negative test.** A bare string that spells a member is not the member."""
    with pytest.raises(TypeError, match="VelocitySource"):
        BaseVelocity(vx=0.4, vy=0.0, omega=0.2, source=bad)  # type: ignore[arg-type]


def test_velocity_source_distinguishes_an_encoder_from_a_perceiver() -> None:
    """The vocabulary, and the fork `PoseSource` deliberately does not have."""
    assert {s.name for s in VelocitySource} >= {"PROPRIOCEPTIVE", "DERIVED"}
    assert VelocitySource.PROPRIOCEPTIVE is not VelocitySource.DERIVED


def test_two_identical_rates_with_opposite_provenance_are_different_records() -> None:
    """The differential form the rest of this file uses: same numbers, opposite"""
    encoder = BaseVelocity(
        vx=0.4, vy=0.0, omega=0.2, source=VelocitySource.PROPRIOCEPTIVE
    )
    visual = BaseVelocity(vx=0.4, vy=0.0, omega=0.2, source=VelocitySource.DERIVED)
    assert encoder != visual, (
        "two base velocities with identical rates and opposite provenance "
        "compare equal, so the record cannot tell an encoder-measured rate "
        "from a visually-estimated one — which is the whole content of "
        "issue #156."
    )

    frame = StateFrame(
        t=0.5,
        q=np.array([0.1, 0.2]),
        qd=np.array([0.0, 0.0]),
        human_pos=np.array([1.0, 2.0]),
        human_vel=np.array([0.0, 0.0]),
        base_vel=visual,
        base_pose=None,
    )
    assert frame.proprio().base_vel.source is VelocitySource.DERIVED


@pytest.mark.parametrize(
    "bad", [(0.4, 0.0, 0.2), [0.4, 0.0, 0.2], 0.4, "0.4,0.0,0.2"]
)
def test_a_state_refuses_a_base_velocity_that_is_not_one(bad: object) -> None:
    """Negative test: `None` is the only way to say 'not recorded'."""
    with pytest.raises(TypeError, match="BaseVelocity"):
        ProprioState(  # type: ignore[arg-type]
            t=0.0, q=np.zeros(2), qd=np.zeros(2), base_vel=bad
        )


def test_a_state_cannot_be_built_without_saying_whether_it_records_a_base() -> None:
    """Negative test: no default, so omitting `base_vel` is a `TypeError`."""
    with pytest.raises(TypeError, match="base_vel"):
        ProprioState(t=0.0, q=np.zeros(2), qd=np.zeros(2))  # type: ignore[call-arg]


def test_a_frame_refuses_a_base_pose_that_is_not_one() -> None:
    """Negative test, Layer B side: a bare triple carries no `PoseSource`."""
    with pytest.raises(TypeError, match="BasePose"):
        StateFrame(
            t=0.0,
            q=np.zeros(2),
            qd=np.zeros(2),
            human_pos=np.zeros(2),
            human_vel=np.zeros(2),
            base_vel=None,
            base_pose=(1.0, 2.0, 0.3),  # type: ignore[arg-type]
        )


def test_records_are_frozen() -> None:
    """An audit record that can be mutated after the fact is not evidence."""
    p = ProprioState(t=0.0, q=np.array([0.0]), qd=np.array([0.0]), base_vel=None)
    with pytest.raises(dataclasses.FrozenInstanceError):
        p.t = 1.0  # type: ignore[misc]


def test_limits_reject_a_per_joint_mismatch() -> None:
    """Negative test: a wrong-length bound must fail loudly, not broadcast."""
    with pytest.raises(ValueError, match="per joint"):
        Limits(
            q_min=np.array([-3.14]),  # one joint
            q_max=np.array([3.14]),
            qd_max=np.array([2.0]),
            qdd_max=np.array([10.0]),
            link_lengths=np.array([0.5, 0.4]),  # but two links
            source=LimitSource.PROPRIOCEPTIVE,
            link_radius=0.05,
            base_v_max=0.0,
            base_a_max=0.0,
            base_omega_max=0.0,
            base_alpha_max=0.0,
        )


def test_limits_cannot_be_built_without_saying_where_they_came_from() -> None:
    """Negative test: no default, so omitting it is a `TypeError` and not an `A`."""
    with pytest.raises(TypeError, match="source"):
        Limits(**_BOUNDS)  # type: ignore[call-arg]


def test_limits_cannot_be_built_without_a_link_radius() -> None:
    """Negative test: the same argument, applied to the field that had a default."""
    without_radius = {k: v for k, v in _BOUNDS.items() if k != "link_radius"}
    with pytest.raises(TypeError, match="link_radius"):
        Limits(  # type: ignore[call-arg]
            **without_radius, source=LimitSource.PROPRIOCEPTIVE
        )


def test_no_field_of_limits_has_a_default() -> None:
    """The invariant behind both negative tests above, stated once."""
    defaulted = [
        f.name
        for f in dataclasses.fields(Limits)
        if f.default is not dataclasses.MISSING
        or f.default_factory is not dataclasses.MISSING
    ]
    assert defaulted == []


BASE_BOUND_UNITS = {
    "base_v_max": "m/s",
    "base_a_max": "m/s^2",
    "base_omega_max": "rad/s",
    "base_alpha_max": "rad/s^2",
}


def test_the_base_bounds_this_file_checks_are_the_ones_limits_carries() -> None:
    """The roster, so a fifth bound cannot be added past every test below."""
    assert set(BASE_BOUND_UNITS) == set(Limits.BASE_BOUND_FIELDS)
    fields = {f.name for f in dataclasses.fields(Limits)}
    assert set(Limits.BASE_BOUND_FIELDS) <= fields


@pytest.mark.parametrize("missing", sorted(BASE_BOUND_UNITS))
def test_limits_cannot_be_built_without_each_base_bound(missing: str) -> None:
    """Negative test: omitting one is a `TypeError` naming it, never a zero."""
    without = {k: v for k, v in _BOUNDS.items() if k != missing}
    with pytest.raises(TypeError, match=missing):
        Limits(  # type: ignore[call-arg]
            **without, source=LimitSource.PROPRIOCEPTIVE
        )


@pytest.mark.parametrize("name", sorted(BASE_BOUND_UNITS))
def test_limits_refuse_a_negative_base_bound_by_name(name: str) -> None:
    """Negative test: a negative magnitude has no value that satisfies it."""
    with pytest.raises(ValueError, match=name):
        Limits(**{**_BOUNDS, name: -0.5}, source=LimitSource.PROPRIOCEPTIVE)


@pytest.mark.parametrize("name", sorted(BASE_BOUND_UNITS))
@pytest.mark.parametrize("bad", [float("inf"), float("nan")])
def test_limits_refuse_a_non_finite_base_bound_by_name(name: str, bad: float) -> None:
    """Negative test: `inf` is not "no limit", it is an unbounded workspace."""
    with pytest.raises(ValueError, match=name):
        Limits(**{**_BOUNDS, name: bad}, source=LimitSource.PROPRIOCEPTIVE)


@pytest.mark.parametrize("name", sorted(BASE_BOUND_UNITS))
def test_limits_refuse_a_base_bound_that_is_not_a_number(name: str) -> None:
    """Negative test: a string that looks like a bound is not a bound."""
    with pytest.raises(TypeError, match=name):
        Limits(  # type: ignore[arg-type]
            **{**_BOUNDS, name: "0.5"}, source=LimitSource.PROPRIOCEPTIVE
        )


def test_a_base_bound_of_zero_is_accepted_because_that_is_what_bolted_means() -> None:
    """The positive half: the refusals above must not have banned the fixture."""
    limits = Limits(**_BOUNDS, source=LimitSource.PROPRIOCEPTIVE)
    for name in Limits.BASE_BOUND_FIELDS:
        assert getattr(limits, name) == 0.0


def test_the_demo_world_states_its_base_bounds_rather_than_omitting_them() -> None:
    """The fixed-base fixture states zero, explicitly (issue #151)."""
    from reg.world import LIMITS as DEMO_LIMITS

    for name in Limits.BASE_BOUND_FIELDS:
        assert getattr(DEMO_LIMITS, name) == 0.0, (
            f"reg.world.LIMITS.{name} is not zero. The demo arm is bolted to "
            "the origin (reg/kinematics.py fixes the base there), so a non-zero "
            "base bound describes a robot the rest of this repository does not "
            "model."
        )


def test_the_docstring_states_the_unit_of_every_base_bound() -> None:
    """Naming and units are stated, not left to be inferred from a name."""
    doc = Limits.__doc__ or ""
    for name, unit in BASE_BOUND_UNITS.items():
        assert name in doc, f"Limits' docstring does not mention {name}."
        assert unit in doc, f"Limits' docstring never states the unit {unit}."
    assert "qdd_max" in doc and "torque" in doc


@pytest.mark.parametrize("bad", ["proprioceptive", None, 0, True])
def test_limits_refuse_a_source_that_is_not_a_limit_source(bad: object) -> None:
    """Negative test: the string that spells the clean value is not the clean value."""
    with pytest.raises(TypeError, match="LimitSource"):
        Limits(**_BOUNDS, source=bad)  # type: ignore[arg-type]


def test_envelope_layer_follows_the_provenance_of_the_bounds() -> None:
    """The mapping, in one place: datasheet bounds are A, derived bounds are B."""
    assert envelope_layer(DATASHEET_LIMITS, None, posed=False) == "A"
    assert envelope_layer(SSM_LIMITS, None, posed=False) == "B"


def test_every_limit_source_has_a_layer_decision() -> None:
    """A new `LimitSource` with no layer decided must not fall through to 'A'."""
    for source in LimitSource:
        assert envelope_layer(
            Limits(**_BOUNDS, source=source), None, posed=False
        ) in ("A", "B")


def test_every_velocity_source_has_a_layer_decision() -> None:
    """The same, one type over (issue #252). `VelocitySource` decides a layer."""
    for source in VelocitySource:
        assert envelope_layer(DATASHEET_LIMITS, source, posed=False) in ("A", "B")
    assert envelope_layer(
        DATASHEET_LIMITS, VelocitySource.PROPRIOCEPTIVE, posed=False
    ) == "A"
    assert envelope_layer(
        DATASHEET_LIMITS, VelocitySource.DERIVED, posed=False
    ) == "B"


def test_the_envelope_layer_is_the_weakest_of_its_inputs() -> None:
    """**THE DECISION ISSUE #252 TOOK.** Any `B` input makes the tag `B`."""
    cases = {
        (LimitSource.PROPRIOCEPTIVE, None, False): "A",
        (LimitSource.PROPRIOCEPTIVE, None, True): "B",
        (LimitSource.PROPRIOCEPTIVE, VelocitySource.PROPRIOCEPTIVE, False): "A",
        (LimitSource.PROPRIOCEPTIVE, VelocitySource.DERIVED, False): "B",
        (LimitSource.PROPRIOCEPTIVE, VelocitySource.DERIVED, True): "B",
        (LimitSource.DERIVED, None, False): "B",
        (LimitSource.DERIVED, VelocitySource.PROPRIOCEPTIVE, False): "B",
        (LimitSource.DERIVED, VelocitySource.DERIVED, True): "B",
    }
    for (limit_source, vel_source, posed), expected in cases.items():
        got = envelope_layer(
            Limits(**_BOUNDS, source=limit_source), vel_source, posed=posed
        )
        assert got == expected, (
            f"limits={limit_source}, base_vel={vel_source}, posed={posed} gave "
            f"{got!r} and the weakest of those inputs is {expected!r}. A tag "
            "that is not the weakest of its inputs is a Layer A answer that "
            "inherits a perceiver, which is the whole of docs/limitations.md §11."
        )


def test_the_two_state_side_inputs_have_no_default() -> None:
    """**THE NEGATIVE.** A caller who has not thought about them gets no 'A'."""
    with pytest.raises(TypeError):
        envelope_layer(DATASHEET_LIMITS)  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        envelope_layer(DATASHEET_LIMITS, None)  # type: ignore[call-arg]
    with pytest.raises(TypeError, match="posed as a bool"):
        envelope_layer(DATASHEET_LIMITS, None, posed="yes")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="VelocitySource or None"):
        envelope_layer(
            DATASHEET_LIMITS, PoseSource.LOCALIZED, posed=False  # type: ignore[arg-type]
        )


def test_layer_of_refuses_the_edge_type_whose_layer_is_not_its_type() -> None:
    """Negative test: the type-only question has no answer for `HAS_ENVELOPE`."""
    with pytest.raises(store.StoreError, match="not a property of its type"):
        store.layer_of("HAS_ENVELOPE")
    assert store.possible_layers("HAS_ENVELOPE") == {"A", "B"}
    # The types whose layer really is a property of the type still answer.
    assert store.layer_of("SEPARATION") == "B"
    assert store.possible_layers("SEPARATION") == {"B"}


def _stream(path: Path) -> Path:
    """Six frames of a robot holding still, well clear of one obstacle."""
    frames = [
        StateFrame(
            t=i * 0.02,
            q=np.array([0.0, 0.0]),
            qd=np.array([0.0, 0.0]),
            human_pos=np.array([2.0, 0.0]),
            human_vel=np.array([0.0, 0.0]),
            base_vel=None,
            base_pose=None,
            objects=(Obstacle("obs_a", "crate", 1.6, 1.2, 0.25),),
        )
        for i in range(6)
    ]
    return write_frames(frames, path)


def _envelope_edges(artifact: Path) -> list[sqlite3.Row]:
    conn = store.connect(artifact)
    try:
        return store.read_edges(conn, edge_type="HAS_ENVELOPE")
    finally:
        conn.close()


def test_derived_limits_produce_a_layer_b_envelope_edge(tmp_path: Path) -> None:
    """THE TEST THIS ISSUE IS ABOUT (#84). Same robot, same run, opposite tag."""
    csv = _stream(tmp_path / "run.csv")

    clean = tmp_path / "datasheet.sqlite"
    graph.build(csv, clean, DATASHEET_LIMITS, human_radius=_HUMAN_RADIUS, **_FAST)
    tainted = tmp_path / "ssm.sqlite"
    graph.build(csv, tainted, SSM_LIMITS, human_radius=_HUMAN_RADIUS, **_FAST)

    clean_rows = _envelope_edges(clean)
    tainted_rows = _envelope_edges(tainted)
    assert clean_rows and tainted_rows
    assert {r["layer"] for r in clean_rows} == {"A"}
    assert {r["layer"] for r in tainted_rows} == {"B"}


def test_the_layer_moved_and_the_geometry_did_not(tmp_path: Path) -> None:
    """Provenance changes whose failure modes the answer inherits, not the answer."""
    csv = _stream(tmp_path / "run.csv")
    clean = tmp_path / "datasheet.sqlite"
    graph.build(csv, clean, DATASHEET_LIMITS, human_radius=_HUMAN_RADIUS, **_FAST)
    tainted = tmp_path / "ssm.sqlite"
    graph.build(csv, tainted, SSM_LIMITS, human_radius=_HUMAN_RADIUS, **_FAST)

    digests = []
    for artifact in (clean, tainted):
        conn = store.connect(artifact)
        try:
            digests.append(envelope_hash(graph.envelope_at(conn, 0.0)))
        finally:
            conn.close()
    assert digests[0] == digests[1]


def test_the_artifact_records_where_its_limits_came_from(tmp_path: Path) -> None:
    """It round-trips: `meta` says it, and the reconstructed `Limits` carries it."""
    csv = _stream(tmp_path / "run.csv")
    for limits in (DATASHEET_LIMITS, SSM_LIMITS):
        artifact = tmp_path / f"{limits.source.value}.sqlite"
        graph.build(csv, artifact, limits, human_radius=_HUMAN_RADIUS, **_FAST)
        conn = store.connect(artifact)
        try:
            raw = store.get_meta(conn, graph.META_LIMITS_SOURCE)
            assert raw == limits.source.value
            assert graph._limits_from_meta(conn).source is limits.source
        finally:
            conn.close()


MOBILE_LIMITS = dataclasses.replace(
    DATASHEET_LIMITS,
    base_v_max=1.25,
    base_a_max=2.5,
    base_omega_max=0.75,
    base_alpha_max=3.5,
)

MOBILE_BASE_BOUNDS_TEXT = "1.25,2.5,0.75,3.5"


def _mobile_artifact(tmp_path: Path) -> Path:
    """A fixed-base artifact with a mobile robot's base bounds written into it."""
    csv = _stream(tmp_path / "run.csv")
    artifact = tmp_path / "mobile.sqlite"
    graph.build(csv, artifact, DATASHEET_LIMITS, human_radius=_HUMAN_RADIUS, **_FAST)
    conn = store.connect(artifact)
    try:
        conn.execute(
            "UPDATE meta SET value = ? WHERE key = ?",
            (MOBILE_BASE_BOUNDS_TEXT, graph.META_LIMITS_BASE_BOUNDS),
        )
        conn.commit()
    finally:
        conn.close()
    return artifact


def test_a_mobile_artifact_cannot_be_built_at_all_yet(tmp_path: Path) -> None:
    """The refusal that replaced a mobile build, asserted where it is felt."""
    csv = _stream(tmp_path / "run.csv")
    with pytest.raises(Exception) as excinfo:
        graph.build(
            csv,
            tmp_path / "mobile.sqlite",
            MOBILE_LIMITS,
            human_radius=_HUMAN_RADIUS,
            **_FAST,
        )
    assert "base_vel" in str(excinfo.value), str(excinfo.value)

    graph.build(
        csv,
        tmp_path / "bolted.sqlite",
        DATASHEET_LIMITS,
        human_radius=_HUMAN_RADIUS,
        **_FAST,
    )


def test_the_artifact_records_the_base_bounds_it_was_built_from(
    tmp_path: Path,
) -> None:
    """The base bounds round-trip through `meta` (issue #151)."""
    csv = _stream(tmp_path / "run.csv")
    bolted = tmp_path / "bolted.sqlite"
    graph.build(csv, bolted, DATASHEET_LIMITS, human_radius=_HUMAN_RADIUS, **_FAST)
    conn = store.connect(bolted)
    try:
        written = store.get_meta(conn, graph.META_LIMITS_BASE_BOUNDS)
        recovered = graph._limits_from_meta(conn)
    finally:
        conn.close()
    assert written is not None and len(str(written).split(",")) == 4, (
        "a bolted base's zeros were not written as four positional values; an "
        "artifact whose base bounds are absent cannot be told from one whose "
        f"base was standing still. Got {written!r}."
    )
    for name in Limits.BASE_BOUND_FIELDS:
        assert getattr(recovered, name) == getattr(DATASHEET_LIMITS, name)

    conn = store.connect(_mobile_artifact(tmp_path))
    try:
        recovered = graph._limits_from_meta(conn)
    finally:
        conn.close()
    for name in Limits.BASE_BOUND_FIELDS:
        assert getattr(recovered, name) == getattr(MOBILE_LIMITS, name), (
            f"{name} did not survive the round trip through the artifact."
        )


def test_an_artifact_missing_its_base_bounds_is_could_not_evaluate(
    tmp_path: Path,
) -> None:
    """Negative test: a missing base bound refuses; it does not read as zero."""
    key = graph.META_LIMITS_BASE_BOUNDS
    artifact = _mobile_artifact(tmp_path)

    conn = store.connect(artifact)
    try:
        conn.execute("DELETE FROM meta WHERE key = ?", (key,))
        conn.commit()
        assert store.get_meta(conn, key) is None
        with pytest.raises(graph.GraphQueryError, match=key):
            graph._limits_from_meta(conn)
    finally:
        conn.close()


@pytest.mark.parametrize("truncated", ["1.25", "1.25,2.5,0.75", "1.25,2.5,0.75,3.5,9.0"])
def test_an_artifact_whose_base_bounds_are_the_wrong_length_is_refused(
    tmp_path: Path, truncated: str
) -> None:
    """Negative test: a positional value of the wrong length has no valid prefix."""
    artifact = _mobile_artifact(tmp_path)

    conn = store.connect(artifact)
    try:
        conn.execute(
            "UPDATE meta SET value = ? WHERE key = ?",
            (truncated, graph.META_LIMITS_BASE_BOUNDS),
        )
        conn.commit()
        with pytest.raises(
            graph.GraphQueryError, match=graph.META_LIMITS_BASE_BOUNDS
        ):
            graph._limits_from_meta(conn)
    finally:
        conn.close()


def test_an_artifact_that_does_not_record_its_provenance_is_could_not_evaluate(
    tmp_path: Path,
) -> None:
    """Negative test: a missing key is a refusal, never `PROPRIOCEPTIVE`."""
    csv = _stream(tmp_path / "run.csv")
    artifact = tmp_path / "run.sqlite"
    graph.build(csv, artifact, DATASHEET_LIMITS, human_radius=_HUMAN_RADIUS, **_FAST)

    conn = store.connect(artifact)
    try:
        conn.execute("DELETE FROM meta WHERE key = ?", (graph.META_LIMITS_SOURCE,))
        conn.commit()
        assert store.get_meta(conn, graph.META_LIMITS_SOURCE) is None

        with pytest.raises(graph.GraphQueryError, match=graph.META_LIMITS_SOURCE):
            graph._limits_from_meta(conn)
        conn.execute("UPDATE envelope SET geometry_wkb = NULL, outer_wkb = NULL")
        conn.commit()
        with pytest.raises(graph.GraphQueryError, match=graph.META_LIMITS_SOURCE):
            graph.envelope_at(conn, 0.0)
    finally:
        conn.close()


def test_an_unknown_provenance_string_is_refused(tmp_path: Path) -> None:
    """Negative test: a key nobody can parse is could-not-evaluate too."""
    csv = _stream(tmp_path / "run.csv")
    artifact = tmp_path / "run.sqlite"
    graph.build(csv, artifact, DATASHEET_LIMITS, human_radius=_HUMAN_RADIUS, **_FAST)

    conn = store.connect(artifact)
    try:
        conn.execute(
            "UPDATE meta SET value = 'unknown' WHERE key = ?",
            (graph.META_LIMITS_SOURCE,),
        )
        conn.commit()
        with pytest.raises(graph.GraphQueryError, match="not a limit source"):
            graph._limits_from_meta(conn)
    finally:
        conn.close()


def test_an_envelope_edge_may_not_be_written_without_stating_its_layer(
    tmp_path: Path,
) -> None:
    """Negative test at the storage layer: the omission has no fallback."""
    conn = store.create(tmp_path / "hand.sqlite", record_tables=False)
    try:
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
            envelope_hash="a1" * 32,
            area=0.25,
            geometry=Point(0.0, 0.0).buffer(0.5),
            config_id="cfg_0",
            horizon=0.1,
            source="computed",
            outer_area=0.5,
            outer_radius=0.95,
            outer_geometry=Point(0.0, 0.0).buffer(0.95),
        )

        with pytest.raises(store.StoreError, match="no default to fall back on"):
            store.open_edge(
                conn, "HAS_ENVELOPE", "cfg_0", "env_0", 0.0, basis=BASIS_DATASHEET
            )
        with pytest.raises(store.StoreError, match="cannot be layer"):
            store.open_edge(
                conn,
                "HAS_ENVELOPE",
                "cfg_0",
                "env_0",
                0.0,
                layer="C",
                basis=BASIS_DATASHEET,
            )
        for layer, basis in (("A", BASIS_DATASHEET), ("B", BASIS_SSM)):
            assert store.open_edge(
                conn, "HAS_ENVELOPE", "cfg_0", "env_0", 0.0, layer=layer, basis=basis
            )
    finally:
        conn.close()


def test_an_envelope_edge_may_not_be_written_without_stating_its_basis(
    tmp_path: Path,
) -> None:
    """**THE NEGATIVE ISSUE #252 SHIPS WITH.** Two refusals, and they differ."""
    conn = store.create(tmp_path / "basis.sqlite", record_tables=False)
    try:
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
            envelope_hash="a1" * 32,
            area=0.25,
            geometry=Point(0.0, 0.0).buffer(0.5),
            config_id="cfg_0",
            horizon=0.1,
            source="computed",
            outer_area=0.5,
            outer_radius=0.95,
            outer_geometry=Point(0.0, 0.0).buffer(0.95),
        )

        # No basis at all.
        with pytest.raises(store.StoreError, match="no basis was supplied"):
            store.open_edge(conn, "HAS_ENVELOPE", "cfg_0", "env_0", 0.0, layer="A")
        with pytest.raises(store.StoreError, match="in that order"):
            store.open_edge(
                conn,
                "HAS_ENVELOPE",
                "cfg_0",
                "env_0",
                0.0,
                layer="A",
                basis=BASIS_DATASHEET[:1],
            )
        # The pose is not the caller's to state; open_edge reads it.
        with pytest.raises(store.StoreError, match="not the caller's to state"):
            store.open_edge(
                conn,
                "HAS_ENVELOPE",
                "cfg_0",
                "env_0",
                0.0,
                layer="B",
                basis=(
                    BASIS_DATASHEET[0],
                    store.LayerInput(
                        name=store.BASIS_BASE_POSE_SOURCE,
                        value="localized",
                        provenance=store.BASIS_PROVENANCE[
                            store.BASIS_BASE_POSE_SOURCE
                        ],
                        layer="B",
                    ),
                ),
            )
        # And a basis that disagrees with the tag.
        with pytest.raises(store.StoreError, match="the basis it states admits"):
            store.open_edge(
                conn, "HAS_ENVELOPE", "cfg_0", "env_0", 0.0, layer="A", basis=BASIS_SSM
            )
        with pytest.raises(store.StoreError, match="the basis it states admits"):
            store.open_edge(
                conn,
                "HAS_ENVELOPE",
                "cfg_0",
                "env_0",
                0.0,
                layer="B",
                basis=BASIS_DATASHEET,
            )
        # A fixed-layer type has its type for a basis and takes none.
        with pytest.raises(store.StoreError, match="there is no basis to state"):
            store.open_edge(
                conn, "SEPARATION", "cfg_0", "obs", 0.0, basis=BASIS_DATASHEET
            )
        # The positive control: the same edge with the basis its tag follows.
        edge_id = store.open_edge(
            conn, "HAS_ENVELOPE", "cfg_0", "env_0", 0.0, layer="A", basis=BASIS_DATASHEET
        )
        stored = store.edge_basis(conn, edge_id)
        assert [item.name for item in stored] == [
            store.BASIS_LIMITS_SOURCE,
            store.BASIS_BASE_VEL_SOURCE,
            store.BASIS_BASE_POSE_SOURCE,
        ]
        assert store.layer_from_basis(stored) == "A"
    finally:
        conn.close()


_POSE = {"x": 1.2, "y": -0.4, "theta": 0.3}


def test_base_pose_cannot_be_built_without_saying_where_it_came_from() -> None:
    """Negative test: no default, so omitting the provenance is a `TypeError`."""
    with pytest.raises(TypeError, match="source"):
        BasePose(**_POSE)  # type: ignore[call-arg]


@pytest.mark.parametrize("bad", ["localized", "dead_reckoned", None, 0, True])
def test_base_pose_refuses_a_source_that_is_not_a_pose_source(bad: object) -> None:
    """Negative test: the string that spells a value is not the value."""
    with pytest.raises(TypeError, match="PoseSource"):
        BasePose(**_POSE, source=bad)  # type: ignore[arg-type]


def test_no_field_of_base_pose_has_a_default() -> None:
    """The invariant behind the negative test above, so a fourth field inherits it."""
    defaulted = [
        f.name
        for f in dataclasses.fields(BasePose)
        if f.default is not dataclasses.MISSING
        or f.default_factory is not dataclasses.MISSING
    ]
    assert defaulted == []


def test_a_base_pose_is_frozen() -> None:
    """A pose that can be edited after the fact is not evidence of where anything was."""
    pose = BasePose(**_POSE, source=PoseSource.LOCALIZED)
    with pytest.raises(dataclasses.FrozenInstanceError):
        pose.x = 0.0  # type: ignore[misc]


def test_pose_source_distinguishes_dead_reckoning_from_localization() -> None:
    """The vocabulary itself: the two provenances with different failure modes."""
    assert {s.name for s in PoseSource} >= {"DEAD_RECKONED", "LOCALIZED"}
    assert PoseSource.DEAD_RECKONED is not PoseSource.LOCALIZED


def _reg_modules() -> list[ModuleType]:
    """Every module in the package, imported, so an attribute scan can see it all."""
    mods = [importlib.import_module("reg")]
    for info in pkgutil.iter_modules(reg.__path__):
        mods.append(importlib.import_module(f"reg.{info.name}"))
    assert len(mods) > 1, (
        "no modules found under reg/ — the scan below would then pass by "
        "looking at nothing, which is a could-not-evaluate and not a pass."
    )
    return mods


_POSE_LAYER_NAME = re.compile(r"(pose.*layer|layer.*pose)", re.IGNORECASE)


def pose_layer_offenders(modules: list[ModuleType]) -> list[str]:
    """Anything in `modules` that maps a pose provenance to a layer."""
    offenders: list[str] = []
    for module in modules:
        for name, obj in vars(module).items():
            if getattr(obj, "__module__", None) != module.__name__:
                continue  # imported from elsewhere; scanned where it is defined
            if callable(obj) and _POSE_LAYER_NAME.search(name):
                offenders.append(f"{module.__name__}.{name}")
    for module in modules:
        for name, obj in vars(module).items():
            if not isinstance(obj, dict) or not obj:
                continue
            keyed_on_pose = any(isinstance(k, PoseSource) for k in obj)
            holds_layers = any(v in ("A", "B") for v in obj.values())
            if keyed_on_pose and holds_layers:
                offenders.append(f"{module.__name__}.{name}")
    return offenders


def test_no_function_in_reg_maps_a_pose_provenance_to_a_layer() -> None:
    """THE TEST THIS ISSUE IS ABOUT (#149). The mapping must not exist at all."""
    assert pose_layer_offenders(_reg_modules()) == [], (
        f"{offenders} maps a pose provenance to a layer. There is no such "
        "mapping to write: a room-frame pose is Layer B structurally — it is a "
        "statement about the robot's relationship to a map, landmarks or a "
        "frame somebody defined — and no localizer moves it, including a "
        "set-membership estimator returning a guaranteed containing set "
        "(docs/sufficiency.md §5.6, docs/prior-art.md §25). `PoseSource` "
        "records what the pose inherits and over what horizon, not whether it "
        "is certifiable. If this needs to change, it changes what the project "
        "may claim and sufficiency.md moves first."
    )


def _module_that_offends(name: str) -> ModuleType:
    """A module carrying both shapes the scan looks for."""
    module = ModuleType(name)

    def pose_layer(source: PoseSource) -> str:
        return "A" if source is PoseSource.DEAD_RECKONED else "B"

    pose_layer.__module__ = name
    module.pose_layer = pose_layer  # type: ignore[attr-defined]
    module._LAYER_BY_POSE_SOURCE = {  # type: ignore[attr-defined]
        PoseSource.DEAD_RECKONED: "A",
        PoseSource.LOCALIZED: "B",
    }
    return module


def test_the_scan_catches_a_mapping_that_is_there() -> None:
    """**THE NEGATIVE.** Fed a module that maps a pose provenance to a layer,"""
    offenders = pose_layer_offenders([_module_that_offends("reg.fake_offender")])
    assert "reg.fake_offender.pose_layer" in offenders, (
        "the scan did not catch a function named `pose_layer` — the by-name "
        "half is not working, so the absence it asserts is unproven."
    )
    assert "reg.fake_offender._LAYER_BY_POSE_SOURCE" in offenders, (
        "the scan did not catch a dict keyed on PoseSource holding layer tags "
        "— the by-shape half is not working, and that is the half that catches "
        "the mapping arriving under an innocent name."
    )


def test_the_scan_does_not_fire_on_an_innocent_module() -> None:
    """And it must not cry wolf. `envelope_layer` is a real layer mapping that"""
    innocent = ModuleType("reg.fake_innocent")

    def envelope_layer(limits: object) -> str:
        return "A"

    envelope_layer.__module__ = "reg.fake_innocent"
    innocent.envelope_layer = envelope_layer  # type: ignore[attr-defined]
    innocent._LAYER_BY_LIMIT_SOURCE = {  # type: ignore[attr-defined]
        LimitSource.PROPRIOCEPTIVE: "A",
        LimitSource.DERIVED: "B",
    }
    assert pose_layer_offenders([innocent]) == []


def test_the_limit_source_mapping_cannot_be_borrowed_for_a_pose() -> None:
    """Negative test: the one layer mapping that exists refuses a `BasePose`."""
    pose = BasePose(**_POSE, source=PoseSource.DEAD_RECKONED)
    with pytest.raises(TypeError, match="envelope_layer takes a Limits"):
        envelope_layer(pose, None, posed=False)  # type: ignore[arg-type]


def test_propriostate_cannot_hold_a_base_pose() -> None:
    """The boundary this type is on the far side of, asserted with no consumer yet."""
    annotations = {f.name: str(f.type) for f in dataclasses.fields(ProprioState)}
    assert not any("BasePose" in t for t in annotations.values()), (
        f"ProprioState fields {annotations} include a BasePose. A room-frame "
        "pose in Layer A makes every envelope built from that state a Layer B "
        "region wearing a Layer A tag — docs/sufficiency.md §5.6."
    )
    assert set(annotations) == LAYER_A_STATE_FIELDS
    pose_fields = [
        f.name
        for f in dataclasses.fields(ProprioState)
        if f.name.lower() in POSE_FIELD_NAMES
    ]
    assert pose_fields == []


def test_the_outer_bound_refuses_a_base_pose_where_it_measures_from() -> None:
    """The bound the enforcer VETOes on may not be placed by a Layer B pose (#162)."""
    import reg.enforce
    from reg.envelope import SUBSTEP_DT

    pose = BasePose(x=0.4, y=-0.2, theta=0.3, source=PoseSource.LOCALIZED)
    state = ProprioState(
        t=0.0, q=np.array([0.2, 0.4]), qd=np.array([0.0, 0.0]), base_vel=None
    )
    square = Point(0.0, 0.0).buffer(0.1)

    with pytest.raises(TypeError, match="BaseFrame"):
        outer_envelope(state, DATASHEET_LIMITS, 0.2, pose, SUBSTEP_DT)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="BaseFrame"):
        outer_radius(square, pose)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="BaseFrame"):
        reg.enforce._furthest_vertex(square, pose, "test")  # type: ignore[arg-type]


def test_the_outer_bound_does_not_import_a_room_frame_pose() -> None:
    """Structural: the refusal above is only as good as the modules' imports."""
    import reg.enforce
    import reg.envelope

    for module in (reg.envelope, reg.enforce):
        for name, obj in vars(module).items():
            assert obj is not BasePose, (
                f"{module.__name__} binds BasePose as `{name}`. That type is "
                "Layer B; the outer bound is Layer A and takes a BaseFrame the "
                "caller states."
            )


def _posed_store(path: Path, pose_source: str) -> sqlite3.Connection:
    """A hand-built artifact: one bolted configuration and one that states a pose."""
    conn = store.create(path, record_tables=False)
    store.insert_robot_config(
        conn,
        "cfg_bolted",
        "0.000000,0.000000",
        "0.000000,0.000000",
        base_pose=None,
        base_pose_source=None,
    )
    store.insert_robot_config(
        conn,
        "cfg_posed",
        "0.000000,0.000000",
        "0.000000,0.000000",
        base_pose="1.200000,-0.400000,0.300000",
        base_pose_source=pose_source,
    )
    for envelope_id, config_id, digest in (
        ("env_bolted", "cfg_bolted", "a1" * 32),
        ("env_posed", "cfg_posed", "b2" * 32),
    ):
        store.insert_envelope(
            conn,
            envelope_id,
            envelope_hash=digest,
            area=0.25,
            geometry=Point(0.0, 0.0).buffer(0.5),
            config_id=config_id,
            horizon=0.1,
            source="computed",
            outer_area=0.5,
            outer_radius=0.95,
            outer_geometry=Point(0.0, 0.0).buffer(0.95),
        )
    return conn


def test_an_edge_resting_on_a_room_frame_pose_cannot_be_layer_a(
    tmp_path: Path,
) -> None:
    """THE TEST THIS ISSUE IS ABOUT. A Layer A tag on an answer that inherits a"""
    conn = _posed_store(tmp_path / "posed.sqlite", "localized")
    try:
        assert store.open_edge(
            conn,
            "HAS_ENVELOPE",
            "cfg_bolted",
            "env_bolted",
            0.0,
            layer="A",
            basis=BASIS_DATASHEET,
        )

        with pytest.raises(store.StoreError, match="pose in the room") as excinfo:
            store.open_edge(
                conn,
                "HAS_ENVELOPE",
                "cfg_posed",
                "env_posed",
                0.0,
                layer="A",
                basis=BASIS_DATASHEET,
            )
        assert "cfg_posed" in str(excinfo.value)
        posed_edge = store.open_edge(
            conn,
            "HAS_ENVELOPE",
            "cfg_posed",
            "env_posed",
            0.0,
            layer="B",
            basis=BASIS_DATASHEET,
        )
        assert posed_edge
        stored = store.edge_basis(conn, posed_edge)
        assert [(item.name, item.layer) for item in stored] == [
            (store.BASIS_LIMITS_SOURCE, "A"),
            (store.BASIS_BASE_VEL_SOURCE, "A"),
            (store.BASIS_BASE_POSE_SOURCE, "B"),
        ]
        assert store.layer_from_basis(stored) == "B"
    finally:
        conn.close()


@pytest.mark.parametrize("pose_source", [source.value for source in PoseSource])
def test_the_taint_is_the_pose_and_never_its_provenance(
    tmp_path: Path, pose_source: str
) -> None:
    """Both provenances refuse identically, and that is the point."""
    conn = _posed_store(tmp_path / f"{pose_source}.sqlite", pose_source)
    try:
        with pytest.raises(store.StoreError, match="pose in the room"):
            store.open_edge(
                conn,
                "HAS_ENVELOPE",
                "cfg_posed",
                "env_posed",
                0.0,
                layer="A",
                basis=BASIS_DATASHEET,
            )
        edge_id = store.open_edge(
            conn,
            "HAS_ENVELOPE",
            "cfg_posed",
            "env_posed",
            0.0,
            layer="B",
            basis=BASIS_DATASHEET,
        )
        pose_row = store.edge_basis(conn, edge_id)[-1]
        assert pose_row.name == store.BASIS_BASE_POSE_SOURCE
        assert pose_row.value == pose_source
        assert pose_row.layer == "B"
    finally:
        conn.close()


def test_the_word_check_could_never_have_caught_the_pose_on_an_edge() -> None:
    """Why the rule above is a read of the row and not another name check."""
    for name in ("base_pose", "base_pose_source", "x", "y", "theta"):
        assert not any(word in name for word in WORLD_WORDS), (
            f"{name!r} contains a world word, so the word check would catch a "
            "pose arriving under it and the argument for reading the row "
            "instead is weaker than this file says."
        )


def test_an_attestation_edge_over_a_posed_region_is_refused_not_relabelled(
    tmp_path: Path,
) -> None:
    """The other half, and the one that is a claim change rather than a tag."""
    conn = store.create(tmp_path / "records.sqlite", record_tables=True)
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
            envelope_hash="b2" * 32,
            area=0.25,
            geometry=Point(0.0, 0.0).buffer(0.5),
            config_id="cfg_posed",
            horizon=0.1,
            source="computed",
            outer_area=0.5,
            outer_radius=0.95,
            outer_geometry=Point(0.0, 0.0).buffer(0.95),
        )
        store.insert_declaration(
            conn,
            Declaration(
                declaration_id="dec_0",
                seq=0,
                t_issued=0.0,
                horizon=0.1,
                action_class="hold",
                declared_envelope=envelope_wkb(Point(0.0, 0.0).buffer(0.4)),
                prev_hash=GENESIS_HASH,
                mac=UNSIGNED_MAC,
            ),
        )
        with pytest.raises(store.StoreError, match="refused rather than relabelled"):
            store.open_edge(conn, "DECLARED", "dec_0", "env_posed", 0.0)
        # ...and stating a layer is not a way round it: DECLARED takes none.
        with pytest.raises(store.StoreError):
            store.open_edge(conn, "DECLARED", "dec_0", "env_posed", 0.0, layer="B")
    finally:
        conn.close()
