"""The hash chain and the keyed MACs. **Layer A** — this is part of the record."""

from __future__ import annotations

import dataclasses
import hashlib
import hmac
import json
import math
import os
import secrets
import sqlite3
from collections.abc import Iterable
from enum import Enum
from pathlib import Path
from typing import Literal, get_args

from reg import ed25519
from reg import store
from reg.stream import ENCODING, FLOAT_PRECISION

__all__ = [
    "ATTESTATION_PRESENT",
    "CHAINS",
    "CHAIN_FORMAT_V1",
    "CHAIN_FORMAT_V2",
    "EPOCH_RECORDS",
    "FAILURE_KINDS",
    "GENESIS_EPOCH_HEAD",
    "GENESIS_HASH",
    "HASH_HEX_LEN",
    "KEY_BYTES",
    "MAC_FIELD",
    "META_ACKNOWLEDGMENT_COUNT",
    "META_ATTESTATION_RECORDS",
    "META_CHAIN_FORMAT",
    "META_DECLARATION_COUNT",
    "META_EPOCH_RECORDS",
    "META_VERDICT_COUNT",
    "ROLES",
    "TAMPER_DELETE",
    "UNSIGNED_MAC",
    "CanonicalizationError",
    "ChainFailure",
    "ChainError",
    "ChainReport",
    "ChainResult",
    "ChainSpec",
    "EpochHead",
    "EpochSigner",
    "RecordSpec",
    "ChainState",
    "Key",
    "KeyRoleError",
    "Keyring",
    "KeyringError",
    "MacCheck",
    "MacState",
    "Role",
    "TamperError",
    "TamperReport",
    "TamperSpec",
    "canonical_bytes",
    "chain_hash",
    "chain_head",
    "checkpoint_bytes",
    "checkpoint_seed",
    "epoch_key_material",
    "generate_keyring",
    "is_hash",
    "key_commitment",
    "load_keyring",
    "merkle_root",
    "read_chain_records",
    "sign",
    "signing_bytes",
    "tamper",
    "verify",
    "verify_chain",
    "write_keyring",
]

HASH_HEX_LEN = 64

GENESIS_HASH = "0" * HASH_HEX_LEN

KEY_BYTES = 32

MAC_FIELD = "mac"

UNSIGNED_MAC = ""

Role = Literal["policy", "enforcement"]

ROLES: tuple[Role, ...] = get_args(Role)

_SIGNING_DOMAIN = b"reg-chain-signing-v1\x00"
_RECORD_DOMAIN = b"reg-chain-record-v1\x00"
_LINK_DOMAIN = b"reg-chain-link-v1\x00"

_FIELD_SEP = b"\x1f"
_RECORD_SEP = b"\x1e"


class CanonicalizationError(ValueError):
    """A record could not be serialized canonically, so it cannot be hashed."""


class ChainError(ValueError):
    """A caller error in the chain machinery: a malformed epoch, a non-key"""


class KeyRoleError(ValueError):
    """A key of the wrong role was offered for a record."""


class KeyringError(ValueError):
    """A keyring file could not be read as a keyring."""


class MacState(Enum):
    """The three outcomes of a MAC check. There is no fourth and no bool."""

    VALID = "valid"
    INVALID = "invalid"
    COULD_NOT_EVALUATE = "could-not-evaluate"


@dataclasses.dataclass(frozen=True)
class MacCheck:
    """The result of `verify`: a state and the reason for it."""

    state: MacState
    reason: str

    def __bool__(self) -> bool:  # pragma: no cover - exercised via pytest.raises
        raise TypeError(
            "a MacCheck has three states and cannot be used as a bool. "
            f"This one is {self.state.value}: {self.reason}. Compare .state "
            "against MacState.VALID / INVALID / COULD_NOT_EVALUATE — and handle "
            "COULD_NOT_EVALUATE explicitly, because it is neither of the others."
        )


@dataclasses.dataclass(frozen=True)
class Key:
    """One party's HMAC key, carrying the role it is allowed to act in."""

    role: Role
    material: bytes

    def __post_init__(self) -> None:
        if self.role not in ROLES:
            raise KeyRoleError(
                f"unknown key role {self.role!r}; the roles are {list(ROLES)}. "
                "A record is attributed to a party by the role of the key that "
                "signed it, so a role nothing recognises attributes it to nobody."
            )
        if not isinstance(self.material, bytes):
            raise KeyringError(
                f"key material for role {self.role!r} is a "
                f"{type(self.material).__name__}, not bytes."
            )
        if len(self.material) != KEY_BYTES:
            raise KeyringError(
                f"key material for role {self.role!r} is {len(self.material)} "
                f"bytes; this project's keys are exactly {KEY_BYTES}. Short "
                "material is refused rather than stretched — a stretched key is "
                "indistinguishable downstream from a strong one."
            )

    def __repr__(self) -> str:
        return f"Key(role={self.role!r}, material=<{KEY_BYTES} bytes, redacted>)"


@dataclasses.dataclass(frozen=True)
class Keyring:
    """Both keys, reachable only one at a time and only by role."""

    keys: tuple[Key, ...]

    def __post_init__(self) -> None:
        roles = tuple(k.role for k in self.keys)
        if sorted(roles) != sorted(ROLES):
            raise KeyringError(
                f"a keyring holds exactly one key per role {list(ROLES)}, got "
                f"{list(roles)}. A keyring missing a role would make every "
                "record signed by that party a could-not-evaluate, and one with "
                "a duplicate role has no defined answer for `key()`."
            )

    @classmethod
    def from_material(cls, *, policy: bytes, enforcement: bytes) -> Keyring:
        """Build a keyring from raw material. Both are required and named."""
        return cls(
            keys=(
                Key(role="policy", material=policy),
                Key(role="enforcement", material=enforcement),
            )
        )

    def key(self, role: Role) -> Key:
        """The key for `role`. Raises `KeyRoleError` for anything else."""
        for k in self.keys:
            if k.role == role:
                return k
        raise KeyRoleError(
            f"no key for role {role!r} in this keyring; the roles are {list(ROLES)}."
        )


def generate_keyring() -> Keyring:
    """A fresh keyring from OS entropy. **Deliberately not seeded.**"""
    return Keyring.from_material(
        policy=secrets.token_bytes(KEY_BYTES),
        enforcement=secrets.token_bytes(KEY_BYTES),
    )


def load_keyring(path: str | os.PathLike[str]) -> Keyring:
    """Read a keyring file: a JSON object of `role -> 64 hex characters`."""
    path = Path(path)
    try:
        raw = path.read_text(encoding=ENCODING)
    except OSError as exc:
        raise KeyringError(f"{path}: keyring could not be read: {exc}") from None
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise KeyringError(f"{path}: keyring is not valid JSON: {exc}") from None
    if not isinstance(payload, dict):
        raise KeyringError(
            f"{path}: keyring must be a JSON object of role -> hex key, got a "
            f"{type(payload).__name__}."
        )

    unknown = sorted(set(payload) - set(ROLES))
    if unknown:
        raise KeyringError(
            f"{path}: keyring names role(s) {unknown}, which this project does "
            f"not have; the roles are {list(ROLES)}. Refusing to load rather "
            "than ignore them — an extra role is either a typo that leaves a "
            "real role missing, or a key nothing will ever check."
        )
    missing = [role for role in ROLES if role not in payload]
    if missing:
        raise KeyringError(
            f"{path}: keyring is missing role(s) {missing}; the roles are "
            f"{list(ROLES)}."
        )

    material: dict[str, bytes] = {}
    for role in ROLES:
        value = payload[role]
        if not isinstance(value, str):
            raise KeyringError(
                f"{path}: key for role {role!r} is a {type(value).__name__}, not "
                "a hex string."
            )
        if len(value) != 2 * KEY_BYTES:
            raise KeyringError(
                f"{path}: key for role {role!r} is {len(value)} hex characters, "
                f"expected {2 * KEY_BYTES} ({KEY_BYTES} bytes)."
            )
        try:
            material[role] = bytes.fromhex(value)
        except ValueError:
            raise KeyringError(
                f"{path}: key for role {role!r} is not hexadecimal."
            ) from None

    return Keyring.from_material(
        policy=material["policy"], enforcement=material["enforcement"]
    )


def write_keyring(keyring: Keyring, path: str | os.PathLike[str]) -> Path:
    """Write a keyring to `path` as JSON. Returns the path."""
    if not isinstance(keyring, Keyring):
        raise TypeError(f"write_keyring takes a Keyring, got {type(keyring).__name__}.")
    path = Path(path)
    payload = {role: keyring.key(role).material.hex() for role in ROLES}
    text = json.dumps(payload, indent=2, sort_keys=False) + "\n"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding=ENCODING) as handle:
        handle.write(text)
    return path


def is_hash(value: object) -> bool:
    """True for a lowercase 64-character hex digest, the only form used here."""
    return (
        isinstance(value, str)
        and len(value) == HASH_HEX_LEN
        and all(c in "0123456789abcdef" for c in value)
    )


def _require_hash(value: object, name: str) -> str:
    if not is_hash(value):
        raise ValueError(
            f"{name} must be {HASH_HEX_LEN} lowercase hex characters, got "
            f"{value!r}. A chain link that is not a digest links to nothing, and "
            f"a verifier comparing it would report a mismatch for the wrong "
            "reason."
        )
    return str(value)


def _fields(record: object) -> tuple[dataclasses.Field, ...]:
    """The record's fields in definition order, or a refusal."""
    if not dataclasses.is_dataclass(record) or isinstance(record, type):
        raise CanonicalizationError(
            f"a chained record must be a dataclass instance, got "
            f"{type(record).__name__}. The canonical field order is the "
            "dataclass definition order; there is no other order this module "
            "will invent for an arbitrary object."
        )
    fields = dataclasses.fields(record)
    names = {f.name for f in fields}
    if MAC_FIELD not in names:
        raise CanonicalizationError(
            f"{type(record).__name__} has no {MAC_FIELD!r} field, so it is not a "
            "chained record. Every record in this chain carries its own MAC."
        )
    return fields


def _encode_value(name: str, value: object) -> bytes:
    """One field, type-tagged and length-prefixed."""
    if value is None:
        tag, payload = b"n", b""
    elif isinstance(value, bool):
        tag, payload = b"b", (b"true" if value else b"false")
    elif isinstance(value, int):
        tag, payload = b"i", str(value).encode(ENCODING)
    elif isinstance(value, float):
        tag, payload = b"f", _fixed(name, value).encode(ENCODING)
    elif isinstance(value, str):
        tag, payload = b"s", value.encode(ENCODING)
    elif isinstance(value, bytes):
        tag, payload = b"x", value.hex().encode("ascii")
    else:
        raise CanonicalizationError(
            f"field {name!r} is a {type(value).__name__}, which this module has "
            "no canonical encoding for. Encoding it as its repr or its str would "
            "commit the record to a rendering that is not stable across "
            "versions of Python or of the library that produced it — so the "
            "record does not get a digest at all. Convert it at the record "
            "boundary (geometry as WKB, arrays as bytes) and state the "
            "conversion there."
        )
    return b"".join(
        (
            name.encode(ENCODING),
            _FIELD_SEP,
            tag,
            _FIELD_SEP,
            str(len(payload)).encode("ascii"),
            _FIELD_SEP,
            payload,
            _RECORD_SEP,
        )
    )


def _fixed(name: str, value: float) -> str:
    """A float at `reg.stream.FLOAT_PRECISION`. Same discipline as the stream."""
    value = float(value)
    if not math.isfinite(value):
        raise CanonicalizationError(
            f"field {name!r} is {value!r}. A non-finite number in a record is a "
            "fault upstream, and committing to it would put 'nan' in a digest "
            "that later compares equal to another 'nan' from a different fault."
        )
    return f"{value + 0.0:.{FLOAT_PRECISION}f}"


def _body(record: object, *, include_mac: bool) -> bytes:
    parts = [type(record).__name__.encode(ENCODING), _RECORD_SEP]
    for f in _fields(record):
        if f.name == MAC_FIELD and not include_mac:
            continue
        parts.append(_encode_value(f.name, getattr(record, f.name)))
    return b"".join(parts)


def signing_bytes(record: object) -> bytes:
    """The preimage a MAC is taken over: every field except `mac` itself."""
    return _SIGNING_DOMAIN + _body(record, include_mac=False)


def canonical_bytes(record: object) -> bytes:
    """The preimage the record's own hash is taken over: **every** field."""
    return _RECORD_DOMAIN + _body(record, include_mac=True)


def chain_hash(record: object, prev_hash: str) -> str:
    """SHA-256 over the record and its predecessor's hash. Hex, lowercase."""
    prev = _require_hash(prev_hash, "prev_hash")
    own = getattr(record, "prev_hash", None)
    if own is not None and own != prev:
        raise ValueError(
            f"{type(record).__name__} carries prev_hash={own!r} but chain_hash "
            f"was asked for {prev!r}. One of the two is wrong and guessing which "
            "would produce a digest for a chain that does not exist."
        )
    return hashlib.sha256(
        _LINK_DOMAIN + bytes.fromhex(prev) + canonical_bytes(record)
    ).hexdigest()


def chain_head(records: Iterable[object]) -> str:
    """The running hash over a whole chain. `GENESIS_HASH` for an empty one."""
    head = GENESIS_HASH
    for record in records:
        head = hashlib.sha256(
            _LINK_DOMAIN + bytes.fromhex(head) + canonical_bytes(record)
        ).hexdigest()
    return head


def _signing_role(record: object) -> Role:
    role = getattr(record, "SIGNING_ROLE", None)
    if role not in ROLES:
        raise KeyRoleError(
            f"{type(record).__name__} does not declare a SIGNING_ROLE in "
            f"{list(ROLES)} (got {role!r}). A record type that does not say which "
            "party signs it cannot be attributed to one."
        )
    return role  # type: ignore[return-value]


def _checked_key(record: object, key: object) -> Key:
    if not isinstance(key, Key):
        raise KeyRoleError(
            f"expected a Key, got {type(key).__name__}. Raw bytes are refused: "
            "the role travels with the key, and that is what makes signing a "
            "declaration with the enforcement key an error rather than a MAC "
            "that verifies."
        )
    role = _signing_role(record)
    if key.role != role:
        raise KeyRoleError(
            f"a {type(record).__name__} is signed by the {role!r} key; this key "
            f"is the {key.role!r} one. The two parties are the whole point of "
            "Phase 4 — see the independence argument in docs/plan.md. Refusing "
            "rather than producing a MAC that would verify and attribute the "
            "record to the wrong side."
        )
    return key


def sign(record: object, key: Key) -> str:
    """HMAC-SHA256 over `signing_bytes(record)`. Hex, lowercase."""
    checked = _checked_key(record, key)
    return hmac.new(checked.material, signing_bytes(record), hashlib.sha256).hexdigest()


def verify(record: object, mac: object, key: Key | None) -> MacCheck:
    """Check `mac` against `record` under `key`. Three states, never a bool."""
    if key is None:
        return MacCheck(
            MacState.COULD_NOT_EVALUATE,
            f"no key available for role {_signing_role(record)!r}; the MAC was "
            "not checked. This is not a finding about the record.",
        )
    checked = _checked_key(record, key)

    if mac == UNSIGNED_MAC:
        return MacCheck(
            MacState.COULD_NOT_EVALUATE,
            "the record carries no MAC. An unsigned record is unattributed, "
            "which is a state to report, not a signature that failed.",
        )
    if not is_hash(mac):
        return MacCheck(
            MacState.COULD_NOT_EVALUATE,
            f"mac {mac!r} is not {HASH_HEX_LEN} lowercase hex characters, so "
            "there is nothing well-formed to compare against.",
        )

    try:
        preimage = signing_bytes(record)
    except CanonicalizationError as exc:
        return MacCheck(
            MacState.COULD_NOT_EVALUATE,
            f"the record could not be serialized canonically, so its MAC could "
            f"not be recomputed: {exc}",
        )

    expected = hmac.new(checked.material, preimage, hashlib.sha256).hexdigest()
    if hmac.compare_digest(expected, str(mac)):
        return MacCheck(MacState.VALID, f"MAC matches under the {checked.role!r} key.")
    return MacCheck(
        MacState.INVALID,
        f"MAC does not match under the {checked.role!r} key: the record, the "
        "MAC, or the key is not the one that was signed.",
    )


EPOCH_RECORDS = 1024

CHAIN_FORMAT_V1 = "chain-sha256-v1"
CHAIN_FORMAT_V2 = "chain-sha256-v2"
META_CHAIN_FORMAT = "chain_format"

META_EPOCH_RECORDS = "epoch_records"

GENESIS_EPOCH_HEAD = bytes(32)

_CHECKPOINT_KEY_DOMAIN = b"reg-checkpoint-key-v1\x00"
_KEY_COMMIT_DOMAIN = b"reg-epoch-key-commit-v1\x00"
_CHECKPOINT_MSG_DOMAIN = b"reg-epoch-checkpoint-v1\x00"
_MERKLE_NODE_DOMAIN = b"reg-merkle-node-v1\x00"


@dataclasses.dataclass(frozen=True)
class EpochHead:
    """One closed epoch, as the builder wrote it and the walk checks it."""

    chain: Role
    epoch: int
    merkle_root: bytes
    checkpoint_sig: bytes
    key_id: str
    head: bytes


def epoch_key_material(seed: bytes, epoch: int) -> bytes:
    """The MAC key for `epoch`: SHA-256 iterated `epoch` times from `seed`."""
    if not isinstance(seed, bytes) or len(seed) != KEY_BYTES:
        raise ChainError(
            f"seed must be {KEY_BYTES} bytes of key material, got "
            f"{type(seed).__name__} of length {len(seed) if isinstance(seed, bytes) else '?'}."
        )
    if not isinstance(epoch, int) or isinstance(epoch, bool) or epoch < 0:
        raise ChainError(f"epoch must be a non-negative int, got {epoch!r}.")
    key = seed
    for _ in range(epoch):
        key = hashlib.sha256(key).digest()
    return key


def checkpoint_seed(role: Role, master: bytes) -> bytes:
    """The Ed25519 seed for a party's checkpoint key, derived from the party's"""
    _check_role(role)
    if not isinstance(master, bytes) or len(master) != KEY_BYTES:
        raise ChainError(
            f"master must be {KEY_BYTES} bytes of key material, got "
            f"{type(master).__name__}."
        )
    return hashlib.sha256(_CHECKPOINT_KEY_DOMAIN + role.encode("ascii") + master).digest()


def key_commitment(key_material: bytes) -> bytes:
    """What the epoch checkpoint commits to: domain-separated SHA-256 of the"""
    if not isinstance(key_material, bytes) or len(key_material) != KEY_BYTES:
        raise ChainError(
            f"key_material must be {KEY_BYTES} bytes, got "
            f"{type(key_material).__name__}."
        )
    return hashlib.sha256(_KEY_COMMIT_DOMAIN + key_material).digest()


def checkpoint_bytes(role: Role, epoch: int, merkle_root: bytes, commitment: bytes) -> bytes:
    """The exact bytes the checkpoint signature covers."""
    _check_role(role)
    if not isinstance(epoch, int) or isinstance(epoch, bool) or epoch < 0:
        raise ChainError(f"epoch must be a non-negative int, got {epoch!r}.")
    for name, value in (("merkle_root", merkle_root), ("commitment", commitment)):
        if not isinstance(value, bytes) or len(value) != 32:
            raise ChainError(f"{name} must be 32 bytes, got {type(value).__name__}.")
    return (
        _CHECKPOINT_MSG_DOMAIN
        + role.encode("ascii")
        + epoch.to_bytes(8, "big")
        + merkle_root
        + commitment
    )


def merkle_root(leaves: list[bytes]) -> bytes:
    """The binary Merkle root over 32-byte leaf hashes."""
    if not leaves:
        raise ChainError("merkle_root of no leaves: an epoch always holds records.")
    for leaf in leaves:
        if not isinstance(leaf, bytes) or len(leaf) != 32:
            raise ChainError(
                f"every leaf must be 32 bytes, got {type(leaf).__name__}."
            )
    level = list(leaves)
    while len(level) > 1:
        if len(level) % 2:
            level.append(level[-1])
        level = [
            hashlib.sha256(_MERKLE_NODE_DOMAIN + level[i] + level[i + 1]).digest()
            for i in range(0, len(level), 2)
        ]
    return level[0]


def _check_role(role: object) -> Role:
    """The Role check `Key` already does, for the functions here that take a"""
    if role not in get_args(Role):
        raise ChainError(f"role must be one of {get_args(Role)}, got {role!r}.")
    return role  # type: ignore[return-value]


class EpochSigner:
    """Builder-side per-chain key evolution: the thing that makes v2 forward-secure."""

    def __init__(self, key: Key, *, epoch_records: int = EPOCH_RECORDS) -> None:
        if not isinstance(key, Key):
            raise ChainError(
                f"key must be a Key, got {type(key).__name__}. The signer "
                "evolves a party's chain key; it does not invent one."
            )
        if (
            not isinstance(epoch_records, int)
            or isinstance(epoch_records, bool)
            or epoch_records <= 0
        ):
            raise ChainError(
                f"epoch_records must be a positive int, got {epoch_records!r}."
            )
        self._role = key.role
        self._material = bytearray(key.material)
        self._epoch_records = epoch_records
        self._epoch = 0
        self._leaves: list[bytes] = []
        self._epochs: list[EpochHead] = []
        self._prev_head = GENESIS_EPOCH_HEAD
        self._checkpoint_seed = checkpoint_seed(key.role, key.material)
        self._checkpoint_public = ed25519.public_key(self._checkpoint_seed)

    @property
    def role(self) -> Role:
        """Whose chain this signer evolves."""
        return self._role

    @property
    def epoch(self) -> int:
        """The epoch the next signed record belongs to."""
        return self._epoch

    @property
    def epochs(self) -> tuple[EpochHead, ...]:
        """Every closed epoch, in order. What the builder persists."""
        return tuple(self._epochs)

    def current_key(self) -> Key:
        """The MAC key for the current epoch, as a Key the `sign_*`"""
        return Key(role=self._role, material=bytes(self._material))

    def note_signed(self, record: object) -> None:
        """Record one signed record in the current epoch."""
        self._leaves.append(hashlib.sha256(canonical_bytes(record)).digest())
        if len(self._leaves) >= self._epoch_records:
            self._close_epoch()

    def _close_epoch(self) -> EpochHead:
        root = merkle_root(self._leaves)
        material = bytes(self._material)
        commitment = key_commitment(material)
        msg = checkpoint_bytes(self._role, self._epoch, root, commitment)
        sig = ed25519.sign(self._checkpoint_seed, msg)
        head = hashlib.sha256(self._prev_head + root + sig).digest()
        epoch_head = EpochHead(
            chain=self._role,
            epoch=self._epoch,
            merkle_root=root,
            checkpoint_sig=sig,
            key_id=self._checkpoint_public.hex(),
            head=head,
        )
        self._epochs.append(epoch_head)
        new_material = hashlib.sha256(material).digest()
        for i in range(len(self._material)):
            self._material[i] = 0
        self._material = bytearray(new_material)
        self._prev_head = head
        self._epoch += 1
        self._leaves = []
        return epoch_head

    def close(self) -> EpochHead | None:
        """Close the final partial epoch at artifact close."""
        if not self._leaves:
            return None
        return self._close_epoch()


def _epoch_failure(
    chain: Role, kind: str, state: ChainState, reason: str
) -> ChainFailure:
    return ChainFailure(chain=chain, kind=kind, state=state, reason=reason)


def _verify_epochs(
    conn: sqlite3.Connection,
    spec: ChainSpec,
    records: list,
    key: Key | None,
    epoch_records: int,
) -> list[ChainFailure]:
    """The v2 epoch structure, checked against the records the walk just walked."""
    failures: list[ChainFailure] = []
    try:
        rows = conn.execute(
            "SELECT epoch, head, merkle_root, checkpoint_sig, key_id "
            "FROM epoch_heads WHERE chain = ? ORDER BY epoch",
            (spec.role,),
        ).fetchall()
    except sqlite3.DatabaseError as exc:
        return [
            _epoch_failure(
                spec.role,
                "epoch-census",
                ChainState.COULD_NOT_EVALUATE,
                f"the epoch_heads table could not be read ({exc}); the epoch "
                "structure went unchecked.",
            )
        ]

    epochs: list[int] = []
    for row in rows:
        try:
            epochs.append(int(row["epoch"]))
        except (TypeError, ValueError):
            return [
                _epoch_failure(
                    spec.role,
                    "epoch-census",
                    ChainState.COULD_NOT_EVALUATE,
                    "an epoch_heads row carries an epoch that is not an "
                    "integer; the epoch structure went unchecked.",
                )
            ]
    n = len(records)
    expected = (n + epoch_records - 1) // epoch_records if n else 0
    if epochs != list(range(expected)):
        return [
            _epoch_failure(
                spec.role,
                "epoch-census",
                ChainState.BROKEN,
                f"{n} records at {epoch_records} per epoch need epochs "
                f"{list(range(expected))}, the artifact holds {epochs}: an "
                "epoch is missing, duplicated, or out of order.",
            )
        ]

    prev_head: bytes | None = GENESIS_EPOCH_HEAD
    for row, epoch in zip(rows, epochs):
        try:
            stored_head = bytes(row["head"])
            stored_root = bytes(row["merkle_root"])
            stored_sig = bytes(row["checkpoint_sig"])
            raw_key_id = row["key_id"]
            if not isinstance(raw_key_id, str):
                raise ValueError("key_id must be a hex string")
            public = bytes.fromhex(raw_key_id)
            if len(public) != ed25519.PUBLIC_BYTES:
                raise ValueError(
                    f"key_id must be {ed25519.PUBLIC_BYTES} bytes, got {len(public)}"
                )
        except (TypeError, ValueError):
            failures.append(
                _epoch_failure(
                    spec.role,
                    "epoch-checkpoint",
                    ChainState.COULD_NOT_EVALUATE,
                    f"epoch {epoch}: the epoch_heads row is malformed; the "
                    "checkpoint went unchecked.",
                )
            )
            raw_head = row["head"]
            prev_head = (
                bytes(raw_head)
                if isinstance(raw_head, (bytes, bytearray, memoryview))
                else None
            )
            continue
        start = epoch * epoch_records
        try:
            root = merkle_root(
                [
                    hashlib.sha256(canonical_bytes(r)).digest()
                    for r in records[start : start + epoch_records]
                ]
            )
        except (ChainError, CanonicalizationError) as exc:
            failures.append(
                _epoch_failure(
                    spec.role,
                    "epoch-merkle",
                    ChainState.COULD_NOT_EVALUATE,
                    f"epoch {epoch}: a record would not serialize ({exc}); "
                    "the Merkle root went unchecked.",
                )
            )
            prev_head = stored_head
            continue
        if root != stored_root:
            failures.append(
                _epoch_failure(
                    spec.role,
                    "epoch-merkle",
                    ChainState.BROKEN,
                    f"epoch {epoch}: the recomputed Merkle root does not "
                    "match the stored one — a record in this epoch was "
                    "altered, added, or removed after the checkpoint.",
                )
            )
        if key is None:
            pass
        else:
            commitment = key_commitment(epoch_key_material(key.material, epoch))
            msg = checkpoint_bytes(spec.role, epoch, root, commitment)
            if not ed25519.verify(public, msg, stored_sig):
                failures.append(
                    _epoch_failure(
                        spec.role,
                        "epoch-checkpoint",
                        ChainState.BROKEN,
                        f"epoch {epoch}: the checkpoint signature is invalid "
                        "under the stored checkpoint key — the epoch's "
                        "records or its key commitment are not what the "
                        "checkpoint closed.",
                    )
                )
        if prev_head is not None:
            head = hashlib.sha256(prev_head + root + stored_sig).digest()
            if head != stored_head:
                failures.append(
                    _epoch_failure(
                        spec.role,
                        "epoch-head",
                        ChainState.BROKEN,
                        f"epoch {epoch}: the head does not chain from the "
                        "previous epoch's head.",
                    )
                )
        prev_head = stored_head
    return failures


META_ATTESTATION_RECORDS = "attestation_records"

META_DECLARATION_COUNT = "declaration_count"
META_VERDICT_COUNT = "verdict_count"

META_ACKNOWLEDGMENT_COUNT = "acknowledgment_count"

ATTESTATION_PRESENT = "present"


class ChainState(Enum):
    """The three verdicts a chain walk can reach. There is no fourth, no bool."""

    VERIFIED = "VERIFIED"
    BROKEN = "BROKEN"
    COULD_NOT_EVALUATE = "COULD-NOT-EVALUATE"


FAILURE_KINDS: tuple[str, ...] = (
    "mac",
    "link",
    "genesis",
    "count",
    "dangling-link",
    "link-census",
    "link-census-unreadable",
    "cross-reference",
    "cross-reference-unreadable",
    "unreadable",
    "no-records",
    "no-record-stream",
    "no-key",
    "no-count",
    "epoch-census",
    "epoch-merkle",
    "epoch-checkpoint",
    "epoch-head",
)


@dataclasses.dataclass(frozen=True)
class RecordSpec:
    """One record kind in a chain: where it lives and what names it."""

    kind: str
    table: str
    id_field: str
    key_column: str
    reader: str
    count_key: str
    reference_field: str | None
    references: str | None


@dataclasses.dataclass(frozen=True)
class ChainSpec:
    """One of the two chains: which party signs it and where it is stored."""

    role: Role
    records: tuple[RecordSpec, ...]

    @property
    def kind(self) -> str:
        """The chain's primary record kind, for reports and messages."""
        return self.records[0].kind

    @property
    def kinds(self) -> tuple[str, ...]:
        """Every record kind this chain holds, in `records` order."""
        return tuple(record.kind for record in self.records)

    @property
    def table(self) -> str:
        return self.records[0].table

    @property
    def id_field(self) -> str:
        return self.records[0].id_field

    @property
    def key_column(self) -> str:
        return self.records[0].key_column

    @property
    def count_key(self) -> str:
        return self.records[0].count_key

    def spec_for(self, record: object) -> RecordSpec:
        """The `RecordSpec` for one record, by class name. Refuses a stranger."""
        name = type(record).__name__
        for spec in self.records:
            if spec.kind == name:
                return spec
        raise KeyRoleError(
            f"a {name} is not a record of the {self.role!r} chain, which holds "
            f"{list(self.kinds)}."
        )


CHAINS: tuple[ChainSpec, ...] = (
    ChainSpec(
        role="policy",
        records=(
            RecordSpec(
                kind="Declaration",
                table="declaration",
                id_field="declaration_id",
                key_column="declaration_key",
                reader="read_declarations",
                count_key=META_DECLARATION_COUNT,
                reference_field=None,
                references=None,
            ),
        ),
    ),
    ChainSpec(
        role="enforcement",
        records=(
            RecordSpec(
                kind="Verdict",
                table="verdict",
                id_field="verdict_id",
                key_column="verdict_key",
                reader="read_verdicts",
                count_key=META_VERDICT_COUNT,
                reference_field="declaration_id",
                references="Declaration",
            ),
            RecordSpec(
                kind="Acknowledgment",
                table="acknowledgment",
                id_field="ack_id",
                key_column="acknowledgment_key",
                reader="read_acknowledgments",
                count_key=META_ACKNOWLEDGMENT_COUNT,
                reference_field="verdict_id",
                references="Verdict",
            ),
        ),
    ),
)


def _spec(role: Role) -> ChainSpec:
    for spec in CHAINS:
        if spec.role == role:
            return spec
    raise KeyRoleError(
        f"no chain for role {role!r}; the chains are {[s.role for s in CHAINS]}."
    )


@dataclasses.dataclass(frozen=True)
class ChainFailure:
    """One thing wrong, and **which record it belongs to**."""

    chain: Role
    kind: str
    state: ChainState
    reason: str
    record_id: str | None = None
    seq: int | None = None
    predecessor_id: str | None = None

    def __post_init__(self) -> None:
        if self.kind not in FAILURE_KINDS:
            raise ValueError(
                f"failure kind {self.kind!r} is not in {list(FAILURE_KINDS)}. "
                "The vocabulary is fixed so a report can be filtered on it."
            )
        if self.state is ChainState.VERIFIED:
            raise ValueError(
                "a ChainFailure is BROKEN or COULD-NOT-EVALUATE. A failure "
                "recorded as VERIFIED would be counted as a finding and "
                "reported as none."
            )

    def describe(self) -> str:
        """One line: what is wrong, and with which record."""
        where = "" if self.record_id is None else f" [{self.record_id}]"
        if self.seq is not None:
            where += f" (seq {self.seq})"
        if self.predecessor_id is not None:
            where += f" -> predecessor [{self.predecessor_id}]"
        return f"{self.state.value} {self.kind}{where}: {self.reason}"


@dataclasses.dataclass(frozen=True)
class ChainResult:
    """One chain's walk: what was checked, and everything that was wrong."""

    chain: Role
    kind: str
    state: ChainState
    records_walked: int
    links_checked: int
    macs_checked: int
    stated_records: int | None
    failures: tuple[ChainFailure, ...]


@dataclasses.dataclass(frozen=True)
class ChainReport:
    """Both chains. `bool(report)` raises — there are three states."""

    chains: tuple[ChainResult, ...]

    @property
    def state(self) -> ChainState:
        """The whole artifact's verdict."""
        states = {result.state for result in self.chains}
        if ChainState.BROKEN in states:
            return ChainState.BROKEN
        if ChainState.COULD_NOT_EVALUATE in states or not states:
            return ChainState.COULD_NOT_EVALUATE
        return ChainState.VERIFIED

    @property
    def failures(self) -> tuple[ChainFailure, ...]:
        """Every failure from every chain, in walk order."""
        return tuple(f for result in self.chains for f in result.failures)

    def __bool__(self) -> bool:  # pragma: no cover - exercised via pytest.raises
        raise TypeError(
            "a ChainReport has three states and cannot be used as a bool. "
            f"This one is {self.state.value}. Compare .state against "
            "ChainState.VERIFIED / BROKEN / COULD_NOT_EVALUATE — and handle "
            "COULD_NOT_EVALUATE explicitly: an artifact that could not be "
            "checked is not an artifact that passed."
        )


def _record_id(record: object, spec: ChainSpec) -> str:
    """One record's own id, read through the `RecordSpec` for its class."""
    return str(getattr(record, spec.spec_for(record).id_field))


def read_chain_records(conn: sqlite3.Connection, spec: ChainSpec) -> list:
    """This chain's records, in stored order, merged across its record kinds."""
    out: list = []
    for record_spec in spec.records:
        out.extend(getattr(store, record_spec.reader)(conn))
    out.sort(key=lambda record: (int(record.seq), _record_id(record, spec)))
    return out


def _walk(
    conn: sqlite3.Connection, spec: ChainSpec, keyring: Keyring | None
) -> ChainResult:
    """One chain, end to end. Never raises for a fault it can report."""
    failures: list[ChainFailure] = []

    stated: int | None = None
    parts: list[int] = []
    for record_spec in spec.records:
        stated_text = store.get_meta(conn, record_spec.count_key)
        if stated_text is None:
            failures.append(
                ChainFailure(
                    chain=spec.role,
                    kind="no-count",
                    state=ChainState.COULD_NOT_EVALUATE,
                    reason=(
                        f"the artifact states no {record_spec.count_key!r}, so "
                        "the walk has nothing to compare its own length against "
                        "and cannot tell a complete chain from one with its tail "
                        "removed."
                    ),
                )
            )
            parts = []
            break
        try:
            parts.append(int(stated_text))
        except ValueError:
            failures.append(
                ChainFailure(
                    chain=spec.role,
                    kind="no-count",
                    state=ChainState.COULD_NOT_EVALUATE,
                    reason=(
                        f"meta[{record_spec.count_key!r}] is {stated_text!r}, "
                        "which is not a count. Refusing to guess what it meant."
                    ),
                )
            )
            parts = []
            break
    if len(parts) == len(spec.records):
        stated = sum(parts)

    try:
        records = read_chain_records(conn, spec)
    except (store.StoreError, ValueError, sqlite3.DatabaseError) as exc:
        failures.append(
            ChainFailure(
                chain=spec.role,
                kind="unreadable",
                state=ChainState.COULD_NOT_EVALUATE,
                reason=(
                    f"a stored {spec.kind} could not be read back as the record "
                    f"it claims to be, so this chain was not walked: {exc}"
                ),
            )
        )
        return _result(spec, 0, 0, 0, stated, failures)

    if not records:
        failures.append(
            ChainFailure(
                chain=spec.role,
                kind="no-records",
                state=ChainState.COULD_NOT_EVALUATE,
                reason=(
                    f"this artifact holds no {spec.kind} at all, so nothing was "
                    "checked. An artifact with nothing in it is not a verified "
                    "artifact — and if the run genuinely produced none, that is "
                    "a fact about the run and not a chain that passed."
                ),
            )
        )
        return _result(spec, 0, 0, 0, stated, failures)

    key: Key | None = None
    if keyring is None:
        failures.append(
            ChainFailure(
                chain=spec.role,
                kind="no-key",
                state=ChainState.COULD_NOT_EVALUATE,
                reason=(
                    f"no key for the {spec.role!r} party, so none of the "
                    f"{len(records)} MACs on this chain was checked. This is not "
                    "a finding about the records: the links below were still "
                    "walked, and an unchecked MAC is unchecked, not invalid."
                ),
            )
        )
    else:
        key = keyring.key(spec.role)

    chain_format = store.get_meta(conn, META_CHAIN_FORMAT)
    is_v2 = chain_format == CHAIN_FORMAT_V2
    epoch_records: int | None = None
    if is_v2:
        size_text = store.get_meta(conn, META_EPOCH_RECORDS)
        try:
            epoch_records = int(size_text) if size_text is not None else None
            if epoch_records is None or epoch_records <= 0:
                raise ValueError
        except (ValueError, TypeError):
            failures.append(
                ChainFailure(
                    chain=spec.role,
                    kind="epoch-census",
                    state=ChainState.COULD_NOT_EVALUATE,
                    reason=(
                        f"this chain is {CHAIN_FORMAT_V2} but the artifact "
                        f"states no usable {META_EPOCH_RECORDS!r} "
                        f"({size_text!r}), so no epoch boundary — and no "
                        "epoch key — can be determined. The links below were "
                        "still walked."
                    ),
                )
            )
            epoch_records = None

    links_checked = 0
    macs_checked = 0
    previous_hash: str | None = None
    previous_id: str | None = None
    walked_ids: set[str] = set()

    for position, record in enumerate(records):
        record_id = _record_id(record, spec)
        seq = int(record.seq)
        walked_ids.add(record_id)

        v2_without_size = is_v2 and epoch_records is None
        if key is not None and not v2_without_size:
            if is_v2:
                assert epoch_records is not None  # narrowed by v2_without_size
                epoch_key = Key(
                    role=spec.role,
                    material=epoch_key_material(
                        key.material, position // epoch_records
                    ),
                )
            else:
                epoch_key = key
            check = verify(record, record.mac, epoch_key)
            if check.state is MacState.VALID:
                macs_checked += 1
            elif check.state is MacState.INVALID:
                macs_checked += 1
                failures.append(
                    ChainFailure(
                        chain=spec.role,
                        kind="mac",
                        state=ChainState.BROKEN,
                        reason=check.reason,
                        record_id=record_id,
                        seq=seq,
                    )
                )
            else:
                failures.append(
                    ChainFailure(
                        chain=spec.role,
                        kind="mac",
                        state=ChainState.COULD_NOT_EVALUATE,
                        reason=check.reason,
                        record_id=record_id,
                        seq=seq,
                    )
                )

        expected = GENESIS_HASH if previous_hash is None else previous_hash
        links_checked += 1
        if record.prev_hash != expected:
            if previous_id is None:
                failures.append(
                    ChainFailure(
                        chain=spec.role,
                        kind="genesis",
                        state=ChainState.BROKEN,
                        reason=(
                            f"the first record of this chain, a "
                            f"{type(record).__name__}, carries "
                            f"prev_hash={record.prev_hash!r}, not the genesis "
                            f"hash. It claims a predecessor, and this artifact "
                            "holds none — either a record was removed from the "
                            "front of the chain or this one was not the first."
                        ),
                        record_id=record_id,
                        seq=seq,
                    )
                )
            else:
                failures.append(
                    ChainFailure(
                        chain=spec.role,
                        kind="link",
                        state=ChainState.BROKEN,
                        reason=(
                            f"prev_hash={record.prev_hash!r} is not the chain "
                            f"hash of the record before it ({expected!r}). "
                            "Either this record's link was altered or the record "
                            "it commits to was altered after it was signed."
                        ),
                        record_id=record_id,
                        seq=seq,
                        predecessor_id=previous_id,
                    )
                )

        try:
            previous_hash = chain_hash(record, record.prev_hash)
        except (ValueError, CanonicalizationError) as exc:
            failures.append(
                ChainFailure(
                    chain=spec.role,
                    kind="unreadable",
                    state=ChainState.COULD_NOT_EVALUATE,
                    reason=(
                        f"this record's own hash could not be computed, so every "
                        f"link after it is unchecked: {exc}"
                    ),
                    record_id=record_id,
                    seq=seq,
                )
            )
            previous_hash = None
        previous_id = record_id

    if stated is not None and stated != len(records):
        failures.append(
            ChainFailure(
                chain=spec.role,
                kind="count",
                state=ChainState.BROKEN,
                reason=(
                    f"the artifact states {stated} record(s) for the "
                    f"{spec.role!r} chain in "
                    f"{[r.count_key for r in spec.records]} and the walk found "
                    f"{len(records)}. Records were removed from — or added to — "
                    "this artifact after it was built; deleting the last record "
                    "of a chain breaks no link, so this count is one of the two "
                    "things that can notice it."
                ),
            )
        )

    failures.extend(_dangling_links(conn, spec, walked_ids))
    failures.extend(_link_edge_census(conn, spec, walked_ids))
    failures.extend(_cross_referenced_records(conn, spec, records))
    if is_v2:
        if epoch_records is not None:
            failures.extend(_verify_epochs(conn, spec, records, key, epoch_records))
    return _result(spec, len(records), links_checked, macs_checked, stated, failures)


def _link_edge_census(
    conn: sqlite3.Connection, spec: ChainSpec, walked_ids: set[str]
) -> list[ChainFailure]:
    """A chain of N records must be joined by exactly N-1 `FOLLOWS` edges."""
    walked = len(walked_ids)
    if walked < 1:
        return []
    expected = walked - 1
    try:
        rows = store.read_edges(conn, edge_type="FOLLOWS")
    except (store.StoreError, sqlite3.DatabaseError) as exc:
        return [
            ChainFailure(
                chain=spec.role,
                kind="link-census-unreadable",
                state=ChainState.COULD_NOT_EVALUATE,
                reason=(
                    "the FOLLOWS edges could not be read, so the walk cannot "
                    f"say whether this chain's {expected} link edge(s) are present: {exc}"
                ),
            )
        ]
    try:
        any_edge = conn.execute("SELECT 1 FROM edge LIMIT 1").fetchone() is not None
    except sqlite3.DatabaseError:
        any_edge = True
    if not any_edge:
        return [
            ChainFailure(
                chain=spec.role,
                kind="link-census-unreadable",
                state=ChainState.COULD_NOT_EVALUATE,
                reason=(
                    "this artifact holds no edges at all, so its link edges could "
                    "not be counted. A view that dropped the edge layer is not a "
                    "chain with its links removed, and this is not a pass: what "
                    "the census would have checked went unchecked."
                ),
            )
        ]
    found = sum(1 for r in rows if str(r["src_id"]) in walked_ids)
    if found == expected:
        return []
    return [
        ChainFailure(
            chain=spec.role,
            kind="link-census",
            state=ChainState.BROKEN,
            reason=(
                f"{walked} {spec.kind} record(s) must be joined by {expected} "
                f"FOLLOWS edge(s); the artifact holds {found}. Edges were "
                "removed after the build. Deleting every link edge leaves none to "
                "dangle, so counting them is what notices it."
            ),
        )
    ]


def _cross_referenced_records(
    conn: sqlite3.Connection, spec: ChainSpec, records: list[object]
) -> list[ChainFailure]:
    """A record naming another record the artifact no longer holds."""
    referenced = {
        record_spec.references
        for record_spec in spec.records
        if record_spec.references is not None
    }
    if not referenced:
        return []
    held: dict[str, set[str]] = {}
    out: list[ChainFailure] = []
    for kind in sorted(referenced):
        target = _record_spec_for_kind(kind)
        try:
            rows = getattr(store, target.reader)(conn)
        except (store.StoreError, ValueError, sqlite3.DatabaseError) as exc:
            out.append(
                ChainFailure(
                    chain=spec.role,
                    kind="cross-reference-unreadable",
                    state=ChainState.COULD_NOT_EVALUATE,
                    reason=(
                        f"the {kind} records could not be read, so this chain's "
                        f"references to them were not checked: {exc}"
                    ),
                )
            )
            continue
        held[kind] = {str(getattr(row, target.id_field)) for row in rows}

    for record in records:
        record_spec = spec.spec_for(record)
        if record_spec.reference_field is None:
            continue
        named = getattr(record, record_spec.reference_field, None)
        if named is None or record_spec.references not in held:
            continue
        if str(named) in held[record_spec.references]:
            continue
        out.append(
            ChainFailure(
                chain=spec.role,
                kind="cross-reference",
                state=ChainState.BROKEN,
                reason=(
                    f"this {record_spec.kind} names "
                    f"{record_spec.reference_field}={str(named)!r} and the "
                    f"artifact holds no such {record_spec.references}. The "
                    "reference is inside the enforcement MAC, so it is evidence "
                    "the record was removed that nobody could edit without the "
                    "enforcement key."
                ),
                record_id=str(getattr(record, record_spec.id_field)),
            )
        )
    return out


def _record_spec_for_kind(kind: str) -> RecordSpec:
    """The `RecordSpec` for a record kind, whichever chain holds it."""
    for chain_spec in CHAINS:
        for record_spec in chain_spec.records:
            if record_spec.kind == kind:
                return record_spec
    raise KeyRoleError(f"no record spec for kind {kind!r}.")


def _dangling_links(
    conn: sqlite3.Connection, spec: ChainSpec, walked_ids: set[str]
) -> list[ChainFailure]:
    """`FOLLOWS` edges naming a record this artifact no longer holds."""
    rows = store.read_edges(conn, edge_type="FOLLOWS")
    tables = {record.kind: record.table for record in spec.records}
    out: list[ChainFailure] = []
    for row in rows:
        for end, kind_column, id_column in (
            ("source", "src_kind", "src_id"),
            ("target", "dst_kind", "dst_id"),
        ):
            kind = str(row[kind_column])
            if kind not in tables:
                continue
            record_id = str(row[id_column])
            if record_id in walked_ids:
                continue
            out.append(
                ChainFailure(
                    chain=spec.role,
                    kind="dangling-link",
                    state=ChainState.BROKEN,
                    reason=(
                        f"a FOLLOWS edge names this record as its {end}, and the "
                        f"{tables[kind]} table does not hold it. The link was "
                        "written when the record was there, so the record was "
                        "removed afterwards."
                    ),
                    record_id=record_id,
                )
            )
    return out


def _result(
    spec: ChainSpec,
    records_walked: int,
    links_checked: int,
    macs_checked: int,
    stated: int | None,
    failures: list[ChainFailure],
) -> ChainResult:
    """Assemble a `ChainResult` and derive its state from its failures."""
    states = {f.state for f in failures}
    if ChainState.BROKEN in states:
        state = ChainState.BROKEN
    elif ChainState.COULD_NOT_EVALUATE in states:
        state = ChainState.COULD_NOT_EVALUATE
    else:
        state = ChainState.VERIFIED
    return ChainResult(
        chain=spec.role,
        kind=spec.kind,
        state=state,
        records_walked=records_walked,
        links_checked=links_checked,
        macs_checked=macs_checked,
        stated_records=stated,
        failures=tuple(failures),
    )


def verify_chain(conn: sqlite3.Connection, keyring: Keyring | None) -> ChainReport:
    """Walk both record chains in an artifact and report on each."""
    records_meta = store.get_meta(conn, META_ATTESTATION_RECORDS)
    if records_meta != ATTESTATION_PRESENT:
        stated = (
            "this build was given no record stream at all"
            if records_meta is None or records_meta == "absent"
            else f"meta[{META_ATTESTATION_RECORDS!r}] is {records_meta!r}"
        )
        return ChainReport(
            chains=tuple(
                _result(
                    spec,
                    0,
                    0,
                    0,
                    None,
                    [
                        ChainFailure(
                            chain=spec.role,
                            kind="no-record-stream",
                            state=ChainState.COULD_NOT_EVALUATE,
                            reason=(
                                f"{stated}, so there is no {spec.kind} chain in "
                                "it to walk. That is a different fact from a run "
                                "that produced no records, and it is emphatically "
                                "not a chain that verified."
                            ),
                        )
                    ],
                )
                for spec in CHAINS
            )
        )
    return ChainReport(chains=tuple(_walk(conn, spec, keyring) for spec in CHAINS))


TAMPER_DELETE = "delete"

_TAMPER_TYPES = {"INTEGER": int, "REAL": float, "TEXT": str}


class TamperError(ValueError):
    """A tamper request that will not be carried out as asked."""


@dataclasses.dataclass(frozen=True)
class TamperSpec:
    """Which record to alter, and how. Parsed from `CHAIN:SELECTOR:OP`."""

    chain: Role
    selector: str
    field: str | None
    value: str | None
    resign: bool = False

    def __post_init__(self) -> None:
        _spec(self.chain)  # refuses an unknown chain, naming the two
        if not self.selector:
            raise TamperError(
                "a tamper spec must say which record: first, last, #N, or an id."
            )
        if (self.field is None) != (self.value is None):
            raise TamperError(
                "a field tamper needs both a field and a value; "
                f"got field={self.field!r} value={self.value!r}."
            )
        if self.field is None and self.resign:
            raise TamperError(
                "re-signing a deleted record is not a thing. Re-signing exists "
                "to show that a record whose MAC was made to verify again still "
                "breaks the chain at its successor."
            )

    @property
    def deletes(self) -> bool:
        return self.field is None

    @classmethod
    def parse(cls, text: str, *, resign: bool = False) -> TamperSpec:
        """`CHAIN:SELECTOR:FIELD=VALUE` or `CHAIN:SELECTOR:delete`."""
        parts = str(text).split(":", 2)
        if len(parts) != 3:
            raise TamperError(
                f"tamper spec {text!r} is not CHAIN:SELECTOR:OP — for example "
                "'declaration:first:horizon=9.5', 'verdict:#3:mac=" + "0" * 64 + "' "
                f"or 'verdict:last:{TAMPER_DELETE}'."
            )
        chain, selector, op = parts
        if chain not in {spec.role for spec in CHAINS} | {
            spec.table for spec in CHAINS
        }:
            raise TamperError(
                f"tamper spec {text!r} names chain {chain!r}; the chains are "
                + ", ".join(f"{s.table} ({s.role})" for s in CHAINS)
                + "."
            )
        role = next(
            s.role for s in CHAINS if chain in (s.role, s.table)
        )
        if op == TAMPER_DELETE:
            return cls(
                chain=role,
                selector=selector,
                field=None,
                value=None,
                resign=resign,
            )
        if "=" not in op:
            raise TamperError(
                f"tamper spec {text!r} ends in {op!r}, which is neither "
                f"FIELD=VALUE nor {TAMPER_DELETE!r}."
            )
        field, _, value = op.partition("=")
        if not field:
            raise TamperError(f"tamper spec {text!r} names no field before '='.")
        return cls(chain=role, selector=selector, field=field, value=value, resign=resign)


@dataclasses.dataclass(frozen=True)
class TamperReport:
    """What was changed, where, and in which copy. **Not** a verdict."""

    source: Path
    copy: Path
    chain: Role
    kind: str
    record_id: str
    seq: int
    field: str | None
    before: object
    after: object
    resigned: bool

    def describe(self) -> str:
        if self.field is None:
            what = f"deleted the {self.kind} record"
        else:
            what = f"set {self.field} {self.before!r} -> {self.after!r}"
            if self.resigned:
                what += ", and re-signed the record so its MAC verifies again"
        return (
            f"tampered {self.copy} (a copy of {self.source}): "
            f"{self.chain} chain, record [{self.record_id}] (seq {self.seq}) — "
            f"{what}."
        )


def _select(records: list, spec: ChainSpec, selector: str):
    """The one record a selector names, or a `TamperError` naming what is there."""
    if selector == "first":
        return records[0]
    if selector == "last":
        return records[-1]
    if selector.startswith("#"):
        try:
            index = int(selector[1:])
        except ValueError:
            raise TamperError(
                f"selector {selector!r} is not a position; write #0, #1, ..."
            ) from None
        if not -len(records) <= index < len(records):
            raise TamperError(
                f"selector {selector!r} is out of range: this chain holds "
                f"{len(records)} {spec.kind} record(s)."
            )
        return records[index]
    for record in records:
        if _record_id(record, spec) == selector:
            return record
    raise TamperError(
        f"this artifact holds no {' or '.join(spec.kinds)} with "
        f"{'/'.join(r.id_field for r in spec.records)}={selector!r}. "
        f"The first few are: {[_record_id(r, spec) for r in records[:5]]}."
    )


def _row_key(conn: sqlite3.Connection, spec: ChainSpec, record_id: str) -> int:
    """The surrogate key of one record's row (issue #55)."""
    key = store.node_key(conn, record_id)
    if key is None:
        raise TamperError(
            f"this artifact holds no node with id {record_id!r}, so there is no "
            f"{spec.kind} row to alter."
        )
    return key


def _column_type(conn: sqlite3.Connection, table: str, column: str) -> str:
    """The declared type of a column, or a `TamperError` naming the columns."""
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()  # noqa: S608
    columns = {str(row["name"]): str(row["type"]).upper() for row in rows}
    if column not in columns:
        raise TamperError(
            f"the {table} table has no column {column!r}; it has "
            f"{sorted(columns)}."
        )
    return columns[column]


def tamper(
    artifact: str | os.PathLike[str],
    out: str | os.PathLike[str],
    spec: TamperSpec | str,
    *,
    keyring: Keyring | None = None,
    resign: bool = False,
) -> TamperReport:
    """Alter exactly one record in a **copy** of an artifact. Never in place."""
    source = Path(artifact)
    copy = Path(out)
    if not source.exists():
        raise TamperError(f"{source}: no such artifact. Nothing was copied.")
    if copy.resolve() == source.resolve():
        raise TamperError(
            f"{copy} is the artifact itself. A tamper is never applied in "
            "place: the artifact under audit is the evidence, and a tool that "
            "edits it destroys the thing it was pointed at."
        )
    if copy.exists():
        raise TamperError(
            f"{copy} already exists. Refusing to overwrite it — the one file "
            "this tool writes is a new copy, so that nothing it is pointed at "
            "can be lost by pointing it at the wrong path."
        )

    if isinstance(spec, str):
        spec = TamperSpec.parse(spec, resign=resign)
    elif resign:
        spec = dataclasses.replace(spec, resign=True)

    chain_spec = _spec(spec.chain)
    copy.write_bytes(source.read_bytes())

    conn = store.connect(copy)
    try:
        records = read_chain_records(conn, chain_spec)
        if not records:
            raise TamperError(
                f"{source} holds no {' or '.join(chain_spec.kinds)} to tamper "
                "with. A demonstration on an empty chain would demonstrate "
                "nothing."
            )
        record = _select(records, chain_spec, spec.selector)
        record_spec = chain_spec.spec_for(record)
        record_id = str(getattr(record, record_spec.id_field))
        seq = int(record.seq)
        row_key = _row_key(conn, chain_spec, record_id)

        if spec.deletes:
            before = record_id
            conn.execute(
                f"DELETE FROM {record_spec.table} "  # noqa: S608
                f"WHERE {record_spec.key_column} = ?",
                (row_key,),
            )
            after: object = None
            field = None
        else:
            field = str(spec.field)
            declared = _column_type(conn, record_spec.table, field)
            cast = _TAMPER_TYPES.get(declared)
            if cast is None:
                raise TamperError(
                    f"{record_spec.table}.{field} is a {declared} column, and a "
                    "value for one cannot be given as text. The fields this "
                    f"tool can set are the {sorted(_TAMPER_TYPES)} ones."
                )
            try:
                after = cast(str(spec.value))
            except ValueError:
                raise TamperError(
                    f"{spec.value!r} is not a value for "
                    f"{record_spec.table}.{field}, which is {declared}."
                ) from None
            row = conn.execute(
                f"SELECT {field} AS v FROM {record_spec.table} "  # noqa: S608
                f"WHERE {record_spec.key_column} = ?",
                (row_key,),
            ).fetchone()
            before = None if row is None else row["v"]
            conn.execute(
                f"UPDATE {record_spec.table} SET {field} = ? "  # noqa: S608
                f"WHERE {record_spec.key_column} = ?",
                (after, row_key),
            )

        resigned = False
        if spec.resign:
            if keyring is None:
                raise TamperError(
                    "re-signing needs the keyring the records were signed "
                    "under, and none was given. There is no key to invent here: "
                    "a MAC under made-up material would fail for the wrong "
                    "reason and prove nothing."
                )
            conn.commit()
            altered = _select(
                read_chain_records(conn, chain_spec), chain_spec, record_id
            )
            resign_key = keyring.key(chain_spec.role)
            if store.get_meta(conn, META_CHAIN_FORMAT) == CHAIN_FORMAT_V2:
                size_text = store.get_meta(conn, META_EPOCH_RECORDS)
                try:
                    size = int(size_text) if size_text is not None else 0
                    if size <= 0:
                        raise ValueError
                except (ValueError, TypeError):
                    raise TamperError(
                        f"this chain is {CHAIN_FORMAT_V2} but the artifact "
                        f"states no usable {META_EPOCH_RECORDS!r} "
                        f"({size_text!r}): the epoch key cannot be determined, "
                        "so re-signing is refused rather than done under a "
                        "guessed key."
                    )
                resign_key = Key(
                    role=chain_spec.role,
                    material=epoch_key_material(
                        resign_key.material, int(altered.seq) // size
                    ),
                )
            fresh = sign(altered, resign_key)
            conn.execute(
                f"UPDATE {record_spec.table} SET {MAC_FIELD} = ? "  # noqa: S608
                f"WHERE {record_spec.key_column} = ?",
                (fresh, row_key),
            )
            resigned = True

        conn.commit()
    except Exception:
        conn.close()
        copy.unlink(missing_ok=True)
        raise
    else:
        conn.close()

    return TamperReport(
        source=source,
        copy=copy,
        chain=chain_spec.role,
        kind=record_spec.kind,
        record_id=record_id,
        seq=seq,
        field=field,
        before=before,
        after=after,
        resigned=resigned,
    )
