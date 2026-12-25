"""`reg.identity` — the declared run start, the unit, the operator, and what"""

from __future__ import annotations

import ast
import dataclasses
import datetime as dt
import re
from pathlib import Path

import pytest

from reg.identity import (
    DATE_FORMAT,
    DPIA_NONE,
    Disclosures,
    IdentityError,
    OperatorIdKind,
    RunIdentity,
    WorkerNotice,
    WorkerNoticeStatus,
    format_instant,
    parse_instant,
)

MODULE = Path(__file__).resolve().parent.parent / "reg" / "identity.py"

INSTANT = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z")


def test_a_utc_instant_parses_to_itself() -> None:
    moment = parse_instant("2026-08-21T09:00:00Z")
    assert moment == dt.datetime(2026, 8, 21, 9, 0, tzinfo=dt.timezone.utc)
    assert moment.utcoffset() == dt.timedelta(0)


def test_an_offset_instant_is_normalised_rather_than_refused() -> None:
    """One instant, one spelling in the artifact."""
    assert parse_instant("2026-08-21T11:00:00+02:00") == parse_instant(
        "2026-08-21T09:00:00Z"
    )


def test_a_naive_instant_is_refused_rather_than_assumed_to_be_utc() -> None:
    """THE NEGATIVE this module exists for."""
    with pytest.raises(IdentityError, match="no UTC offset"):
        parse_instant("2026-08-21T09:00:00")


@pytest.mark.parametrize(
    "text", ["", "   ", "yesterday", "2026-13-45T99:99:99Z", "2026/08/21 09:00Z"]
)
def test_a_run_start_that_is_not_an_instant_is_refused(text: str) -> None:
    with pytest.raises(IdentityError):
        parse_instant(text)


def test_a_run_start_that_is_not_text_is_refused() -> None:
    with pytest.raises(IdentityError, match="as text"):
        parse_instant(1_755_766_800)  # type: ignore[arg-type]


def test_an_instant_is_rendered_at_fixed_width() -> None:
    """Six fractional digits whether or not there are any."""
    assert format_instant(parse_instant("2026-08-21T09:00:00Z")) == (
        "2026-08-21T09:00:00.000000Z"
    )
    assert INSTANT.fullmatch(
        format_instant(parse_instant("2026-08-21T09:00:00.5Z"))
    )


def test_formatting_a_naive_datetime_is_refused() -> None:
    with pytest.raises(IdentityError, match="naive"):
        format_instant(dt.datetime(2026, 8, 21, 9, 0))


def test_formatting_something_that_is_not_a_datetime_is_refused() -> None:
    with pytest.raises(IdentityError, match="takes a datetime"):
        format_instant("2026-08-21T09:00:00Z")  # type: ignore[arg-type]


def _identity(**overrides) -> RunIdentity:
    fields = {
        "run_start": "2026-08-21T09:00:00Z",
        "unit_id": "unit-7",
        "operator_id": "op-3",
    }
    fields.update(overrides)
    return RunIdentity.declare(**fields)


def test_a_declared_identity_round_trips_through_its_text_form() -> None:
    identity = _identity()
    assert identity.run_start_text == "2026-08-21T09:00:00.000000Z"
    assert parse_instant(identity.run_start_text) == identity.run_start
    assert identity.unit_id == "unit-7"
    assert identity.operator_id == "op-3"


def test_an_identity_is_frozen() -> None:
    """An audit record that can be mutated after the fact is not evidence."""
    with pytest.raises(dataclasses.FrozenInstanceError):
        _identity().unit_id = "unit-8"  # type: ignore[misc]


@pytest.mark.parametrize("blank", ["", "   ", "\t"])
@pytest.mark.parametrize("field", ["unit_id", "operator_id"])
def test_a_blank_identifier_is_refused(field: str, blank: str) -> None:
    """THE NEGATIVE for "which robot, which shift"."""
    with pytest.raises(IdentityError, match=field):
        _identity(**{field: blank})


@pytest.mark.parametrize("bad", ["unit\n7", "unit\r7", "unit\x007"])
def test_an_identifier_that_would_be_unreadable_in_meta_is_refused(bad: str) -> None:
    with pytest.raises(IdentityError, match="unreadable"):
        _identity(unit_id=bad)


def test_an_identifier_that_is_not_text_is_refused() -> None:
    with pytest.raises(IdentityError, match="not a string"):
        _identity(unit_id=7)


def test_constructing_one_from_a_naive_datetime_is_refused() -> None:
    with pytest.raises(IdentityError, match="naive"):
        RunIdentity(
            run_start=dt.datetime(2026, 8, 21, 9, 0),
            unit_id="unit-7",
            operator_id="op-3",
        )


def test_constructing_one_from_something_that_is_not_a_datetime_is_refused() -> None:
    with pytest.raises(IdentityError, match="not a"):
        RunIdentity(
            run_start="2026-08-21T09:00:00Z",  # type: ignore[arg-type]
            unit_id="unit-7",
            operator_id="op-3",
        )


def test_an_instant_in_the_run_lands_on_the_wall_clock() -> None:
    identity = _identity()
    assert identity.timestamp_utc(0.0) == "2026-08-21T09:00:00.000000Z"
    assert identity.timestamp_utc(3.5) == "2026-08-21T09:00:03.500000Z"
    assert identity.timestamp_utc(3600.0) == "2026-08-21T10:00:00.000000Z"


def test_the_date_element_is_dssads_and_follows_the_instant_over_midnight() -> None:
    """`yyyy/mm/dd`, and it is derived rather than fixed for the whole run."""
    identity = _identity(run_start="2026-08-21T23:59:30Z")
    assert identity.date(0.0) == "2026/08/21"
    assert identity.date(60.0) == "2026/08/22"
    assert dt.datetime.strptime(identity.date(60.0), DATE_FORMAT).day == 22


def test_the_date_and_the_timestamp_agree_on_the_same_instant() -> None:
    """Two renderings of one moment, not two moments."""
    identity = _identity(run_start="2026-08-21T23:59:59Z")
    for t in (0.0, 0.5, 1.0, 2.0, 86_400.0):
        assert identity.timestamp_utc(t).split("T")[0].replace("-", "/") == (
            identity.date(t)
        )


@pytest.mark.parametrize("t", [float("nan"), float("inf"), float("-inf")])
def test_a_non_finite_offset_into_the_run_is_refused(t: float) -> None:
    with pytest.raises(IdentityError, match="not finite"):
        _identity().at(t)


def test_an_offset_that_leaves_the_representable_range_is_refused() -> None:
    """Refused rather than clamped: a timestamp pinned to `datetime.max` is a"""
    with pytest.raises(IdentityError, match="outside the range"):
        _identity().at(1e18)


def test_something_that_is_not_a_number_of_seconds_is_refused() -> None:
    with pytest.raises(IdentityError, match="not a number"):
        _identity().at("later")  # type: ignore[arg-type]


def test_this_module_never_reads_a_clock() -> None:
    """Asserted against the source, like `tests/test_enforce.py`'s import check."""
    forbidden = {"now", "utcnow", "today", "time", "fromtimestamp", "monotonic"}
    tree = ast.parse(MODULE.read_text(encoding="utf-8"))
    called = {
        node.func.attr if isinstance(node.func, ast.Attribute) else node.func.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, (ast.Attribute, ast.Name))
    }
    leaked = sorted(called & forbidden)
    assert not leaked, (
        f"reg/identity.py calls {leaked}. The run start is declared by the "
        "caller and never read from a clock: an ambient one is "
        "indistinguishable downstream from a declared one, and it would break "
        "the determinism property CI checks while leaving a perfectly "
        "well-formed artifact behind."
    )


def test_the_clock_check_can_fail() -> None:
    """The negative for the check above: feed it a module that does read one."""
    tree = ast.parse("import datetime\n\ndef start():\n    return datetime.now()\n")
    called = {
        node.func.attr if isinstance(node.func, ast.Attribute) else node.func.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, (ast.Attribute, ast.Name))
    }
    assert called & {"now", "utcnow", "today", "time", "fromtimestamp", "monotonic"}


def _disclosures(**overrides) -> Disclosures:
    fields = {
        "worker_notice": "not-given",
        "dpia_reference": DPIA_NONE,
        "operator_id_kind": "pseudonym",
    }
    fields.update(overrides)
    return Disclosures.declare(**fields)


@pytest.mark.parametrize(
    "stated",
    [
        "given 2026/08/01",
        "not-given",
        "not-applicable this cell runs unstaffed",
    ],
)
def test_every_worker_notice_answer_round_trips_through_its_text_form(
    stated: str,
) -> None:
    """What goes into the artifact is what the deployer wrote."""
    assert WorkerNotice.parse(stated).text == stated
    assert _disclosures(worker_notice=stated).worker_notice.text == stated


def test_the_negatives_are_values_rather_than_absences() -> None:
    """`not-given` and `none` are answers; nothing here may be omitted."""
    stated = _disclosures()
    assert stated.worker_notice.status is WorkerNoticeStatus.NOT_GIVEN
    assert stated.dpia_reference == DPIA_NONE
    assert stated.operator_id_kind is OperatorIdKind.PSEUDONYM


def test_disclosures_are_frozen() -> None:
    with pytest.raises(dataclasses.FrozenInstanceError):
        _disclosures().dpia_reference = "DPIA-1"  # type: ignore[misc]


@pytest.mark.parametrize("blank", ["", "   ", "\t"])
def test_a_blank_worker_notice_is_refused(blank: str) -> None:
    """THE NEGATIVE for "required, no default"."""
    with pytest.raises(IdentityError, match="26\\(7\\)|empty"):
        _disclosures(worker_notice=blank)


@pytest.mark.parametrize("blank", ["", "   ", "\t"])
def test_a_blank_dpia_reference_is_refused(blank: str) -> None:
    with pytest.raises(IdentityError, match="dpia_reference"):
        _disclosures(dpia_reference=blank)


@pytest.mark.parametrize(
    "status", ["informed", "GIVEN", "yes", "not applicable", "none"]
)
def test_a_worker_notice_status_outside_the_vocabulary_is_refused(
    status: str,
) -> None:
    """The vocabulary is closed, and near-misses are the cases that matter."""
    with pytest.raises(IdentityError, match="worker-notice status"):
        _disclosures(worker_notice=status)


@pytest.mark.parametrize("kind", ["", "anonymous", "pseudonymous", "direct"])
def test_an_operator_id_kind_outside_the_vocabulary_is_refused(kind: str) -> None:
    """And nothing is inferred from the id itself — it is opaque either way."""
    with pytest.raises(IdentityError, match="operator_id_kind"):
        _disclosures(operator_id_kind=kind)


@pytest.mark.parametrize(
    "notice",
    ["given", "given soon", "given 2026-08-01", "given 01/08/2026", "given 2026/8/1"],
)
def test_a_notice_given_without_a_readable_date_is_refused(notice: str) -> None:
    """A `given` with no date states nothing an assessor can place."""
    with pytest.raises(IdentityError, match="date"):
        _disclosures(worker_notice=notice)


def test_a_notice_that_was_never_given_carries_nothing_beside_it() -> None:
    """Two facts inside one value, disagreeing, is worse than either alone."""
    with pytest.raises(IdentityError, match="not-given"):
        WorkerNotice(status=WorkerNoticeStatus.NOT_GIVEN, detail="2026/08/01")


def test_a_not_applicable_notice_without_a_reason_is_refused() -> None:
    """The member closest to an adjudication, held to stating why."""
    with pytest.raises(IdentityError, match="not applicable|reason"):
        _disclosures(worker_notice="not-applicable")
    stated = _disclosures(worker_notice="not-applicable this cell runs unstaffed")
    assert stated.worker_notice.detail == "this cell runs unstaffed"


@pytest.mark.parametrize("bad", ["none\nnone", "none\x00", "none\rnone"])
def test_a_dpia_reference_that_would_be_unreadable_in_meta_is_refused(
    bad: str,
) -> None:
    with pytest.raises(IdentityError, match="unreadable"):
        _disclosures(dpia_reference=bad)


@pytest.mark.parametrize(
    "field, value",
    [
        ("worker_notice", 7),
        ("dpia_reference", 7),
        ("operator_id_kind", 7),
    ],
)
def test_a_disclosure_that_is_not_text_is_refused(field: str, value: object) -> None:
    with pytest.raises(IdentityError):
        _disclosures(**{field: value})


def test_constructing_disclosures_from_the_wrong_types_is_refused() -> None:
    """The dataclass is reachable directly, so it checks rather than assumes."""
    with pytest.raises(IdentityError, match="WorkerNotice"):
        Disclosures(
            worker_notice="not-given",  # type: ignore[arg-type]
            dpia_reference=DPIA_NONE,
            operator_id_kind=OperatorIdKind.PSEUDONYM,
        )
    with pytest.raises(IdentityError, match="OperatorIdKind"):
        Disclosures(
            worker_notice=WorkerNotice(
                status=WorkerNoticeStatus.NOT_GIVEN, detail=""
            ),
            dpia_reference=DPIA_NONE,
            operator_id_kind="pseudonym",  # type: ignore[arg-type]
        )
    with pytest.raises(IdentityError, match="WorkerNoticeStatus"):
        WorkerNotice(status="given", detail="2026/08/01")  # type: ignore[arg-type]


def test_no_disclosure_value_is_a_number_or_a_bare_boolean() -> None:
    """Every value a reader meets in `meta` is a word they can read."""
    for member in (*WorkerNoticeStatus, *OperatorIdKind):
        assert isinstance(member.value, str) and member.value.strip()
        assert not member.value.isdigit()
    assert DPIA_NONE == "none"
