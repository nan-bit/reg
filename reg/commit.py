"""External commitment to the chain heads. **Layer A** — part of the record."""

from __future__ import annotations

import dataclasses
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
from enum import Enum
from pathlib import Path
from typing import Sequence

from reg import chain, store
from reg.stream import ENCODING

__all__ = [
    "COMMITMENT_NONE",
    "COMMITMENT_STATEMENT",
    "META_COMMITMENT",
    "META_COMMITMENT_DECLARATION_HEAD",
    "META_COMMITMENT_SIGNATURE",
    "META_COMMITMENT_STATEMENT",
    "META_COMMITMENT_VERDICT_HEAD",
    "META_COMMITMENT_WITNESS",
    "REKOR_COMMITMENT_STATEMENT",
    "REKOR_SCHEME",
    "SCHEMES",
    "TSA_COMMITMENT_STATEMENT",
    "TSA_SCHEME",
    "WITNESS_KEY_BYTES",
    "WITNESS_SCHEME",
    "ChainHeads",
    "Commitment",
    "CommitmentCheck",
    "CommitmentError",
    "CommitmentState",
    "Witness",
    "WitnessCommitter",
    "chain_heads",
    "check_witness_is_independent",
    "commitment_bytes",
    "commitment_statement",
    "generate_witness",
    "load_witness",
    "verify_commitment",
    "write_witness",
]

META_COMMITMENT = "commitment"

COMMITMENT_NONE = "none"

WITNESS_SCHEME = "witness-hmac-sha256-v1"

TSA_SCHEME = "rfc3161-sha256-v1"

REKOR_SCHEME = "rekor-v2-inclusion-v1"

SCHEMES: tuple[str, ...] = (WITNESS_SCHEME, TSA_SCHEME, REKOR_SCHEME)

META_COMMITMENT_WITNESS = "commitment_witness_id"
META_COMMITMENT_DECLARATION_HEAD = "commitment_declaration_head"
META_COMMITMENT_VERDICT_HEAD = "commitment_verdict_head"
META_COMMITMENT_SIGNATURE = "commitment_signature"
META_COMMITMENT_STATEMENT = "commitment_statement"

COMMITMENT_STATEMENT = (
    "The two chain heads were signed at artifact close by a second on-site "
    "keyholder whose key did not sign any record in this file. That proves a "
    "second party at the same site saw these heads. It is NOT a third-party "
    "timestamp: it does not prove the heads existed by any given instant to "
    "anyone with no relationship to the operator. An RFC 3161 token or a "
    "transparency-log inclusion proof would; both need a network call at "
    "artifact close, and this artifact is required to be checkable years later "
    "with no service still running and no call to anyone."
)

TSA_COMMITMENT_STATEMENT = (
    "The epoch heads were timestamped at artifact close by {witness_id}, an "
    "RFC 3161 Time Stamp Authority with no relationship to the operator. Each "
    "token asserts its epoch head existed by the token's instant, which no "
    "party at the operator's site can backdate. This IS a third-party "
    "timestamp. What it does not do: it says nothing about the records' "
    "content — only 32-byte heads left the boundary — and the tokens check "
    "against the TSA's trust roots, which this artifact does not carry. "
    "Without them the tokens are unread, not valid."
)


REKOR_COMMITMENT_STATEMENT = (
    "The epoch heads were published to {witness_id}, a Rekor v2 transparency "
    "log, at artifact close. Each inclusion proof asserts its epoch head is in "
    "the log's Merkle tree under a checkpoint the log signed, which no party "
    "at the operator's site can backdate or rewrite without forking the log. "
    "This IS third-party witnessing, of publication rather than of an instant. "
    "What it does not do: it says nothing about the records' content — only "
    "32-byte heads left the boundary — and the proofs check against the log's "
    "public key pinned in each receipt. A verifier that does not trust this "
    "file's word for that key compares it against the published TUF trusted "
    "root."
)


def commitment_statement(scheme: str, witness_id: str) -> str:
    """The in-artifact sentence for `scheme`, naming who committed."""
    if scheme == WITNESS_SCHEME:
        return COMMITMENT_STATEMENT
    if scheme == TSA_SCHEME:
        if not isinstance(witness_id, str) or not witness_id.strip():
            raise CommitmentError(
                f"a {TSA_SCHEME} statement needs the TSA's name, got "
                f"{witness_id!r}."
            )
        return TSA_COMMITMENT_STATEMENT.format(witness_id=witness_id)
    if scheme == REKOR_SCHEME:
        if not isinstance(witness_id, str) or not witness_id.strip():
            raise CommitmentError(
                f"a {REKOR_SCHEME} statement needs the log's name, got "
                f"{witness_id!r}."
            )
        return REKOR_COMMITMENT_STATEMENT.format(witness_id=witness_id)
    raise CommitmentError(
        f"scheme {scheme!r} is not one this version implements; the schemes "
        f"are {list(SCHEMES)}."
    )

WITNESS_KEY_BYTES = chain.KEY_BYTES

_COMMITMENT_DOMAIN = b"reg-commitment-v1\x00"

_FIELD_SEP = b"\x1f"
_RECORD_SEP = b"\x1e"


class CommitmentError(ValueError):
    """A commitment that will not be made, or a witness file that is not one."""


@dataclasses.dataclass(frozen=True)
class ChainHeads:
    """The final chain hash of each of the two chains."""

    declaration_head: str
    verdict_head: str

    def __post_init__(self) -> None:
        for name in ("declaration_head", "verdict_head"):
            value = getattr(self, name)
            if not chain.is_hash(value):
                raise CommitmentError(
                    f"{name}={value!r} is not {chain.HASH_HEX_LEN} lowercase hex "
                    "characters. A commitment to something that is not a chain "
                    "head commits to nothing, and it would verify."
                )


def chain_heads(conn: sqlite3.Connection) -> ChainHeads:
    """The two chain heads of an artifact, recomputed from its own records."""
    heads: dict[str, str] = {}
    for spec in chain.CHAINS:
        try:
            records = chain.read_chain_records(conn, spec)
        except (store.StoreError, ValueError, sqlite3.DatabaseError) as exc:
            raise CommitmentError(
                f"the {spec.role} chain could not be read, so this artifact has "
                f"no computable {spec.kind} head: {exc}"
            ) from None
        try:
            head = chain.chain_head(records)
        except chain.CanonicalizationError as exc:
            raise CommitmentError(
                f"a stored {spec.kind} could not be hashed, so the "
                f"{spec.role} chain has no computable head: {exc}"
            ) from None
        heads[spec.role] = head
    return ChainHeads(
        declaration_head=heads["policy"], verdict_head=heads["enforcement"]
    )


def commitment_bytes(scheme: str, witness_id: str, heads: ChainHeads) -> bytes:
    """The preimage a commitment signature is taken over."""
    if not isinstance(scheme, str) or not scheme:
        raise CommitmentError(f"scheme must be a non-empty str, got {scheme!r}.")
    if not isinstance(witness_id, str) or not witness_id.strip():
        raise CommitmentError(
            f"witness_id={witness_id!r}. A commitment nobody can attribute to a "
            "witness attributes it to nobody."
        )
    if not isinstance(heads, ChainHeads):
        raise CommitmentError(
            f"heads must be a ChainHeads, got {type(heads).__name__}."
        )
    parts = [_COMMITMENT_DOMAIN]
    for name, value in (
        ("scheme", scheme),
        ("witness_id", witness_id),
        ("declaration_head", heads.declaration_head),
        ("verdict_head", heads.verdict_head),
    ):
        payload = value.encode(ENCODING)
        parts.append(
            b"".join(
                (
                    name.encode(ENCODING),
                    _FIELD_SEP,
                    str(len(payload)).encode("ascii"),
                    _FIELD_SEP,
                    payload,
                    _RECORD_SEP,
                )
            )
        )
    return b"".join(parts)


@dataclasses.dataclass(frozen=True)
class Commitment:
    """What a `Committer` returns: the heads, who committed to them, and how."""

    scheme: str
    witness_id: str
    heads: ChainHeads
    token: str

    def __post_init__(self) -> None:
        if self.scheme not in SCHEMES:
            raise CommitmentError(
                f"scheme {self.scheme!r} is not one this version implements; "
                f"the schemes are {list(SCHEMES)}. A commitment recorded under a "
                "name no reader knows is one every reader reports as unchecked."
            )
        if not isinstance(self.token, str) or not self.token.strip():
            raise CommitmentError(
                f"a {self.scheme} commitment was made with token={self.token!r}. "
                "An empty proof is not a commitment, and it would be written "
                "into the artifact beside a scheme name that says there is one."
            )


@dataclasses.dataclass(frozen=True)
class Witness:
    """The second on-site keyholder: who they are, and their key."""

    witness_id: str
    material: bytes

    def __post_init__(self) -> None:
        if not isinstance(self.witness_id, str) or not self.witness_id.strip():
            raise CommitmentError(
                f"witness_id={self.witness_id!r}. The whole content of this "
                "scheme is *which second party* signed the heads, so a witness "
                "with no name commits nothing anybody can check."
            )
        if not isinstance(self.material, bytes):
            raise CommitmentError(
                f"witness key material is a {type(self.material).__name__}, not "
                "bytes."
            )
        if len(self.material) != WITNESS_KEY_BYTES:
            raise CommitmentError(
                f"witness key material is {len(self.material)} bytes; this "
                f"project's keys are exactly {WITNESS_KEY_BYTES}. Short material "
                "is refused rather than stretched — a stretched key is "
                "indistinguishable downstream from a strong one."
            )

    def __repr__(self) -> str:
        return (
            f"Witness(witness_id={self.witness_id!r}, "
            f"material=<{WITNESS_KEY_BYTES} bytes, redacted>)"
        )


def generate_witness(witness_id: str) -> Witness:
    """A fresh witness key from OS entropy. **Deliberately not seeded.**"""
    return Witness(
        witness_id=witness_id, material=secrets.token_bytes(WITNESS_KEY_BYTES)
    )


def load_witness(path: str | os.PathLike[str]) -> Witness:
    """Read a witness file: `{"witness_id": ..., "key": <64 hex chars>}`."""
    path = Path(path)
    try:
        raw = path.read_text(encoding=ENCODING)
    except OSError as exc:
        raise CommitmentError(f"{path}: witness file could not be read: {exc}") from None
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise CommitmentError(f"{path}: witness file is not valid JSON: {exc}") from None
    if not isinstance(payload, dict):
        raise CommitmentError(
            f"{path}: a witness file is a JSON object with 'witness_id' and "
            f"'key', got a {type(payload).__name__}."
        )
    expected = {"witness_id", "key"}
    unknown = sorted(set(payload) - expected)
    if unknown:
        raise CommitmentError(
            f"{path}: witness file carries unknown field(s) {unknown}; it holds "
            f"exactly {sorted(expected)}. Refusing rather than ignoring them — "
            "an extra field is either a typo that leaves a real one missing or a "
            "value nothing will ever read."
        )
    missing = sorted(expected - set(payload))
    if missing:
        raise CommitmentError(f"{path}: witness file is missing {missing}.")
    key = payload["key"]
    if not isinstance(key, str):
        raise CommitmentError(
            f"{path}: witness key is a {type(key).__name__}, not a hex string."
        )
    if len(key) != 2 * WITNESS_KEY_BYTES:
        raise CommitmentError(
            f"{path}: witness key is {len(key)} hex characters, expected "
            f"{2 * WITNESS_KEY_BYTES} ({WITNESS_KEY_BYTES} bytes)."
        )
    try:
        material = bytes.fromhex(key)
    except ValueError:
        raise CommitmentError(f"{path}: witness key is not hexadecimal.") from None
    return Witness(witness_id=str(payload["witness_id"]), material=material)


def write_witness(witness: Witness, path: str | os.PathLike[str]) -> Path:
    """Write a witness file with owner-only permissions. Returns the path."""
    if not isinstance(witness, Witness):
        raise CommitmentError(
            f"write_witness takes a Witness, got {type(witness).__name__}."
        )
    path = Path(path)
    text = (
        json.dumps(
            {"witness_id": witness.witness_id, "key": witness.material.hex()},
            indent=2,
            sort_keys=False,
        )
        + "\n"
    )
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding=ENCODING) as handle:
        handle.write(text)
    return path


def check_witness_is_independent(witness: Witness, keyring: chain.Keyring) -> None:
    """Refuse a witness whose key is one of the keys that signed the records."""
    if not isinstance(witness, Witness):
        raise CommitmentError(
            f"check_witness_is_independent takes a Witness, got "
            f"{type(witness).__name__}."
        )
    if not isinstance(keyring, chain.Keyring):
        raise CommitmentError(
            f"check_witness_is_independent takes a Keyring, got "
            f"{type(keyring).__name__}."
        )
    for role in chain.ROLES:
        if hmac.compare_digest(witness.material, keyring.key(role).material):
            raise CommitmentError(
                f"the witness key is the {role!r} record-signing key. A witness "
                "is a *second* party: signing the heads with the key that signed "
                "the records is the author witnessing themself, and the "
                "signature it produces verifies exactly as a real one does. "
                "Refusing here rather than recording it, because nothing "
                "downstream can tell the two apart."
            )


@dataclasses.dataclass(frozen=True)
class WitnessCommitter:
    """The shipped `Committer`: HMAC-SHA256 over both heads, under a witness key."""

    witness: Witness

    scheme: str = WITNESS_SCHEME

    def __post_init__(self) -> None:
        if not isinstance(self.witness, Witness):
            raise CommitmentError(
                f"WitnessCommitter takes a Witness, got "
                f"{type(self.witness).__name__}."
            )
        if self.scheme != WITNESS_SCHEME:
            raise CommitmentError(
                f"a WitnessCommitter is {WITNESS_SCHEME!r}, not {self.scheme!r}. "
                "A different scheme is a different adapter, not this one with a "
                "different label on it."
            )

    def __call__(self, heads: ChainHeads) -> Commitment:
        token = hmac.new(
            self.witness.material,
            commitment_bytes(self.scheme, self.witness.witness_id, heads),
            hashlib.sha256,
        ).hexdigest()
        return Commitment(
            scheme=self.scheme,
            witness_id=self.witness.witness_id,
            heads=heads,
            token=token,
        )


class CommitmentState(Enum):
    """The three outcomes of a commitment check. No fourth, and no bool."""

    VALID = "VALID"
    INVALID = "INVALID"
    COULD_NOT_EVALUATE = "COULD-NOT-EVALUATE"


@dataclasses.dataclass(frozen=True)
class CommitmentCheck:
    """The result of `verify_commitment`: a state, the reason, and the heads."""

    state: CommitmentState
    reason: str
    scheme: str | None = None
    witness_id: str | None = None
    recorded: ChainHeads | None = None
    computed: ChainHeads | None = None

    def __bool__(self) -> bool:  # pragma: no cover - exercised via pytest.raises
        raise TypeError(
            "a CommitmentCheck has three states and cannot be used as a bool. "
            f"This one is {self.state.value}: {self.reason}. Compare .state "
            "against CommitmentState.VALID / INVALID / COULD_NOT_EVALUATE — and "
            "handle COULD_NOT_EVALUATE explicitly, because an uncommitted "
            "artifact is not a committed one."
        )

    def describe(self) -> str:
        """One line: the verdict, the scheme, and why."""
        scheme = "none" if self.scheme is None else self.scheme
        return f"{self.state.value} [{scheme}]: {self.reason}"


def _recorded_heads(conn: sqlite3.Connection) -> ChainHeads | None:
    declared = store.get_meta(conn, META_COMMITMENT_DECLARATION_HEAD)
    verdict = store.get_meta(conn, META_COMMITMENT_VERDICT_HEAD)
    if declared is None or verdict is None:
        return None
    try:
        return ChainHeads(declaration_head=declared, verdict_head=verdict)
    except CommitmentError:
        return None


def _scheme_meta(
    conn: sqlite3.Connection, scheme: str, schemes: list[str], key: str
) -> str | None:
    """One scheme's meta value: the per-scheme key, with a legacy fallback."""
    suffixed = store.get_meta(conn, f"{key}:{scheme}")
    if suffixed is not None:
        return suffixed
    if len(schemes) == 1:
        return store.get_meta(conn, key)
    return None


def _verify_witness_scheme(
    conn: sqlite3.Connection,
    scheme: str,
    schemes: list[str],
    witness: Witness | None,
    recorded: ChainHeads,
    computed: ChainHeads,
) -> CommitmentCheck:
    """The on-site witness scheme's token check, per scheme."""
    witness_id = _scheme_meta(conn, scheme, schemes, META_COMMITMENT_WITNESS)
    token = _scheme_meta(conn, scheme, schemes, META_COMMITMENT_SIGNATURE)
    if witness_id is None or token is None:
        return CommitmentCheck(
            CommitmentState.COULD_NOT_EVALUATE,
            f"meta[{META_COMMITMENT!r}] says {scheme!r} but the commitment is "
            "incomplete: the witness id or the signature is missing or "
            "malformed. A partial commitment is checked against nothing, and "
            "it must not read as an absent one either.",
            scheme=scheme,
            witness_id=witness_id,
            recorded=recorded,
        )
    if witness is None:
        return CommitmentCheck(
            CommitmentState.COULD_NOT_EVALUATE,
            f"the committed heads match this artifact's records, but no witness "
            f"key was offered for {witness_id!r}, so the signature over them was "
            "not checked. The heads could have been rewritten to match a "
            "re-issued chain; only the witness key rules that out.",
            scheme=scheme,
            witness_id=witness_id,
            recorded=recorded,
            computed=computed,
        )
    if witness.witness_id != witness_id:
        return CommitmentCheck(
            CommitmentState.COULD_NOT_EVALUATE,
            f"this artifact was committed by witness {witness_id!r} and the "
            f"witness offered is {witness.witness_id!r}, so there is no key here "
            "for the signature on it. Not a finding about the artifact: a "
            "verifier holding the wrong witness has learned nothing.",
            scheme=scheme,
            witness_id=witness_id,
            recorded=recorded,
            computed=computed,
        )
    expected = hmac.new(
        witness.material,
        commitment_bytes(scheme, witness_id, recorded),
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(expected, str(token)):
        return CommitmentCheck(
            CommitmentState.INVALID,
            f"the commitment signature does not verify under witness "
            f"{witness_id!r}. The heads, the signature or the key is not the one "
            "that was committed.",
            scheme=scheme,
            witness_id=witness_id,
            recorded=recorded,
            computed=computed,
        )
    return CommitmentCheck(
        CommitmentState.VALID,
        f"the chain heads match this artifact's records and are signed by "
        f"witness {witness_id!r}. A second on-site party saw these heads; this "
        "is not a third-party timestamp.",
        scheme=scheme,
        witness_id=witness_id,
        recorded=recorded,
        computed=computed,
    )


def _verify_anchor_scheme(
    conn: sqlite3.Connection,
    scheme: str,
    schemes: list[str],
    recorded: ChainHeads,
    computed: ChainHeads,
    *,
    tsa_roots: Sequence[bytes] | None,
) -> CommitmentCheck:
    """A third-party anchor scheme's check, per scheme."""
    witness_id = _scheme_meta(conn, scheme, schemes, META_COMMITMENT_WITNESS)
    token = _scheme_meta(conn, scheme, schemes, META_COMMITMENT_SIGNATURE)
    if witness_id is None or token is None:
        return CommitmentCheck(
            CommitmentState.COULD_NOT_EVALUATE,
            f"meta[{META_COMMITMENT!r}] says {scheme!r} but the commitment is "
            "incomplete: the witness id or the signature is missing or "
            "malformed. A partial commitment is checked against nothing, and "
            "it must not read as an absent one either.",
            scheme=scheme,
            witness_id=witness_id,
            recorded=recorded,
        )
    if scheme == TSA_SCHEME:
        from reg import anchor_tsa

        try:
            anchors = anchor_tsa.verify_anchors(conn, tuple(tsa_roots or ()))
        except anchor_tsa.AnchorError as exc:
            return CommitmentCheck(
                CommitmentState.COULD_NOT_EVALUATE,
                f"the TSA anchors could not be checked: {exc}",
                scheme=scheme,
                witness_id=witness_id,
                recorded=recorded,
                computed=computed,
            )
        state = {
            anchor_tsa.AnchorState.VALID: CommitmentState.VALID,
            anchor_tsa.AnchorState.INVALID: CommitmentState.INVALID,
            anchor_tsa.AnchorState.COULD_NOT_EVALUATE: (
                CommitmentState.COULD_NOT_EVALUATE
            ),
        }[anchors.state]
        return CommitmentCheck(
            state,
            f"TSA {witness_id!r}: {anchors.reason}",
            scheme=scheme,
            witness_id=witness_id,
            recorded=recorded,
            computed=computed,
        )
    # REKOR_SCHEME: the only other anchor scheme this version implements.
    from reg import anchor_rekor

    try:
        anchors = anchor_rekor.verify_anchors(conn)
    except anchor_rekor.RekorError as exc:
        return CommitmentCheck(
            CommitmentState.COULD_NOT_EVALUATE,
            f"the Rekor anchors could not be checked: {exc}",
            scheme=scheme,
            witness_id=witness_id,
            recorded=recorded,
            computed=computed,
        )
    state = {
        anchor_rekor.AnchorState.VALID: CommitmentState.VALID,
        anchor_rekor.AnchorState.INVALID: CommitmentState.INVALID,
        anchor_rekor.AnchorState.COULD_NOT_EVALUATE: (
            CommitmentState.COULD_NOT_EVALUATE
        ),
    }[anchors.state]
    return CommitmentCheck(
        state,
        f"Rekor {witness_id!r}: {anchors.reason}",
        scheme=scheme,
        witness_id=witness_id,
        recorded=recorded,
        computed=computed,
    )


def verify_commitment(
    conn: sqlite3.Connection,
    witness: Witness | None,
    *,
    tsa_roots: Sequence[bytes] | None = None,
) -> CommitmentCheck:
    """Check an artifact's commitment against the records it actually holds."""
    field = store.get_meta(conn, META_COMMITMENT)
    if field is None:
        return CommitmentCheck(
            CommitmentState.COULD_NOT_EVALUATE,
            "this artifact does not state whether its chain heads were "
            f"committed to anything: it has no meta[{META_COMMITMENT!r}] at all, "
            "so it was written before the commitment interface existed. That is "
            "not the same fact as a build that was given no supplier, which "
            f"records {COMMITMENT_NONE!r} in so many words.",
        )
    if field == COMMITMENT_NONE:
        return CommitmentCheck(
            CommitmentState.COULD_NOT_EVALUATE,
            "this artifact was closed with no commitment supplier, and says so. "
            "Its chain deters editing and does not deter re-issuance: the party "
            "that signed the records could have produced the whole history "
            "offline, and nothing in the file bears on that.",
            scheme=COMMITMENT_NONE,
        )
    schemes = field.split(",")
    unknown = [s for s in schemes if s not in SCHEMES]
    if unknown:
        return CommitmentCheck(
            CommitmentState.COULD_NOT_EVALUATE,
            f"this artifact is committed under scheme(s) {unknown!r}, which this "
            f"version does not implement; it knows {list(SCHEMES)}. Reporting "
            "unchecked rather than uncommitted — the commitment may be perfectly "
            "good and this reader cannot tell.",
            scheme=field,
        )

    recorded = _recorded_heads(conn)
    if recorded is None:
        return CommitmentCheck(
            CommitmentState.COULD_NOT_EVALUATE,
            f"meta[{META_COMMITMENT!r}] says {field!r} but the commitment is "
            "incomplete: one of the two heads is missing or malformed. A "
            "partial commitment is checked against nothing, and it must not "
            "read as an absent one either.",
            scheme=field,
            recorded=recorded,
        )

    try:
        computed = chain_heads(conn)
    except CommitmentError as exc:
        return CommitmentCheck(
            CommitmentState.COULD_NOT_EVALUATE,
            f"the chain heads could not be recomputed from this artifact, so "
            f"the commitment was not checked against anything: {exc}",
            scheme=field,
            recorded=recorded,
        )

    if computed != recorded:
        moved = [
            name
            for name in ("declaration_head", "verdict_head")
            if getattr(computed, name) != getattr(recorded, name)
        ]
        return CommitmentCheck(
            CommitmentState.INVALID,
            "the committed heads are not the heads this artifact's records "
            f"produce ({', '.join(moved)} moved). The record chain was altered "
            "or re-issued after the commitment was made — which is the one "
            "thing a chain under the author's own keys cannot notice, and the "
            "reason this commitment exists.",
            scheme=field,
            recorded=recorded,
            computed=computed,
        )

    checks = [
        (
            _verify_witness_scheme(conn, s, schemes, witness, recorded, computed)
            if s == WITNESS_SCHEME
            else _verify_anchor_scheme(
                conn, s, schemes, recorded, computed, tsa_roots=tsa_roots
            )
        )
        for s in schemes
    ]
    if len(checks) == 1:
        return checks[0]
    invalid = [c for c in checks if c.state is CommitmentState.INVALID]
    unknown_state = [
        c for c in checks if c.state is CommitmentState.COULD_NOT_EVALUATE
    ]
    if invalid:
        return CommitmentCheck(
            CommitmentState.INVALID,
            "; ".join(c.reason for c in invalid),
            scheme=field,
            recorded=recorded,
            computed=computed,
        )
    if unknown_state:
        return CommitmentCheck(
            CommitmentState.COULD_NOT_EVALUATE,
            "; ".join(c.reason for c in unknown_state),
            scheme=field,
            recorded=recorded,
            computed=computed,
        )
    return CommitmentCheck(
        CommitmentState.VALID,
        "; ".join(c.reason for c in checks),
        scheme=field,
        recorded=recorded,
        computed=computed,
    )
