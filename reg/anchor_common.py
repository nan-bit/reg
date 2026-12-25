"""Shared result types and receipt reader for epoch-head anchor verifiers."""

from __future__ import annotations

import dataclasses
import sqlite3
from enum import Enum

__all__ = [
    "AnchorCheck",
    "AnchorState",
    "EpochAnchor",
    "aggregate_findings",
    "anchor_receipts",
    "load_epoch_heads",
]


class AnchorState(Enum):
    """Three-valued outcome of an anchor verification check."""

    VALID = "VALID"
    INVALID = "INVALID"
    COULD_NOT_EVALUATE = "COULD-NOT-EVALUATE"


@dataclasses.dataclass(frozen=True)
class EpochAnchor:
    """Verification outcome for a single epoch head."""

    chain: str
    epoch: int
    state: AnchorState
    reason: str


@dataclasses.dataclass(frozen=True)
class AnchorCheck:
    """Aggregate result of `verify_anchors`. Refuses boolean conversion."""

    state: AnchorState
    reason: str
    epochs: tuple[EpochAnchor, ...] = ()
    scheme: str = ""

    def __bool__(self) -> bool:  # pragma: no cover - exercised via pytest.raises
        raise TypeError(
            "an AnchorCheck has three states and cannot be used as a bool. "
            f"This one is {self.state.value}: {self.reason}. Compare .state "
            "against AnchorState.VALID / INVALID / COULD_NOT_EVALUATE."
        )

    def describe(self) -> str:
        prefix = f"{self.state.value} [{self.scheme}]" if self.scheme else self.state.value
        return f"{prefix}: {self.reason}"


def anchor_receipts(
    conn: sqlite3.Connection, *, scheme: str
) -> list[tuple[str, int, bytes]]:
    """Return `(chain, epoch, receipt)` rows stored under `scheme`."""
    try:
        rows = conn.execute(
            "SELECT chain, epoch, receipt FROM anchor_receipts "
            "WHERE scheme = ? ORDER BY chain, epoch",
            (scheme,),
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    return [(str(r["chain"]), int(r["epoch"]), bytes(r["receipt"])) for r in rows]


def load_epoch_heads(
    conn: sqlite3.Connection,
) -> list[tuple[str, int, bytes]] | None:
    """Return `(chain, epoch, head)` rows from `epoch_heads`, or `None` if absent."""
    try:
        rows = conn.execute(
            "SELECT chain, epoch, head FROM epoch_heads ORDER BY chain, epoch"
        ).fetchall()
    except sqlite3.OperationalError:
        return None
    return [(str(r["chain"]), int(r["epoch"]), bytes(r["head"])) for r in rows]


def aggregate_findings(
    findings: list[EpochAnchor], *, scheme: str, valid_reason: str
) -> AnchorCheck:
    """Collapse per-epoch findings into one three-valued `AnchorCheck`."""
    invalid = [f for f in findings if f.state is AnchorState.INVALID]
    unknown = [f for f in findings if f.state is AnchorState.COULD_NOT_EVALUATE]
    if invalid:
        return AnchorCheck(
            AnchorState.INVALID,
            "; ".join(f.reason for f in invalid),
            tuple(findings),
            scheme=scheme,
        )
    if unknown:
        return AnchorCheck(
            AnchorState.COULD_NOT_EVALUATE,
            "; ".join(f.reason for f in unknown),
            tuple(findings),
            scheme=scheme,
        )
    return AnchorCheck(
        AnchorState.VALID,
        valid_reason,
        tuple(findings),
        scheme=scheme,
    )
