"""Enforcement: the independent bound, the `Verdict`, and the nine faults. **Phase 4.**"""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass, replace
from typing import ClassVar, Literal, get_args

import numpy as np
import shapely
from shapely.geometry import Polygon
from shapely.geometry.base import BaseGeometry
from shapely.ops import unary_union

from reg.chain import (
    EPOCH_RECORDS,
    GENESIS_HASH,
    UNSIGNED_MAC,
    EpochSigner,
    Key,
    MacCheck,
    MacState,
    Role,
    chain_hash,
    epoch_key_material,
    is_hash,
    sign,
    verify,
)

from reg.declare import ACTION_CLASSES, Declaration
from reg.envelope import HASH_COORD_PRECISION, outer_envelope, outer_radius
from reg.kinematics import ORIGIN_FRAME, BaseFrame, _base_frame, link_polygons
from reg.types import Limits, ProprioState

__all__ = [
    "FAULTS",
    "MISMATCH_RESOLUTION_M",
    "OUTCOMES",
    "Acknowledgment",
    "EnforcementError",
    "Enforcer",
    "Outcome",
    "Verdict",
    "body_polygon",
    "computed_bound",
    "declared_bound",
    "envelope_excess",
    "escape_region",
    "horizon_bound",
    "horizon_excess",
    "sign_acknowledgment",
    "sign_verdict",
    "verify_acknowledgment",
    "verify_verdict",
]

MISMATCH_RESOLUTION_M: float = 10.0**-HASH_COORD_PRECISION

Outcome = Literal["PERMIT", "CLAMP", "VETO", "SAFE_STATE"]

OUTCOMES: tuple[str, ...] = get_args(Outcome)

FAULTS: tuple[str, ...] = (
    "no_declaration",
    "stale_declaration",
    "declaration_action_mismatch",
    "envelope_overclaim",
    "out_of_vocabulary_action",
    "unattributed",
    "replay_or_reorder",
    "watchdog_expiry",
    "escalation_failure",
)

PASSIVATING_FAULTS: frozenset[str] = frozenset(FAULTS) - {"declaration_action_mismatch"}


class EnforcementError(ValueError):
    """Enforcement could not be performed as specified, so it was not performed."""


@dataclass(frozen=True)
class Verdict:
    """Enforcement's finding about one commanded action. Fields exactly as"""

    SIGNING_ROLE: ClassVar[Role] = "enforcement"

    verdict_id: str
    declaration_id: str | None
    seq: int
    t: float
    outcome: str
    fault: str | None
    clamped_envelope: bytes | None
    prev_hash: str
    mac: str

    def __post_init__(self) -> None:
        _check_id(self.verdict_id, "verdict_id")
        if self.declaration_id is not None:
            _check_id(self.declaration_id, "declaration_id")

        if isinstance(self.seq, bool) or not isinstance(self.seq, (int, np.integer)):
            raise EnforcementError(
                f"seq must be an int, got {self.seq!r}. It is what makes a "
                "reordered verdict stream detectable."
            )
        object.__setattr__(self, "seq", int(self.seq))
        if self.seq < 0:
            raise EnforcementError(f"seq must be >= 0, got {self.seq}.")

        object.__setattr__(self, "t", _finite(self.t, "t"))

        if self.outcome not in OUTCOMES:
            raise EnforcementError(
                f"outcome {self.outcome!r} is not one of {list(OUTCOMES)}. The "
                "four responses are the taxonomy's, and an outcome nothing "
                "recognises is one no query can filter on."
            )
        if self.fault is not None and self.fault not in FAULTS:
            raise EnforcementError(
                f"fault {self.fault!r} is not in the taxonomy {list(FAULTS)}. "
                "The nine are the contribution; a tenth invented at a call site "
                "would be a finding nothing downstream knows how to read."
            )

        if (self.outcome == "PERMIT") != (self.fault is None):
            raise EnforcementError(
                f"outcome {self.outcome!r} with fault {self.fault!r}: PERMIT is "
                "the outcome with no fault and the only one. Every other outcome "
                "names the fault from the taxonomy that produced it."
            )

        if self.clamped_envelope is not None:
            _parse_wkb(self.clamped_envelope, "clamped_envelope")
        if (self.outcome == "CLAMP") != (self.clamped_envelope is not None):
            raise EnforcementError(
                f"outcome {self.outcome!r} with clamped_envelope="
                f"{'set' if self.clamped_envelope is not None else 'None'}. "
                "`clamped_envelope` is the bound actually applied: a CLAMP has "
                "one by definition, and PERMIT, VETO and SAFE_STATE do not — a "
                "veto that carried a bound would read as though something had "
                "been allowed inside it."
            )

        if not is_hash(self.prev_hash):
            raise EnforcementError(
                f"prev_hash {self.prev_hash!r} is not a SHA-256 hex digest. The "
                "first record of a chain links to GENESIS_HASH."
            )
        if self.mac != UNSIGNED_MAC and not is_hash(self.mac):
            raise EnforcementError(
                f"mac {self.mac!r} is neither UNSIGNED_MAC nor a SHA-256 hex "
                "digest. A malformed MAC is a could-not-evaluate for every reader."
            )

    @property
    def is_signed(self) -> bool:
        """Whether a MAC is present. Says nothing about whether it is correct."""
        return self.mac != UNSIGNED_MAC

    def envelope(self) -> Polygon | None:
        """The applied bound as a polygon, or `None` when no bound was applied."""
        if self.clamped_envelope is None:
            return None
        return _parse_wkb(self.clamped_envelope, "clamped_envelope")


@dataclass(frozen=True)
class Acknowledgment:
    """The record that unlocks reintegration after a passivation."""

    SIGNING_ROLE: ClassVar[Role] = "enforcement"

    ack_id: str
    verdict_id: str
    seq: int
    t: float
    fault: str
    reason: str
    prev_hash: str
    mac: str

    def __post_init__(self) -> None:
        _check_id(self.ack_id, "ack_id")
        if isinstance(self.seq, bool) or not isinstance(self.seq, (int, np.integer)):
            raise EnforcementError(
                f"seq must be an int, got {self.seq!r}. It is this record's "
                "position in the enforcement chain, not a time."
            )
        object.__setattr__(self, "seq", int(self.seq))
        if self.seq < 0:
            raise EnforcementError(
                f"seq {self.seq} is negative. The chain's first record is 0."
            )
        object.__setattr__(self, "t", _finite(self.t, "t"))
        if self.fault not in FAULTS:
            raise EnforcementError(
                f"fault {self.fault!r} is not in the taxonomy {list(FAULTS)}; an "
                "acknowledgment of something that is not a fault clears nothing."
            )
        _check_id(self.verdict_id, "verdict_id")
        if not isinstance(self.reason, str) or not self.reason.strip():
            raise EnforcementError(
                f"reason {self.reason!r} is empty. An acknowledgment is a human "
                "statement that it is safe to resume; without one the record "
                "shows a passivation clearing itself."
            )
        if not is_hash(self.prev_hash):
            raise EnforcementError(
                f"prev_hash {self.prev_hash!r} is not a SHA-256 hex digest."
            )
        if self.mac != UNSIGNED_MAC and not is_hash(self.mac):
            raise EnforcementError(
                f"mac {self.mac!r} is neither UNSIGNED_MAC nor a SHA-256 hex digest."
            )

    @property
    def is_signed(self) -> bool:
        return self.mac != UNSIGNED_MAC


def _check_id(value: object, name: str) -> str:
    if not isinstance(value, str) or not value:
        raise EnforcementError(
            f"{name} must be a non-empty str, got {value!r}. It is how one record "
            "names another."
        )
    if any(c.isspace() or ord(c) < 0x20 for c in value):
        raise EnforcementError(
            f"{name} {value!r} contains whitespace or a control character. It ends "
            "up in a canonical serialization and in a store key; a newline in it "
            "would make the record's text form ambiguous."
        )
    return value


def _finite(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(
        value, (int, float, np.integer, np.floating)
    ):
        raise EnforcementError(f"{name} must be a number, got {value!r}.")
    out = float(value)
    if not math.isfinite(out):
        raise EnforcementError(
            f"{name} is {out!r}. A non-finite time in a record makes every "
            "staleness and watchdog comparison downstream vacuously true or "
            "vacuously false, with nothing reporting which."
        )
    return out


def _parse_wkb(payload: object, name: str) -> Polygon:
    """A polygon field of a record, or a construction-time refusal."""
    if not isinstance(payload, bytes):
        raise EnforcementError(
            f"{name} must be WKB bytes, got {type(payload).__name__}. The record "
            "is bytes: a shapely object cannot be hashed, chained or stored."
        )
    if not payload:
        raise EnforcementError(
            f"{name} is empty. An empty bound is not 'no bound' — every "
            "containment test against it passes vacuously."
        )
    try:
        geometry = shapely.from_wkb(payload)
    except Exception:  # shapely raises several types for bad WKB
        raise EnforcementError(
            f"{name} is not readable as WKB. Refusing to construct: a verdict "
            "whose applied bound cannot be read is one no auditor can check."
        ) from None
    if not isinstance(geometry, Polygon):
        raise EnforcementError(
            f"{name} is a {type(geometry).__name__}, not a Polygon."
        )
    if geometry.is_empty:
        raise EnforcementError(
            f"{name} is an empty polygon, which every containment test reads as "
            "'the body may be nowhere' rather than as the failed computation it is."
        )
    if not geometry.is_valid:
        raise EnforcementError(
            f"{name} is an invalid polygon: {shapely.is_valid_reason(geometry)}."
        )
    return geometry


def sign_verdict(verdict: Verdict, key: Key) -> Verdict:
    """Return a copy carrying its MAC under the **enforcement** key."""
    if not isinstance(verdict, Verdict):
        raise TypeError(f"sign_verdict takes a Verdict, got {type(verdict).__name__}.")
    if verdict.is_signed:
        raise EnforcementError(
            f"verdict {verdict.verdict_id!r} is already signed. Re-signing would "
            "replace an existing attribution with a new one that verifies, which "
            "is precisely the edit the chain exists to make visible."
        )
    return replace(verdict, mac=sign(verdict, key))


def verify_verdict(verdict: Verdict, key: Key | None) -> MacCheck:
    """Check a verdict's MAC. Three states — see `reg.chain.verify`, never a bool."""
    if not isinstance(verdict, Verdict):
        raise TypeError(
            f"verify_verdict takes a Verdict, got {type(verdict).__name__}."
        )
    return verify(verdict, verdict.mac, key)


def sign_acknowledgment(ack: Acknowledgment, key: Key) -> Acknowledgment:
    """Return a copy carrying its MAC under the **enforcement** key."""
    if not isinstance(ack, Acknowledgment):
        raise TypeError(
            f"sign_acknowledgment takes an Acknowledgment, got {type(ack).__name__}."
        )
    if ack.is_signed:
        raise EnforcementError(f"acknowledgment {ack.ack_id!r} is already signed.")
    return replace(ack, mac=sign(ack, key))


def verify_acknowledgment(ack: Acknowledgment, key: Key | None) -> MacCheck:
    """Check an acknowledgment's MAC. Three states, never a bool."""
    if not isinstance(ack, Acknowledgment):
        raise TypeError(
            f"verify_acknowledgment takes an Acknowledgment, got {type(ack).__name__}."
        )
    return verify(ack, ack.mac, key)


def _driven_base_fields(limits: Limits) -> tuple[str, ...]:
    """The base actuation bounds that are nonzero, in field order (issue #164)."""
    return tuple(
        name for name in Limits.BASE_BOUND_FIELDS if float(getattr(limits, name)) > 0.0
    )


def _stated_base_bounds(limits: Limits, fields: tuple[str, ...]) -> str:
    """`base_v_max=0.8, base_omega_max=1.2` — the fields, with what was stated."""
    return ", ".join(f"{name}={float(getattr(limits, name))}" for name in fields)


def computed_bound(limits: Limits) -> float:
    """Radius of the workspace disc, metres. **Only for a base that cannot move.**"""
    if not isinstance(limits, Limits):
        raise EnforcementError(
            f"computed_bound takes a Limits, got {type(limits).__name__}."
        )
    driven = _driven_base_fields(limits)
    if driven:
        stated = _stated_base_bounds(limits, driven)
        raise EnforcementError(
            f"there is no workspace disc for this robot: {stated}, so the base "
            "can move and the workspace is unbounded — given enough time it "
            "reaches everywhere. `sum(link_lengths) + link_radius` is finite "
            "only because the base is bolted to the origin. That is a "
            "could-not-evaluate, not a gap to fill: a large plausible radius "
            "would VETO while looking principled, and a bound nobody can justify "
            "is the one failure mode a bound that VETOes must not have. The "
            "horizon-limited bound does exist for this robot — call "
            "horizon_bound(state, limits, window, substep_dt), which rests on "
            "reg.envelope.outer_envelope alone when the base can drive. "
            "docs/mobile-base.md §1, docs/limitations.md §3 and §9, issue #164."
        )
    lengths = np.asarray(limits.link_lengths, dtype=float)
    if lengths.ndim != 1 or lengths.shape[0] == 0:
        raise EnforcementError(
            f"limits.link_lengths must be a non-empty 1-D array, got shape "
            f"{lengths.shape}."
        )
    if not np.all(np.isfinite(lengths)) or np.any(lengths <= 0.0):
        raise EnforcementError(
            f"limits.link_lengths must all be finite and strictly positive, got "
            f"{lengths!r}. A bound computed from one that is not would be smaller "
            "than the robot, and everything it cleared would be cleared wrongly."
        )
    radius = float(limits.link_radius)
    if not math.isfinite(radius) or radius <= 0.0:
        raise EnforcementError(
            f"limits.link_radius must be finite and strictly positive, got "
            f"{limits.link_radius!r}."
        )
    return float(lengths.sum() + radius)


def horizon_bound(
    state: ProprioState, limits: Limits, horizon: float, substep_dt: float
) -> float:
    """Radius of the bound for **this instant and this horizon**, metres (#82)."""
    if not isinstance(state, ProprioState):
        raise EnforcementError(
            f"horizon_bound takes a ProprioState, got {type(state).__name__}. "
            "This is the Layer A boundary: enforcement computes its bound from "
            "what the robot knows about itself. If you hold a StateFrame, call "
            ".proprio()."
        )
    substep_dt = _finite(substep_dt, "substep_dt")
    if substep_dt <= 0.0:
        raise EnforcementError(
            f"substep_dt must be strictly positive, got {substep_dt}. It is the "
            "grid the outer set's soundness argument is stated over, and there "
            "is no bound at all on a grid with no steps in it."
        )
    try:
        region = outer_envelope(state, limits, horizon, ORIGIN_FRAME, substep_dt)
    except (TypeError, ValueError) as exc:
        raise EnforcementError(
            f"the horizon-limited outer reachable set could not be computed: "
            f"{exc}. That is a could-not-evaluate; silently falling back to the "
            "workspace disc would report a check that ran when it did not. It "
            "is raised rather than recorded as a verdict because none of the "
            f"nine faults {list(FAULTS)} names this condition and a verdict must "
            "name one — see reg/enforce.py's header, issue #106."
        ) from None
    outer = outer_radius(region, ORIGIN_FRAME)
    if _driven_base_fields(limits):
        return outer
    return min(computed_bound(limits), outer)


def _furthest_vertex(region: BaseGeometry, base: BaseFrame, fn: str) -> float:
    """The greatest distance from `base` over a region, metres."""
    try:
        base = _base_frame(base, f"{fn}'s base")
    except TypeError as exc:
        raise EnforcementError(str(exc)) from None
    if not isinstance(region, BaseGeometry):
        raise EnforcementError(
            f"{fn} takes a shapely geometry, got {type(region).__name__}."
        )
    if region.is_empty:
        raise EnforcementError(
            f"{fn} was given an empty geometry. That is a could-not-evaluate, "
            "not a region that trivially fits."
        )
    if not region.is_valid:
        raise EnforcementError(
            f"{fn} was given an invalid geometry: {shapely.is_valid_reason(region)}."
        )
    coords = shapely.get_coordinates(region)
    if coords.size == 0:
        raise EnforcementError(f"{fn} was given a geometry with no coordinates.")
    return float(np.hypot(coords[:, 0] - base.x, coords[:, 1] - base.y).max())


def envelope_excess(region: BaseGeometry, limits: Limits) -> float:
    """How far a declared region reaches beyond `computed_bound`, metres."""
    return _furthest_vertex(region, ORIGIN_FRAME, "envelope_excess") - computed_bound(
        limits
    )


def horizon_excess(
    region: BaseGeometry,
    state: ProprioState,
    limits: Limits,
    horizon: float,
    substep_dt: float,
) -> float:
    """How far a declared region reaches beyond `horizon_bound`, metres (#82)."""
    return _furthest_vertex(region, ORIGIN_FRAME, "horizon_excess") - horizon_bound(
        state, limits, horizon, substep_dt
    )


def declared_bound(declaration: Declaration) -> Polygon:
    """The declared region, dilated by `MISMATCH_RESOLUTION_M`, ready to test against."""
    if not isinstance(declaration, Declaration):
        raise EnforcementError(
            f"declared_bound takes a Declaration, got {type(declaration).__name__}."
        )
    try:
        region = declaration.envelope()
    except Exception as exc:  # a record built elsewhere may not parse
        raise EnforcementError(
            f"declaration {declaration.declaration_id!r} carries a "
            f"declared_envelope that cannot be read: {exc}."
        ) from None
    dilated = region.buffer(MISMATCH_RESOLUTION_M)
    if dilated.is_empty or not dilated.is_valid:
        raise EnforcementError(
            f"dilating the declared envelope of "
            f"{declaration.declaration_id!r} by {MISMATCH_RESOLUTION_M} m "
            "produced an empty or invalid region, so there is nothing to "
            "adjudicate against."
        )
    return dilated


def escape_region(body: BaseGeometry, bound: BaseGeometry) -> BaseGeometry:
    """The part of `body` lying outside `bound`. Empty means no escape."""
    for name, geometry in (("body", body), ("bound", bound)):
        if not isinstance(geometry, BaseGeometry):
            raise EnforcementError(
                f"escape_region {name} must be a shapely geometry, got "
                f"{type(geometry).__name__}."
            )
        if geometry.is_empty:
            raise EnforcementError(
                f"escape_region was given an empty {name}. An empty body is "
                "inside every bound and an empty bound contains nothing; both "
                "are failed computations, not answers."
            )
    try:
        return body.difference(bound)
    except Exception as exc:
        raise EnforcementError(
            f"the overlay of the commanded body against the declared bound "
            f"failed: {exc}. That is a could-not-evaluate; reporting no escape "
            "would let it pass as a PERMIT."
        ) from None


def body_polygon(state: ProprioState, limits: Limits) -> Polygon:
    """The robot's body at `state.q`: the union of its links. Layer A."""
    if not isinstance(state, ProprioState):
        raise EnforcementError(
            f"body_polygon takes a ProprioState, got {type(state).__name__}. This "
            "is the Layer A boundary: enforcement decides from what the robot "
            "knows about itself. If you hold a StateFrame, call .proprio()."
        )
    region = unary_union(list(link_polygons(state.q, limits, ORIGIN_FRAME)))
    if region.is_empty:
        raise EnforcementError(
            "the robot body came out empty. That is a failed computation, not a "
            "robot with no extent — an empty body is inside every declared bound."
        )
    if not isinstance(region, Polygon):
        raise EnforcementError(
            f"the robot body is a {type(region).__name__}, not a Polygon. "
            "Consecutive links share a joint, so the union is connected by "
            "construction; a disconnected result means the kinematics is wrong, "
            "and adjudicating against it would put that in the record."
        )
    return region


class Enforcer:
    """The Recovery Function: adjudicates every commanded action, emits verdicts."""

    def __init__(
        self,
        limits: Limits,
        *,
        signer: EpochSigner,
        policy_key: Key | None,
        watchdog_period_s: float,
        t_start: float,
        substep_dt: float,
        id_prefix: str,
        epoch_records: int = EPOCH_RECORDS,
    ) -> None:
        if not isinstance(limits, Limits):
            raise EnforcementError(
                f"limits must be a Limits, got {type(limits).__name__}."
            )
        if not isinstance(signer, EpochSigner) or signer.role != "enforcement":
            raise EnforcementError(
                f"signer must be the enforcement EpochSigner, got {signer!r}. "
                "Verdicts signed with the policy key would attribute "
                "enforcement's findings to the party they are findings about."
            )
        if (
            not isinstance(epoch_records, int)
            or isinstance(epoch_records, bool)
            or epoch_records <= 0
        ):
            raise EnforcementError(
                f"epoch_records must be a positive int, got {epoch_records!r}. "
                "It is the epoch size the policy's signer closed epochs at; "
                "the declaration's epoch — and so the key its MAC is checked "
                "under — is its seq within that schedule."
            )
        if policy_key is not None and (
            not isinstance(policy_key, Key) or policy_key.role != "policy"
        ):
            raise EnforcementError(
                f"policy_key must be the policy Key or None, got {policy_key!r}. "
                "None means 'no key available', which is could-not-evaluate; it "
                "is not a way to skip the check."
            )
        watchdog_period_s = _finite(watchdog_period_s, "watchdog_period_s")
        if watchdog_period_s <= 0.0:
            raise EnforcementError(
                f"watchdog_period_s must be strictly positive, got "
                f"{watchdog_period_s}. A zero or negative period expires at the "
                "instant enforcement starts, which is a safe state manufactured "
                "by the configuration rather than observed in the run."
            )
        substep_dt = _finite(substep_dt, "substep_dt")
        if substep_dt <= 0.0:
            raise EnforcementError(
                f"substep_dt must be strictly positive, got {substep_dt}. It is "
                "the grid the overclaim bound's soundness argument is stated "
                "over, and there is no bound at all on a grid with no steps in "
                "it (issue #106)."
            )
        _check_id(id_prefix, "id_prefix")

        self._limits = limits
        self._signer = signer
        self._policy_key = policy_key
        self._epoch_records = epoch_records
        self._watchdog_period_s = watchdog_period_s
        self._substep_dt = substep_dt
        self._id_prefix = id_prefix
        self._driven_base = _driven_base_fields(limits)
        self._bound: float | None = (
            None if self._driven_base else computed_bound(limits)
        )
        self._disc_note = (
            (
                "there is no workspace disc for this robot: "
                f"{_stated_base_bounds(limits, self._driven_base)}, so the base "
                "can move and the workspace is unbounded, and this bound rests "
                "on reg.envelope.outer_envelope alone"
            )
            if self._driven_base
            else (
                "the workspace disc, which has no horizon in it, is "
                f"{self._bound:.4f} m"
            )
        )

        self._t_start = _finite(t_start, "t_start")
        self._last_heard_t = self._t_start
        self._last_action_t: float | None = None

        self._open: Declaration | None = None
        self._open_bound: Polygon | None = None
        self._last_declaration_seq: int | None = None

        self._passivating_verdict_id: str | None = None
        self._passivation_fault: str | None = None
        self._acknowledged_verdict_id: str | None = None
        self._escalated = False

        self._prev_hash = GENESIS_HASH
        self._seq = 0
        self._verdicts: list[Verdict] = []
        self._acknowledgments: list[Acknowledgment] = []
        self._reasons: dict[str, str] = {}

    # -- read-only views -------------------------------------------------

    @property
    def verdicts(self) -> tuple[Verdict, ...]:
        """Every verdict emitted, in order. The stream Phase 5 builds edges from."""
        return tuple(self._verdicts)

    @property
    def acknowledgments(self) -> tuple[Acknowledgment, ...]:
        return tuple(self._acknowledgments)

    @property
    def head_hash(self) -> str:
        """`chain_hash` of the last record emitted, or `GENESIS_HASH` if none."""
        return self._prev_hash

    @property
    def is_passivated(self) -> bool:
        return self._passivation_fault is not None

    @property
    def passivation_fault(self) -> str | None:
        """The fault holding the enforcer passivated, or `None`."""
        return self._passivation_fault

    @property
    def open_declaration(self) -> Declaration | None:
        """The accepted declaration actions are adjudicated against, if any."""
        return self._open

    @property
    def bound(self) -> float | None:
        """The workspace disc's radius, metres, or `None` if there is none."""
        return self._bound

    @property
    def substep_dt(self) -> float:
        """The integration grid the overclaim bound is computed on, seconds."""
        return self._substep_dt

    @property
    def escalated(self) -> bool:
        """Whether an `escalate` declaration was received since passivating."""
        return self._escalated

    # -- declarations ----------------------------------------------------

    def offer(self, declaration: Declaration, state: ProprioState) -> Verdict | None:
        """Present a declaration. Returns a verdict **only if it is refused**."""
        if not isinstance(declaration, Declaration):
            raise EnforcementError(
                f"offer takes a Declaration, got {type(declaration).__name__}. "
                "Enforcement reads the record, not an object that resembles it."
            )
        if not isinstance(state, ProprioState):
            raise EnforcementError(
                f"offer takes a ProprioState as its second argument, got "
                f"{type(state).__name__}. This is the Layer A boundary: the "
                "bound is computed from what the robot knows about itself. If "
                "you hold a StateFrame, call .proprio()."
            )
        state_t = _finite(state.t, "state.t")
        if state_t > declaration.t_issued:
            raise EnforcementError(
                f"the state offered with declaration "
                f"{declaration.declaration_id!r} is at t={state_t}, after the "
                f"declaration was issued at t={declaration.t_issued}. The bound "
                "is integrated forward from this pose, so a pose the claimed "
                "interval has already left would bound a window that does not "
                "contain the interval — an unsound bound with a sound one's shape."
            )

        self._last_heard_t = max(self._last_heard_t, declaration.t_issued)

        policy_key = self._policy_key
        if policy_key is not None:
            policy_key = Key(
                role="policy",
                material=epoch_key_material(
                    policy_key.material,
                    int(declaration.seq) // self._epoch_records,
                ),
            )
        check = verify(declaration, declaration.mac, policy_key)
        if check.state is MacState.INVALID:
            return self._refuse(declaration, "unattributed", check.reason)
        if check.state is MacState.COULD_NOT_EVALUATE:
            return self._refuse(declaration, "unattributed", check.reason)
        if check.state is not MacState.VALID:  # pragma: no cover - MacState is closed
            raise EnforcementError(
                f"unhandled MAC state {check.state!r}; refusing to guess whether "
                "this record is attributed."
            )

        if declaration.action_class not in ACTION_CLASSES:
            return self._refuse(
                declaration,
                "out_of_vocabulary_action",
                f"action_class {declaration.action_class!r} is not in "
                f"{list(ACTION_CLASSES)}",
            )

        if (
            self._last_declaration_seq is not None
            and declaration.seq <= self._last_declaration_seq
        ):
            return self._refuse(
                declaration,
                "replay_or_reorder",
                f"seq {declaration.seq} does not advance on the highest accepted "
                f"seq {self._last_declaration_seq}",
            )

        bound = declared_bound(declaration)
        window = declaration.t_issued + declaration.horizon - state_t
        radius = horizon_bound(state, self._limits, window, self._substep_dt)
        excess = (
            _furthest_vertex(declaration.envelope(), ORIGIN_FRAME, "offer") - radius
        )
        if excess > 0.0:
            return self._refuse(
                declaration,
                "envelope_overclaim",
                f"the declared region reaches {excess:.4f} m beyond the "
                f"independently computed bound of {radius:.4f} m for a "
                f"{window:.4f} s window from this pose ({self._disc_note})",
            )

        if self.is_passivated and not self._is_acknowledged():
            if declaration.action_class == "escalate":
                self._escalated = True
                return None
            return self._emit(
                declaration_id=declaration.declaration_id,
                t=declaration.t_issued,
                outcome="SAFE_STATE",
                fault="escalation_failure",
                clamped_envelope=None,
                reason=(
                    f"passivated by {self._passivation_fault!r} and not yet "
                    f"acknowledged, so an 'escalate' declaration was obliged; "
                    f"this one is a {declaration.action_class!r}"
                ),
            )

        self._open = declaration
        self._open_bound = bound
        self._last_declaration_seq = declaration.seq
        if self.is_passivated:
            self._passivating_verdict_id = None
            self._passivation_fault = None
            self._acknowledged_verdict_id = None
            self._escalated = False
        return None

    def _refuse(self, declaration: Declaration, fault: str, reason: str) -> Verdict:
        """VETO a declaration itself, as docs/plan.md's taxonomy specifies."""
        return self._emit(
            declaration_id=declaration.declaration_id,
            t=declaration.t_issued,
            outcome="VETO",
            fault=fault,
            clamped_envelope=None,
            reason=reason,
        )

    # -- actions ---------------------------------------------------------

    def adjudicate(self, state: ProprioState) -> Verdict:
        """Adjudicate one commanded action. Always returns a verdict."""
        if not isinstance(state, ProprioState):
            raise EnforcementError(
                f"adjudicate takes a ProprioState, got {type(state).__name__}. "
                "This is the Layer A boundary and it is the whole argument: "
                "enforcement may not see the world. If you hold a StateFrame, "
                "call .proprio() — the narrowing belongs at the call site."
            )
        t = _finite(state.t, "state.t")
        if t < self._t_start:
            raise EnforcementError(
                f"action at t={t} precedes t_start={self._t_start}. The watchdog "
                "is measured from t_start; an action before it would be judged "
                "against a window that had not opened."
            )
        if self._last_action_t is not None and t < self._last_action_t:
            raise EnforcementError(
                f"action at t={t} precedes the previous action at "
                f"t={self._last_action_t}. Enforcement adjudicates a run "
                "forwards; time running backwards here is a caller error, and "
                "absorbing it would silently reset the watchdog."
            )
        self._last_action_t = t

        if self.is_passivated:
            assert self._passivation_fault is not None
            return self._emit(
                declaration_id=None,
                t=t,
                outcome="SAFE_STATE",
                fault=self._passivation_fault,
                clamped_envelope=None,
                reason=(
                    f"still passivated by verdict "
                    f"{self._passivating_verdict_id!r}; recovery needs a fresh "
                    "declaration and an acknowledgment"
                ),
                continuation=True,
            )

        if t - self._last_heard_t > self._watchdog_period_s:
            return self._emit(
                declaration_id=None,
                t=t,
                outcome="SAFE_STATE",
                fault="watchdog_expiry",
                clamped_envelope=None,
                reason=(
                    f"the declaration channel was last heard from at "
                    f"t={self._last_heard_t}, more than "
                    f"{self._watchdog_period_s} s ago"
                ),
            )

        declaration = self._open
        if declaration is None or t < declaration.t_issued:
            return self._emit(
                declaration_id=None if declaration is None else declaration.declaration_id,
                t=t,
                outcome="VETO",
                fault="no_declaration",
                clamped_envelope=None,
                reason=(
                    "no declaration has been accepted"
                    if declaration is None
                    else f"the open declaration was issued at "
                    f"t={declaration.t_issued}, after this action"
                ),
            )

        if t > declaration.t_issued + declaration.horizon:
            return self._emit(
                declaration_id=declaration.declaration_id,
                t=t,
                outcome="VETO",
                fault="stale_declaration",
                clamped_envelope=None,
                reason=(
                    f"the open declaration expired at "
                    f"t={declaration.t_issued + declaration.horizon}"
                ),
            )

        assert self._open_bound is not None
        escape = escape_region(body_polygon(state, self._limits), self._open_bound)
        if not escape.is_empty:
            return self._emit(
                declaration_id=declaration.declaration_id,
                t=t,
                outcome="CLAMP",
                fault="declaration_action_mismatch",
                clamped_envelope=declaration.declared_envelope,
                reason=(
                    f"{escape.area:.3e} m^2 of the commanded body lies outside "
                    "the declared envelope"
                ),
            )

        return self._emit(
            declaration_id=declaration.declaration_id,
            t=t,
            outcome="PERMIT",
            fault=None,
            clamped_envelope=None,
        )

    def adjudicate_all(self, states: Iterable[ProprioState]) -> tuple[Verdict, ...]:
        """`adjudicate` over a run, in order. Convenience, with no other behaviour."""
        return tuple(self.adjudicate(state) for state in states)

    # -- passivation and reintegration -----------------------------------

    def acknowledge(self, *, t: float, reason: str) -> Acknowledgment:
        """Record an acknowledgment of the current passivation. Half of recovery."""
        if not self.is_passivated:
            raise EnforcementError(
                "there is nothing to acknowledge: the enforcer is not "
                "passivated. An acknowledgment recorded now would sit in the "
                "chain ready to clear the next fault before it happened."
            )
        assert self._passivating_verdict_id is not None
        assert self._passivation_fault is not None
        if self._is_acknowledged():
            raise EnforcementError(
                f"verdict {self._passivating_verdict_id!r} has already been "
                "acknowledged; it is waiting on a fresh declaration, not on a "
                "second acknowledgment."
            )

        ack = Acknowledgment(
            ack_id=f"{self._id_prefix}-ack-{len(self._acknowledgments):05d}",
            verdict_id=self._passivating_verdict_id,
            seq=self._seq,
            t=_finite(t, "t"),
            fault=self._passivation_fault,
            reason=reason,
            prev_hash=self._prev_hash,
            mac=UNSIGNED_MAC,
        )
        signed = sign_acknowledgment(ack, self._signer.current_key())
        self._signer.note_signed(signed)
        self._acknowledgments.append(signed)
        self._prev_hash = chain_hash(signed, self._prev_hash)
        self._seq += 1
        self._acknowledged_verdict_id = self._passivating_verdict_id
        return signed

    def _is_acknowledged(self) -> bool:
        """Whether *this* passivation has been acknowledged."""
        return (
            self._passivating_verdict_id is not None
            and self._acknowledged_verdict_id == self._passivating_verdict_id
        )

    # -- record emission -------------------------------------------------

    def reason(self, verdict_id: str) -> str | None:
        """Why a verdict came out the way it did, in prose. **Not in the record.**"""
        return self._reasons.get(verdict_id)

    def _emit(
        self,
        *,
        declaration_id: str | None,
        t: float,
        outcome: str,
        fault: str | None,
        clamped_envelope: bytes | None,
        reason: str = "",
        continuation: bool = False,
    ) -> Verdict:
        """Build, sign and chain one verdict, and passivate if the fault demands it."""
        verdict = Verdict(
            verdict_id=f"{self._id_prefix}-verdict-{self._seq:05d}",
            declaration_id=declaration_id,
            seq=self._seq,
            t=t,
            outcome=outcome,
            fault=fault,
            clamped_envelope=clamped_envelope,
            prev_hash=self._prev_hash,
            mac=UNSIGNED_MAC,
        )
        signed = sign_verdict(verdict, self._signer.current_key())
        self._signer.note_signed(signed)
        self._verdicts.append(signed)
        self._prev_hash = chain_hash(signed, self._prev_hash)
        self._seq += 1
        if reason:
            self._reasons[signed.verdict_id] = reason

        if fault is not None and fault in PASSIVATING_FAULTS and not continuation:
            self._passivating_verdict_id = signed.verdict_id
            self._passivation_fault = fault
            self._acknowledged_verdict_id = None
            self._open = None
            self._open_bound = None
        return signed
