"""Absolute time and identity for a run. **Layer A** — this is part of the record."""

from __future__ import annotations

import dataclasses
import datetime as _dt
from enum import Enum

__all__ = [
    "DATE_FORMAT",
    "DPIA_NONE",
    "Disclosures",
    "IdentityError",
    "OperatorIdKind",
    "RunIdentity",
    "WorkerNotice",
    "WorkerNoticeStatus",
    "format_instant",
    "parse_instant",
]

DATE_FORMAT = "%Y/%m/%d"

_INSTANT_FORMAT = "%Y-%m-%dT%H:%M:%S.%f"

_FORBIDDEN_ID_CHARS = ("\n", "\r", "\t", "\x00")


class IdentityError(ValueError):
    """A run start or an identifier that will not be recorded as given."""


def parse_instant(text: str) -> _dt.datetime:
    """An RFC 3339 instant, normalised to UTC. **Naive input is refused.**"""
    if not isinstance(text, str):
        raise IdentityError(
            f"a run start is an RFC 3339 UTC instant as text, got a "
            f"{type(text).__name__}."
        )
    raw = text.strip()
    if not raw:
        raise IdentityError(
            "a run start was given as an empty string. There is no default: the "
            "instant is a required input, the same way key material is (README, "
            "'not derivable from a seed'), and an artifact that cannot be placed "
            "in time cannot start an EU AI Act Art. 73 clock."
        )
    try:
        moment = _dt.datetime.fromisoformat(raw)
    except ValueError:
        raise IdentityError(
            f"run start {text!r} is not an RFC 3339 instant. Write it as "
            "'2026-08-21T09:00:00Z', or with an explicit offset such as "
            "'2026-08-21T11:00:00+02:00'."
        ) from None
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise IdentityError(
            f"run start {text!r} carries no UTC offset, so it names an instant "
            "only for a reader who already knows which zone the operator was "
            "in. Refusing rather than assuming UTC: an assumed offset is "
            "indistinguishable downstream from a stated one, and it is wrong by "
            "up to fourteen hours."
        )
    return moment.astimezone(_dt.timezone.utc)


def format_instant(moment: _dt.datetime) -> str:
    """An aware datetime as this project writes it: UTC, microseconds, `Z`."""
    if not isinstance(moment, _dt.datetime):
        raise IdentityError(
            f"format_instant takes a datetime, got {type(moment).__name__}."
        )
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise IdentityError(
            "a naive datetime cannot be formatted as a UTC instant; it names no "
            "point on any clock without the offset that was dropped."
        )
    return moment.astimezone(_dt.timezone.utc).strftime(_INSTANT_FORMAT) + "Z"


def _identifier(value: object, name: str) -> str:
    if not isinstance(value, str):
        raise IdentityError(
            f"{name} is a {type(value).__name__}, not a string. It is an opaque "
            "identifier this project does not interpret, but it has to be one."
        )
    if not value.strip():
        raise IdentityError(
            f"{name} is {value!r}. An artifact that cannot say which robot it "
            "describes, or who was operating it, cannot be handed to anyone — "
            "and a blank identifier reads as an absent one in every `meta` dump "
            "while having been supplied. There is no default for it."
        )
    for char in _FORBIDDEN_ID_CHARS:
        if char in value:
            raise IdentityError(
                f"{name}={value!r} contains {char!r}, which makes the value "
                "unreadable where it is stored: `meta` is text, and a newline "
                "splits one value across lines while a NUL truncates it."
            )
    return value


@dataclasses.dataclass(frozen=True)
class RunIdentity:
    """When the run started, which unit ran it, and who was operating."""

    run_start: _dt.datetime
    unit_id: str
    operator_id: str

    def __post_init__(self) -> None:
        if not isinstance(self.run_start, _dt.datetime):
            raise IdentityError(
                f"run_start is a {type(self.run_start).__name__}, not a "
                "datetime. Use RunIdentity.declare(...) to take it as text."
            )
        if self.run_start.tzinfo is None or self.run_start.utcoffset() is None:
            raise IdentityError(
                "run_start is naive. An instant with no offset places the run on "
                "nobody's clock; see parse_instant."
            )
        object.__setattr__(
            self, "run_start", self.run_start.astimezone(_dt.timezone.utc)
        )
        object.__setattr__(self, "unit_id", _identifier(self.unit_id, "unit_id"))
        object.__setattr__(
            self, "operator_id", _identifier(self.operator_id, "operator_id")
        )

    @classmethod
    def declare(
        cls, *, run_start: str, unit_id: str, operator_id: str
    ) -> RunIdentity:
        """Build one from the three strings a CLI takes. All keyword, all required."""
        return cls(
            run_start=parse_instant(run_start),
            unit_id=unit_id,
            operator_id=operator_id,
        )

    @property
    def run_start_text(self) -> str:
        """The declared start as it is written into the artifact."""
        return format_instant(self.run_start)

    def at(self, t: float) -> _dt.datetime:
        """The wall-clock instant `t` seconds into the run."""
        try:
            seconds = float(t)
        except (TypeError, ValueError):
            raise IdentityError(
                f"t={t!r} is not a number of seconds into the run."
            ) from None
        if seconds != seconds or seconds in (float("inf"), float("-inf")):
            raise IdentityError(
                f"t={t!r} is not finite, so it names no instant in the run and "
                "cannot be placed on a wall clock."
            )
        try:
            return self.run_start + _dt.timedelta(seconds=seconds)
        except (OverflowError, OSError, ValueError):
            raise IdentityError(
                f"t={t!r} seconds after {self.run_start_text} is outside the "
                "range a date can represent. Refusing rather than clamping: a "
                "clamped timestamp is a wall-clock time nothing happened at."
            ) from None

    def timestamp_utc(self, t: float) -> str:
        """`t` as an absolute UTC instant, in this project's fixed rendering."""
        return format_instant(self.at(t))

    def date(self, t: float) -> str:
        """DSSAD's `date` element for `t`: `yyyy/mm/dd`, UTC."""
        return self.at(t).strftime(DATE_FORMAT)


DPIA_NONE = "none"

_NOTICE_SEPARATOR = " "


class WorkerNoticeStatus(Enum):
    """Whether the AI Act Art. 26(7) notice was given, as the deployer states it."""

    GIVEN = "given"
    NOT_GIVEN = "not-given"
    NOT_APPLICABLE = "not-applicable"


class OperatorIdKind(Enum):
    """What kind of identifier `meta[operator_id]` is (issue #125)."""

    PSEUDONYM = "pseudonym"
    DIRECT_IDENTIFIER = "direct-identifier"


def _stated_text(value: object, name: str) -> str:
    """A caller-stated string that will be readable in `meta`, or a refusal."""
    if not isinstance(value, str):
        raise IdentityError(
            f"{name} is a {type(value).__name__}, not a string. It is text the "
            "deployer states and this project records without interpreting it."
        )
    if not value.strip():
        raise IdentityError(
            f"{name} is {value!r}. A blank value reads as an absent one in every "
            "`meta` dump while having been supplied, which is the confusion this "
            "key exists to end. There is no default for it: say what is true, "
            "including that nothing was done."
        )
    for char in _FORBIDDEN_ID_CHARS:
        if char in value:
            raise IdentityError(
                f"{name}={value!r} contains {char!r}, which makes the value "
                "unreadable where it is stored: `meta` is text, and a newline "
                "splits one value across lines while a NUL truncates it."
            )
    return value


@dataclasses.dataclass(frozen=True)
class WorkerNotice:
    """The Art. 26(7) notice as the deployer states it: a status and its detail."""

    status: WorkerNoticeStatus
    detail: str

    def __post_init__(self) -> None:
        if not isinstance(self.status, WorkerNoticeStatus):
            raise IdentityError(
                f"WorkerNotice.status must be a WorkerNoticeStatus, got "
                f"{self.status!r}. The vocabulary is {[m.value for m in WorkerNoticeStatus]} "
                "and there is no fourth value: a build that was told nothing "
                "fails rather than recording something that reads like an answer."
            )
        if not isinstance(self.detail, str):
            raise IdentityError(
                f"WorkerNotice.detail is a {type(self.detail).__name__}, not a "
                "string. It is a date, a reason, or empty, depending on the "
                "status beside it."
            )
        if self.status is WorkerNoticeStatus.GIVEN:
            _parse_date(self.detail)
        elif self.status is WorkerNoticeStatus.NOT_APPLICABLE:
            _stated_text(self.detail, "the reason Art. 26(7) is not applicable")
        elif self.detail:
            raise IdentityError(
                f"a {self.status.value!r} worker notice carries {self.detail!r} "
                "beside it. A notice that was not given has no date and no "
                "reason to state; write the empty string, so that the value in "
                "the artifact is the bare negative and nothing reads as a "
                "justification this project would then be recording as one."
            )

    @property
    def text(self) -> str:
        """The value as it is written into the artifact, and as `parse` reads it."""
        if not self.detail:
            return self.status.value
        return self.status.value + _NOTICE_SEPARATOR + self.detail

    @classmethod
    def parse(cls, text: str) -> WorkerNotice:
        """One string — `given <yyyy/mm/dd>`, `not-given`, `not-applicable <why>`."""
        if not isinstance(text, str):
            raise IdentityError(
                f"a worker notice is text, got a {type(text).__name__}."
            )
        raw = text.strip()
        if not raw:
            raise IdentityError(
                "the worker notice is empty. There is no default: EU AI Act "
                "Art. 26(7) requires a deployer who is an employer to inform "
                "workers' representatives and the affected workers before the "
                "system enters service, and an artifact that is silent about it "
                "cannot be told from one built where no notice was given. Say "
                f"{[m.value for m in WorkerNoticeStatus]} — the negative is an "
                "answer, silence is not."
            )
        head, _, rest = raw.partition(_NOTICE_SEPARATOR)
        try:
            status = WorkerNoticeStatus(head)
        except ValueError:
            raise IdentityError(
                f"{head!r} is not a worker-notice status. The vocabulary is "
                f"{[m.value for m in WorkerNoticeStatus]}, and it is closed: a "
                "status invented at a call site would be indistinguishable "
                "downstream from one this project defined."
            ) from None
        return cls(status=status, detail=rest.strip())


def _parse_date(value: object) -> str:
    """A `DATE_FORMAT` date as text, or a refusal naming the format."""
    if not isinstance(value, str) or not value.strip():
        raise IdentityError(
            "a worker notice that was given carries the date it was given on, "
            f"written as {_dt.datetime(2026, 8, 1).strftime(DATE_FORMAT)!r} "
            f"({DATE_FORMAT}, the spelling every date in this artifact uses). "
            f"Got {value!r}: a notice with no date states nothing an assessor "
            "can place against the day the system entered service."
        )
    try:
        parsed = _dt.datetime.strptime(value, DATE_FORMAT)
    except ValueError:
        raise IdentityError(
            f"the worker-notice date {value!r} is not {DATE_FORMAT}. One "
            "spelling of a date per artifact: DSSAD's, which is what every "
            "occurrence in this file already carries."
        ) from None
    if parsed.strftime(DATE_FORMAT) != value:
        raise IdentityError(
            f"the worker-notice date {value!r} does not round-trip through "
            f"{DATE_FORMAT}; write it zero-padded, as "
            f"{parsed.strftime(DATE_FORMAT)!r}."
        )
    return value


@dataclasses.dataclass(frozen=True)
class Disclosures:
    """What the deployer states about the obligations `limitations.md` §8 names."""

    worker_notice: WorkerNotice
    dpia_reference: str
    operator_id_kind: OperatorIdKind

    def __post_init__(self) -> None:
        if not isinstance(self.worker_notice, WorkerNotice):
            raise IdentityError(
                f"Disclosures.worker_notice must be a WorkerNotice, got "
                f"{self.worker_notice!r}. Build one with WorkerNotice.parse — "
                "EU AI Act Art. 26(7) is the obligation, and the artifact has to "
                "say which case it was built in."
            )
        if not isinstance(self.operator_id_kind, OperatorIdKind):
            raise IdentityError(
                f"Disclosures.operator_id_kind must be an OperatorIdKind, got "
                f"{self.operator_id_kind!r}. The vocabulary is "
                f"{[m.value for m in OperatorIdKind]}: a pseudonym whose roster "
                "is held elsewhere and a payroll number are a different "
                "disclosure, and both are opaque strings in `meta`."
            )
        object.__setattr__(
            self,
            "dpia_reference",
            _stated_text(self.dpia_reference, "dpia_reference"),
        )

    @classmethod
    def declare(
        cls, *, worker_notice: str, dpia_reference: str, operator_id_kind: str
    ) -> Disclosures:
        """Build one from the three strings a CLI takes. All keyword, all required."""
        try:
            kind = OperatorIdKind(operator_id_kind)
        except ValueError:
            raise IdentityError(
                f"operator_id_kind={operator_id_kind!r} is not one of "
                f"{[m.value for m in OperatorIdKind]}. There is no default and "
                "nothing is inferred from the id itself: an opaque string looks "
                "the same either way, and only the deployer knows whether a "
                "roster resolves it."
            ) from None
        return cls(
            worker_notice=WorkerNotice.parse(worker_notice),
            dpia_reference=dpia_reference,
            operator_id_kind=kind,
        )
