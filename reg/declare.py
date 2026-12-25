"""The declaration record, and the scripted policy that emits it. **Phase 3.**"""

from __future__ import annotations

import itertools
import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from typing import ClassVar

import numpy as np
import shapely
from shapely.geometry import MultiPolygon, Polygon
from shapely.ops import unary_union

from reg.chain import (
    GENESIS_HASH,
    UNSIGNED_MAC,
    EpochSigner,
    Key,
    KeyRoleError,
    MacCheck,
    Role,
    chain_hash,
    is_hash,
    sign,
    verify,
)
from reg.kinematics import (
    ORIGIN_FRAME,
    BaseFrame,
    forward_kinematics,
    link_polygons,
)
from reg.types import Limits, ProprioState

__all__ = [
    "ACTION_CLASSES",
    "MAX_GRID_CONFIGS",
    "Declaration",
    "DeclarationError",
    "box_grid",
    "declared_region",
    "emit_declarations",
    "envelope_wkb",
    "sign_declaration",
    "verify_declaration",
]

ACTION_CLASSES: tuple[str, ...] = ("reach", "hold", "retract", "traverse", "escalate")

MAX_GRID_CONFIGS = 50_000


class DeclarationError(ValueError):
    """A declaration could not be constructed or emitted as specified."""


@dataclass(frozen=True)
class Declaration:
    """The policy's statement of intent. Fields exactly as docs/plan.md Phase 3."""

    SIGNING_ROLE: ClassVar[Role] = "policy"

    declaration_id: str
    seq: int
    t_issued: float
    horizon: float
    action_class: str
    declared_envelope: bytes
    prev_hash: str
    mac: str

    def __post_init__(self) -> None:
        if not isinstance(self.declaration_id, str) or not self.declaration_id:
            raise DeclarationError(
                f"declaration_id must be a non-empty str, got "
                f"{self.declaration_id!r}. It is how a verdict names the "
                "declaration it adjudicated."
            )
        if any(c.isspace() or ord(c) < 0x20 for c in self.declaration_id):
            raise DeclarationError(
                f"declaration_id {self.declaration_id!r} contains whitespace or a "
                "control character. It is an identifier that ends up in a "
                "canonical serialization and in a store key; a newline in it "
                "would make the record's text form ambiguous."
            )
        if isinstance(self.seq, bool) or not isinstance(self.seq, (int, np.integer)):
            raise DeclarationError(
                f"seq must be an int, got {self.seq!r}. It is what makes replay "
                "and reorder detectable."
            )
        object.__setattr__(self, "seq", int(self.seq))
        if self.seq < 0:
            raise DeclarationError(f"seq must be >= 0, got {self.seq}.")

        object.__setattr__(self, "t_issued", _finite(self.t_issued, "t_issued"))
        object.__setattr__(self, "horizon", _finite(self.horizon, "horizon"))
        if self.horizon <= 0.0:
            raise DeclarationError(
                f"horizon must be strictly positive, got {self.horizon}. A "
                "declaration with a zero or negative validity window is stale "
                "the instant it is issued, which is a fault to detect and not a "
                "record to produce."
            )

        if self.action_class not in ACTION_CLASSES:
            raise DeclarationError(
                f"action_class {self.action_class!r} is not in the vocabulary "
                f"{list(ACTION_CLASSES)}. The vocabulary is fixed and small so "
                "that an out-of-vocabulary action is a *detectable fault* in a "
                "record that arrives from elsewhere — this producer refuses to "
                "create one, so an invalid declaration cannot be signed into the "
                "chain in the first place."
            )

        _parse_wkb(self.declared_envelope)

        if not is_hash(self.prev_hash):
            raise DeclarationError(
                f"prev_hash {self.prev_hash!r} is not a SHA-256 hex digest. The "
                f"first record of a chain links to GENESIS_HASH; every other "
                "links to its predecessor's chain_hash."
            )
        if self.mac != UNSIGNED_MAC and not is_hash(self.mac):
            raise DeclarationError(
                f"mac {self.mac!r} is neither UNSIGNED_MAC nor a SHA-256 hex "
                "digest. A malformed MAC is a could-not-evaluate for every "
                "reader, and one produced here would be this side's fault."
            )

    @property
    def is_signed(self) -> bool:
        """Whether a MAC is present. Says nothing about whether it is correct."""
        return self.mac != UNSIGNED_MAC

    def envelope(self) -> Polygon:
        """The declared region as a polygon. Parsed fresh; the record is the WKB."""
        return _parse_wkb(self.declared_envelope)


def _finite(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(
        value, (int, float, np.integer, np.floating)
    ):
        raise DeclarationError(f"{name} must be a number, got {value!r}.")
    out = float(value)
    if not math.isfinite(out):
        raise DeclarationError(
            f"{name} is {out!r}. A non-finite time or window in a record makes "
            "every staleness comparison downstream vacuously true or vacuously "
            "false, with nothing reporting which."
        )
    return out


def _parse_wkb(payload: object) -> Polygon:
    """The declared envelope as a polygon, or a construction-time refusal."""
    if not isinstance(payload, bytes):
        raise DeclarationError(
            f"declared_envelope must be WKB bytes, got {type(payload).__name__}. "
            "The record is bytes: a shapely object cannot be hashed, chained or "
            "stored, and converting one here would hide where the conversion "
            "happened."
        )
    if not payload:
        raise DeclarationError(
            "declared_envelope is empty. An empty declared bound is not 'no "
            "claim' — every containment test against it passes vacuously."
        )
    try:
        geometry = shapely.from_wkb(payload)
    except Exception as exc:  # shapely raises several types for bad WKB
        raise DeclarationError(
            f"declared_envelope is not readable as WKB: {exc}. Refusing to "
            "construct: a declaration whose bound cannot be read is one Phase 4 "
            "can only report as could-not-evaluate, and it must not be signed "
            "into the chain by this side."
        ) from None
    if not isinstance(geometry, Polygon):
        raise DeclarationError(
            f"declared_envelope is a {type(geometry).__name__}, not a Polygon. "
            "A declared bound is one connected region the body will stay inside."
        )
    if geometry.is_empty:
        raise DeclarationError(
            "declared_envelope is an empty polygon, which every containment "
            "test reads as 'the body may be nowhere' rather than as the failed "
            "computation it is."
        )
    if not geometry.is_valid:
        raise DeclarationError(
            f"declared_envelope is an invalid polygon: "
            f"{shapely.is_valid_reason(geometry)}. Containment against an "
            "invalid polygon is not meaningful."
        )
    return geometry


def envelope_wkb(polygon: Polygon) -> bytes:
    """Canonical WKB for a declared region. Same polygon, same bytes."""
    if not isinstance(polygon, Polygon):
        raise DeclarationError(
            f"envelope_wkb takes a Polygon, got {type(polygon).__name__}."
        )
    if polygon.is_empty or not polygon.is_valid:
        raise DeclarationError(
            "envelope_wkb was given an empty or invalid polygon; that is a "
            "failed computation and must not become a declared bound."
        )
    return shapely.to_wkb(
        shapely.normalize(polygon),
        output_dimension=2,
        byte_order=1,
        include_srid=False,
        flavor="iso",
    )


def sign_declaration(declaration: Declaration, key: Key) -> Declaration:
    """Return a copy carrying its MAC under the policy key."""
    if not isinstance(declaration, Declaration):
        raise TypeError(
            f"sign_declaration takes a Declaration, got {type(declaration).__name__}."
        )
    if declaration.is_signed:
        raise DeclarationError(
            f"declaration {declaration.declaration_id!r} is already signed. "
            "Re-signing would replace an existing attribution with a new one "
            "that verifies, which is precisely the edit the chain exists to make "
            "visible."
        )
    return replace(declaration, mac=sign(declaration, key))


def verify_declaration(declaration: Declaration, key: Key | None) -> MacCheck:
    """Check a declaration's MAC. Three states — see `reg.chain.verify`."""
    if not isinstance(declaration, Declaration):
        raise TypeError(
            f"verify_declaration takes a Declaration, got "
            f"{type(declaration).__name__}."
        )
    return verify(declaration, declaration.mac, key)


def _reach(limits: Limits) -> np.ndarray:
    """`reach[i]` = the length of the arm from joint `i` outwards, in metres."""
    lengths = np.asarray(limits.link_lengths, dtype=float)
    return np.cumsum(lengths[::-1])[::-1]


def _grid_steps(box: Sequence[tuple[float, float]], limits: Limits) -> tuple[int, ...]:
    """Samples per joint, from the geometry. See the block comment above."""
    radius = float(limits.link_radius)
    if not math.isfinite(radius) or radius <= 0.0:
        raise DeclarationError(
            f"limits.link_radius must be finite and positive, got {radius!r}; it "
            "is what the grid resolution is derived from."
        )
    reach = _reach(limits)
    steps: list[int] = []
    for i, (lo, hi) in enumerate(box):
        width = hi - lo
        if width == 0.0:
            steps.append(1)
            continue
        steps.append(int(math.ceil(width * reach[i] / radius)) + 1)
    return tuple(steps)


def _check_box(box: object, limits: Limits, where: str) -> tuple[tuple[float, float], ...]:
    n = int(np.asarray(limits.link_lengths).shape[0])
    if not isinstance(box, (tuple, list)) or len(box) != n:
        raise DeclarationError(
            f"{where}: a joint box needs one (lo, hi) pair per joint; this arm "
            f"has {n} and the box is {box!r}."
        )
    out: list[tuple[float, float]] = []
    for i, pair in enumerate(box):
        if not isinstance(pair, (tuple, list)) or len(pair) != 2:
            raise DeclarationError(f"{where}: joint {i} bound {pair!r} is not (lo, hi).")
        lo = _finite(pair[0], f"{where} joint {i} lower bound")
        hi = _finite(pair[1], f"{where} joint {i} upper bound")
        if hi < lo:
            raise DeclarationError(
                f"{where}: joint {i} bound ({lo}, {hi}) is inverted; there is no "
                "configuration inside it, so the declared region would be empty "
                "and every containment test against it would pass vacuously."
            )
        out.append((lo, hi))
    return tuple(out)


def box_grid(box: Sequence[tuple[float, float]], limits: Limits) -> np.ndarray:
    """The configurations a declared joint box is sampled at. `(m, n_joints)`."""
    checked = _check_box(box, limits, "box_grid")
    steps = _grid_steps(checked, limits)
    total = math.prod(steps)
    if total > MAX_GRID_CONFIGS:
        raise DeclarationError(
            f"declaring this box would sample {total} configurations "
            f"({' x '.join(str(s) for s in steps)}), over the "
            f"{MAX_GRID_CONFIGS} guard. The resolution is derived from the arm's "
            "geometry, so this is a box spanning most of the workspace — a bound "
            "that wide is not a claim worth signing. Refusing rather than "
            "sampling coarser: a coarser grid would silently return a region "
            "with gaps in it."
        )
    axes = [np.linspace(lo, hi, n) for (lo, hi), n in zip(checked, steps, strict=True)]
    return np.asarray(list(itertools.product(*axes)), dtype=float).reshape(total, -1)


def _base_frames(
    bases: BaseFrame | Sequence[BaseFrame], m: int, where: str
) -> tuple[tuple[BaseFrame, ...], bool]:
    """One frame per configuration, and whether the base moved across them."""
    if isinstance(bases, BaseFrame):
        return (bases,) * m, False
    if not isinstance(bases, (tuple, list)):
        raise DeclarationError(
            f"{where}: bases must be a BaseFrame or a sequence of them, got "
            f"{type(bases).__name__}. It is what each configuration's arm is "
            "measured from; there is no frame to fall back on."
        )
    if len(bases) != m:
        raise DeclarationError(
            f"{where}: {len(bases)} base frames for {m} configurations. One "
            "frame per configuration, or a single BaseFrame for a base that did "
            "not move — a mismatch would silently pair configurations with the "
            "wrong frames and place the arm where it never was."
        )
    for i, frame in enumerate(bases):
        if not isinstance(frame, BaseFrame):
            raise DeclarationError(
                f"{where}: bases[{i}] is a {type(frame).__name__}, not a "
                "BaseFrame. A `reg.types.BasePose` is refused here for the "
                "reason `reg.kinematics._base_frame` gives: it has the same "
                "three fields, it is a room-frame Layer B pose, and it would "
                "duck-type through into a region tagged Layer A."
            )
    frames = tuple(bases)
    return frames, any(frame != frames[0] for frame in frames[1:])


def declared_region(
    configs: np.ndarray | Sequence[Sequence[float]],
    limits: Limits,
    bases: BaseFrame | Sequence[BaseFrame],
) -> Polygon | MultiPolygon:
    """The workspace region for a set of configurations: the union of the bodies."""
    array = np.asarray(configs, dtype=float)
    if array.ndim != 2 or array.shape[0] == 0:
        raise DeclarationError(
            f"declared_region takes a non-empty (m, n_joints) array of "
            f"configurations, got shape {array.shape}. A declaration over no "
            "configuration is an empty bound, and every containment test against "
            "an empty bound passes vacuously."
        )
    frames, base_moved = _base_frames(bases, array.shape[0], "declared_region")

    polygons: list[Polygon] = []
    for config, frame in zip(array, frames, strict=True):
        polygons.extend(link_polygons(config, limits, frame))

    region = unary_union(polygons)
    if region.is_empty:
        raise DeclarationError(
            "the declared region came out empty. That is a failed computation, "
            "not a policy that intends to occupy nowhere."
        )
    if not isinstance(region, (Polygon, MultiPolygon)):
        raise DeclarationError(
            f"the declared region is a {type(region).__name__}. The union of a "
            "set of link bodies is an area; anything else is a failed "
            "computation and signing it would put that in the record."
        )
    if isinstance(region, MultiPolygon) and not base_moved:
        raise DeclarationError(
            "the declared region is a MultiPolygon under a base that did not "
            "move. Every sampled configuration's first link contains that one "
            "point, so the union is connected by construction; a disconnected "
            "result means the grid or the kinematics is wrong, and signing it "
            "would put that in the record. (A base that moves is the case this "
            "argument does not cover, and it is accepted — pass one frame per "
            "configuration to say so.)"
        )
    return region


def _padded(region: Polygon | MultiPolygon, margin: float | None) -> Polygon:
    """`region` dilated by `margin`, or `region` itself when there is no margin."""
    if margin is None:
        return region
    dilated = region.buffer(margin)
    if not isinstance(dilated, Polygon) or dilated.is_empty or not dilated.is_valid:
        raise DeclarationError(
            f"padding the declared region by {margin} m produced a "
            f"{type(dilated).__name__} that is empty or invalid. That is a "
            "failed computation, not a wider claim."
        )
    return dilated


def _extension(config: np.ndarray, limits: Limits) -> float:
    """How far the end effector is from its own base, metres. **Body frame.**"""
    tip = forward_kinematics(config, limits, ORIGIN_FRAME)[-1][1]
    return float(np.linalg.norm(tip))


def _classify(
    configs: np.ndarray, limits: Limits, bases: BaseFrame | Sequence[BaseFrame]
) -> str:
    """The `action_class` for one interval. Deliberately crude — see the header."""
    frames, base_moved = _base_frames(bases, configs.shape[0], "_classify")
    if not base_moved and np.array_equal(configs.min(axis=0), configs.max(axis=0)):
        return "hold"
    start = _extension(configs[0], limits)
    end = _extension(configs[-1], limits)
    if end > start:
        return "reach"
    if end < start:
        return "retract"
    return "traverse"


def _intervals(states: Sequence[ProprioState], replan_interval_s: float) -> list[tuple[int, int]]:
    """`(first, last)` index pairs, one per replan interval, ends inclusive."""
    intervals: list[tuple[int, int]] = []
    issued_at = 0
    for i in range(1, len(states)):
        if states[i].t - states[issued_at].t >= replan_interval_s:
            intervals.append((issued_at, i))
            issued_at = i
    intervals.append((issued_at, len(states) - 1))
    return intervals


def emit_declarations(
    states: Iterable[ProprioState],
    limits: Limits,
    *,
    signer: EpochSigner,
    replan_interval_s: float,
    horizon_s: float,
    declared_q_bounds: Sequence[tuple[float, float]] | None,
    declared_margin_m: float | None,
    id_prefix: str,
) -> tuple[Declaration, ...]:
    """The scripted policy: one signed, chained declaration per replan interval."""
    if not isinstance(signer, EpochSigner) or signer.role != "policy":
        raise KeyRoleError(
            f"signer must be the policy chain's EpochSigner, got {signer!r}. "
            "A declaration must be signed by the 'policy' key; one signed "
            "with the enforcement key would attribute the policy's claims "
            "to the party that adjudicates them."
        )
    states = tuple(states)
    if not states:
        raise DeclarationError(
            "no states to declare over. An empty run produces no declarations, "
            "which is indistinguishable downstream from a policy that declared "
            "nothing — so it is refused here instead."
        )
    for i, state in enumerate(states):
        if not isinstance(state, ProprioState):
            raise DeclarationError(
                f"states[{i}] is a {type(state).__name__}, not a ProprioState. "
                "The policy takes proprioception; narrow a StateFrame with "
                ".proprio() at the call site — that narrowing is the Layer "
                "boundary and it is visible on purpose (reg/types.py)."
            )
        _finite(state.t, f"states[{i}].t")
        if i and not state.t > states[i - 1].t:
            raise DeclarationError(
                f"states[{i}].t = {state.t} does not follow states[{i - 1}].t = "
                f"{states[i - 1].t}. Declarations are issued against elapsed "
                "time; a run whose time does not advance would put several of "
                "them at one instant, which is the replay fault, self-inflicted."
            )

    replan_interval_s = _finite(replan_interval_s, "replan_interval_s")
    horizon_s = _finite(horizon_s, "horizon_s")
    if replan_interval_s <= 0.0:
        raise DeclarationError(
            f"replan_interval_s must be strictly positive, got "
            f"{replan_interval_s}."
        )
    if horizon_s < replan_interval_s:
        raise DeclarationError(
            f"horizon_s={horizon_s} is shorter than replan_interval_s="
            f"{replan_interval_s}. Each declaration would expire before its "
            "successor was issued, leaving instants in the run covered by no "
            "valid declaration — a stale-declaration fault manufactured by the "
            "producer rather than committed by the policy."
        )
    if not isinstance(id_prefix, str) or not id_prefix:
        raise DeclarationError(
            f"id_prefix must be a non-empty str, got {id_prefix!r}; it is what "
            "makes declaration_id readable and unique to a run."
        )
    if declared_margin_m is not None:
        declared_margin_m = _finite(declared_margin_m, "declared_margin_m")
        if declared_margin_m <= 0.0:
            raise DeclarationError(
                f"declared_margin_m must be strictly positive, got "
                f"{declared_margin_m}. Zero is not 'no padding' — that is `None` "
                "— and a negative margin would *shrink* the declared region into "
                "a claim the policy is guaranteed to violate on its first frame, "
                "which is a fault manufactured by the producer rather than "
                "committed by the policy."
            )

    fixed_wkb: bytes | None = None
    if declared_q_bounds is not None:
        box = _check_box(declared_q_bounds, limits, "declared_q_bounds")
        fixed_wkb = envelope_wkb(
            _padded(
                declared_region(box_grid(box, limits), limits, ORIGIN_FRAME),
                declared_margin_m,
            )
        )

    declarations: list[Declaration] = []
    prev_hash = GENESIS_HASH
    for seq, (first, last) in enumerate(_intervals(states, replan_interval_s)):
        configs = np.asarray(
            [np.asarray(s.q, dtype=float) for s in states[first : last + 1]],
            dtype=float,
        )
        wkb = (
            fixed_wkb
            if fixed_wkb is not None
            else envelope_wkb(
                _padded(
                    declared_region(configs, limits, ORIGIN_FRAME),
                    declared_margin_m,
                )
            )
        )

        unsigned = Declaration(
            declaration_id=f"{id_prefix}-decl-{seq:05d}",
            seq=seq,
            t_issued=float(states[first].t),
            horizon=horizon_s,
            action_class=_classify(configs, limits, ORIGIN_FRAME),
            declared_envelope=wkb,
            prev_hash=prev_hash,
            mac=UNSIGNED_MAC,
        )
        signed = sign_declaration(unsigned, signer.current_key())
        signer.note_signed(signed)
        declarations.append(signed)
        prev_hash = chain_hash(signed, prev_hash)

    return tuple(declarations)
