"""Rekor v2 transparency-log anchoring for epoch heads. **Layer A** — part of the record."""

from __future__ import annotations

import abc
import base64
import dataclasses
import hashlib
import json
import math
import sqlite3
import urllib.request
from pathlib import Path
from typing import Callable

from reg import store
from reg.anchor_common import (
    AnchorCheck,
    AnchorState,
    EpochAnchor,
    aggregate_findings,
    anchor_receipts as _anchor_receipts,
    load_epoch_heads,
)
from reg.commit import REKOR_SCHEME, ChainHeads, Commitment

__all__ = [
    "REKOR_SCHEME",
    "AnchorCheck",
    "AnchorState",
    "EpochAnchor",
    "HttpRekorClient",
    "PinnedLogKey",
    "RekorClient",
    "RekorError",
    "RekorV2Committer",
    "anchor_receipts",
    "pin_log_key",
    "verify_anchors",
]

_STATEMENT_TYPE = "https://in-toto.io/Statement/v1"
_PREDICATE_TYPE = "https://reg.dev/attestations/epoch-head/v1"
_PAYLOAD_TYPE = "application/vnd.in-toto+json"

_ENTRY_KIND = "hashedrekord"
_ENTRY_API_VERSION = "0.0.2"

_KEYRING_ALGORITHMS = frozenset(
    {
        "PKIX_RSA_PKCS1V15_2048_SHA256",
        "PKIX_RSA_PKCS1V15_3072_SHA256",
        "PKIX_RSA_PKCS1V15_4096_SHA256",
        "PKIX_ECDSA_P256_SHA_256",
        "PKIX_ECDSA_P384_SHA_384",
        "PKIX_ECDSA_P521_SHA_512",
        "PKIX_ED25519",
    }
)


class RekorError(Exception):
    """An anchor that will not be made, or a log exchange that failed."""


class _CannotCheck(RekorError):
    """The anchor check could not run, as opposed to failing."""


def _canonical(obj: object) -> bytes:
    """Canonical JSON: sorted keys, no whitespace. Deterministic bytes for"""
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _statement_bytes(chain: str, epoch: int, head: bytes) -> bytes:
    """The in-toto v1 statement naming one epoch head, as canonical bytes."""
    return _canonical(
        {
            "_type": _STATEMENT_TYPE,
            "predicateType": _PREDICATE_TYPE,
            "subject": [{"name": "epoch-head", "digest": {"sha256": head.hex()}}],
            "predicate": {
                "chain": chain,
                "epoch": epoch,
                "epochHead": head.hex(),
                "commitmentScheme": REKOR_SCHEME,
            },
        }
    )


def _pae(payload_type: str, payload: bytes) -> bytes:
    """The DSSE Pre-Authentication Encoding over a payload type and payload."""
    return (
        b"DSSEv1 "
        + str(len(payload_type)).encode("ascii")
        + b" "
        + payload_type.encode("ascii")
        + b" "
        + str(len(payload)).encode("ascii")
        + b" "
        + payload
    )


def _sign_envelope(statement: bytes) -> tuple[bytes, bytes, bytes]:
    """Sign a statement's PAE with an ephemeral ECDSA P-256 key."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.serialization import (
        Encoding,
        PublicFormat,
    )

    private_key = ec.generate_private_key(ec.SECP256R1())
    pae = _pae(_PAYLOAD_TYPE, statement)
    signature = private_key.sign(pae, ec.ECDSA(hashes.SHA256()))
    public_der = private_key.public_key().public_bytes(
        Encoding.DER, PublicFormat.SubjectPublicKeyInfo
    )
    envelope = _canonical(
        {
            "payload": base64.b64encode(statement).decode("ascii"),
            "payloadType": _PAYLOAD_TYPE,
            "signatures": [{"sig": base64.b64encode(signature).decode("ascii")}],
        }
    )
    return envelope, signature, public_der


def _entry_request(digest: bytes, signature: bytes, public_der: bytes) -> bytes:
    """The Rekor v2 `CreateEntryRequest` for one envelope, as JSON bytes."""
    from sigstore_models.common import v1 as common_v1
    from sigstore_models.rekor import v2 as rekor_v2

    request = rekor_v2.entry.CreateEntryRequest(
        hashed_rekord_request_v002=rekor_v2.hashedrekord.HashedRekordRequestV002(
            # ProtoBytes takes base64 on the way in and gives raw bytes back.
            digest=base64.b64encode(digest).decode("ascii"),
            signature=rekor_v2.verifier.Signature(
                content=base64.b64encode(signature).decode("ascii"),
                verifier=rekor_v2.verifier.Verifier(
                    public_key=rekor_v2.verifier.PublicKey(
                        raw_bytes=base64.b64encode(public_der).decode("ascii")
                    ),
                    key_details=common_v1.PublicKeyDetails.PKIX_ECDSA_P256_SHA_256,
                ),
            ),
        )
    )
    return request.to_json().encode("utf-8")


class RekorClient(abc.ABC):
    """The one log submission, behind an interface so tests never make it."""

    @property
    @abc.abstractmethod
    def base_url(self) -> str:
        """The log's base URL, e.g. `https://rekor.sigstore.dev`."""

    @abc.abstractmethod
    def submit(self, request: bytes) -> bytes:
        """Submit one entry request; return the entry response body."""


class HttpRekorClient(RekorClient):
    """A `RekorClient` over HTTPS to a real Rekor v2 log."""

    def __init__(self, url: str, *, timeout_s: float = 120.0) -> None:
        if not isinstance(url, str) or not url.startswith("https://"):
            raise RekorError(
                f"Rekor url must be an https:// URL, got {url!r}. An entry "
                "submitted over cleartext is submitted to whoever answered."
            )
        if (
            isinstance(timeout_s, bool)
            or not isinstance(timeout_s, (int, float))
            or not math.isfinite(timeout_s)
            or timeout_s <= 0
        ):
            raise RekorError(f"timeout_s must be positive and finite, got {timeout_s!r}.")
        self._url = url.rstrip("/")
        self._timeout_s = float(timeout_s)

    @property
    def base_url(self) -> str:
        return self._url

    def submit(self, request: bytes) -> bytes:
        if not isinstance(request, bytes) or not request:
            raise RekorError(
                "a Rekor submission is non-empty request JSON, got "
                f"{type(request).__name__}."
            )
        http_request = urllib.request.Request(
            f"{self._url}/api/v2/log/entries",
            data=request,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(http_request, timeout=self._timeout_s) as resp:
                body = resp.read()
        except Exception as exc:  # noqa: BLE001 - transport failure is transport failure
            raise RekorError(
                f"the Rekor exchange with {self._url} failed: {exc}. Refusing "
                "rather than recording a gap as an anchor."
            ) from None
        if not body:
            raise RekorError(f"the Rekor log at {self._url} returned an empty response.")
        return body


@dataclasses.dataclass(frozen=True)
class PinnedLogKey:
    """A transparency log's checkpoint key, pinned at anchor time."""

    base_url: str
    operator: str | None
    key_id_hex: str
    public_key_der: bytes
    key_details: str


def pin_log_key(base_url: str, *, tuf_url: str | None = None) -> PinnedLogKey:
    """Pin a Rekor v2 log's checkpoint key from the TUF trusted root."""
    from sigstore._internal.tuf import DEFAULT_TUF_URL, TrustUpdater
    from sigstore_models.trustroot import v1 as trustroot_v1

    if not isinstance(base_url, str) or not base_url.startswith("https://"):
        raise RekorError(
            f"cannot pin a log key for {base_url!r}: not an https:// URL."
        )
    try:
        updater = TrustUpdater(tuf_url or DEFAULT_TUF_URL)
        path = updater.get_trusted_root_path()
    except Exception as exc:  # noqa: BLE001 - TUF fetch failed
        raise RekorError(
            f"the TUF trusted root could not be fetched: {exc}. Without it "
            "there is no key to pin, and an unpinned anchor is refused."
        ) from None
    try:
        root = trustroot_v1.TrustedRoot.from_json(Path(path).read_bytes())
    except Exception as exc:  # noqa: BLE001 - malformed trusted root
        raise RekorError(
            f"the fetched trusted root does not parse: {exc}."
        ) from None
    want = base_url.rstrip("/")
    for tlog in root.tlogs:
        if tlog.base_url.rstrip("/") != want:
            continue
        public_key = tlog.public_key
        if not public_key.raw_bytes:
            continue
        key_id = tlog.checkpoint_key_id or tlog.log_id
        return PinnedLogKey(
            base_url=tlog.base_url,
            operator=tlog.operator,
            key_id_hex=key_id.key_id.hex(),
            public_key_der=public_key.raw_bytes,
            key_details=public_key.key_details.name,
        )
    raise RekorError(
        f"the TUF trusted root names no transparency log at {base_url!r}. "
        "Refusing: a receipt for a log nobody can name is a receipt nobody "
        "can check."
    )


def _parse_entry(response: bytes):
    """Parse a log response into sigstore's `TransparencyLogEntry`."""
    from sigstore.models import TransparencyLogEntry
    from sigstore_models.rekor.v1 import TransparencyLogEntry as _Inner

    try:
        payload = json.loads(response)
    except (ValueError, UnicodeDecodeError) as exc:
        raise RekorError(f"the log response is not JSON: {exc}.") from None
    if not isinstance(payload, dict):
        raise RekorError(
            "the log response is not a JSON object, so it is not a "
            "TransparencyLogEntry."
        )
    try:
        return TransparencyLogEntry(_Inner.from_dict(payload))
    except Exception as exc:  # noqa: BLE001 - pydantic validation
        raise RekorError(
            f"the log response does not parse as a TransparencyLogEntry: {exc}."
        ) from None


def _entry_digest(entry) -> bytes:
    """The hashedrekord digest the log stored for this entry."""
    from sigstore_models.rekor import v2 as rekor_v2

    body = entry._inner.canonicalized_body
    try:
        stored = rekor_v2.entry.Entry.from_json(body)
    except Exception as exc:  # noqa: BLE001 - pydantic validation
        raise RekorError(
            f"the entry's canonicalized body does not parse: {exc}."
        ) from None
    if stored.kind != _ENTRY_KIND or stored.api_version != _ENTRY_API_VERSION:
        raise _CannotCheck(
            f"the entry is kind {stored.kind!r} version "
            f"{stored.api_version!r}, not {_ENTRY_KIND!r} "
            f"{_ENTRY_API_VERSION!r}. This reader was built for one kind, "
            "and the client specification says to fail gracefully on any "
            "other."
        )
    record = stored.spec.hashed_rekord_v002
    if record is None:  # pragma: no cover - the kind check above excludes this
        raise RekorError("the entry has no hashedrekord v0.0.2 body.")
    from sigstore_models.common import v1 as common_v1

    if record.data.algorithm != common_v1.HashAlgorithm.SHA2_256:
        raise RekorError(
            f"the entry's digest is under {record.data.algorithm}, not "
            "SHA2_256. This adapter submits SHA-256 and reads SHA-256."
        )
    return record.data.digest


def _check_entry_binds_envelope(entry, envelope: bytes, head: bytes) -> None:
    """Refuse an entry that is not an anchor for this epoch's head."""
    digest = _entry_digest(entry)
    try:
        envelope_doc = json.loads(envelope)
    except (ValueError, UnicodeDecodeError) as exc:
        raise RekorError(f"the receipt's envelope is not JSON: {exc}.") from None
    if not isinstance(envelope_doc, dict):
        raise RekorError("the receipt's envelope is not a JSON object.")
    try:
        payload = base64.b64decode(envelope_doc["payload"], validate=True)
        payload_type = envelope_doc["payloadType"]
        signature = base64.b64decode(
            envelope_doc["signatures"][0]["sig"], validate=True
        )
    except (KeyError, IndexError, ValueError, TypeError) as exc:
        raise RekorError(
            f"the receipt's envelope is not a DSSE envelope: {exc}."
        ) from None
    if payload_type != _PAYLOAD_TYPE:
        raise RekorError(
            f"the envelope's payload type is {payload_type!r}, not "
            f"{_PAYLOAD_TYPE!r}."
        )
    if digest != hashlib.sha256(_pae(payload_type, payload)).digest():
        raise RekorError(
            "the entry's digest is not SHA-256 over this receipt's envelope. "
            "The envelope, the entry, or the receipt row is not the one that "
            "was anchored."
        )
    try:
        statement = json.loads(payload)
    except (ValueError, UnicodeDecodeError) as exc:
        raise RekorError(f"the envelope's payload is not JSON: {exc}.") from None
    if (
        not isinstance(statement, dict)
        or statement.get("_type") != _STATEMENT_TYPE
        or statement.get("predicateType") != _PREDICATE_TYPE
    ):
        raise RekorError(
            "the envelope does not carry this adapter's in-toto statement."
        )
    subjects = statement.get("subject")
    if (
        not isinstance(subjects, list)
        or not subjects
        or not isinstance(subjects[0], dict)
        or subjects[0].get("digest", {}).get("sha256") != head.hex()
    ):
        raise RekorError(
            "the envelope's statement does not name this artifact's epoch "
            "head. The head, the envelope, or the receipt row is not the one "
            "that was anchored."
        )
    _check_envelope_signature(entry, signature, _pae(payload_type, payload))


def _check_envelope_signature(entry, signature: bytes, pae: bytes) -> None:
    """The envelope's signature verifies against the entry's verifier key."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.serialization import load_der_public_key
    from sigstore_models.common import v1 as common_v1

    body = entry._inner.canonicalized_body
    from sigstore_models.rekor import v2 as rekor_v2

    stored = rekor_v2.entry.Entry.from_json(body)
    verifier = stored.spec.hashed_rekord_v002.signature.verifier
    if verifier.public_key is None or verifier.public_key.raw_bytes is None:
        raise RekorError(
            "the entry's verifier is not a raw public key. This adapter "
            "submits raw-key verifiers and reads raw-key verifiers."
        )
    if (
        verifier.key_details
        != common_v1.PublicKeyDetails.PKIX_ECDSA_P256_SHA_256
    ):
        raise RekorError(
            f"the entry's verifier key is {verifier.key_details}, not "
            "PKIX_ECDSA_P256_SHA_256. This adapter submits ECDSA P-256 and "
            "reads ECDSA P-256."
        )
    try:
        public_key = load_der_public_key(verifier.public_key.raw_bytes)
    except Exception as exc:  # noqa: BLE001 - malformed key
        raise RekorError(
            f"the entry's verifier key does not parse: {exc}."
        ) from None
    if not isinstance(public_key, ec.EllipticCurvePublicKey):
        raise RekorError("the entry's verifier key is not an EC public key.")
    try:
        public_key.verify(signature, pae, ec.ECDSA(hashes.SHA256()))
    except InvalidSignature as exc:
        raise RekorError(
            "the envelope's signature does not verify against the entry's "
            "verifier key."
        ) from None


def _check_inclusion_proof(entry) -> None:
    """The inclusion proof chains the entry's leaf to its root hash."""
    from sigstore._internal.merkle import verify_merkle_inclusion
    from sigstore.errors import VerificationError

    try:
        verify_merkle_inclusion(entry)
    except VerificationError as exc:
        raise RekorError(
            f"the entry's inclusion proof does not chain to its root hash: "
            f"{exc}"
        ) from None


def _check_checkpoint(entry, log_key: PinnedLogKey) -> None:
    """The checkpoint signature verifies against the pinned log key."""
    from sigstore._internal.rekor.checkpoint import verify_checkpoint
    from sigstore._internal.trust import Keyring, RekorKeyring
    from sigstore.errors import VerificationError
    from sigstore_models.common import v1 as common_v1

    try:
        key_details = common_v1.PublicKeyDetails[log_key.key_details]
    except KeyError as exc:  # defensive: _pinned_key_from_receipt checks this
        raise _CannotCheck(
            f"the pinned log key names an unknown algorithm "
            f"{log_key.key_details!r}."
        ) from None
    if key_details.name not in _KEYRING_ALGORITHMS:
        raise _CannotCheck(
            f"the pinned log key is {key_details}, which this reader cannot "
            "verify signatures against."
        )
    try:
        public_key = common_v1.PublicKey(
            # ProtoBytes takes base64 on the way in.
            raw_bytes=base64.b64encode(log_key.public_key_der).decode("ascii"),
            key_details=key_details,
        )
        keyring = RekorKeyring(Keyring([public_key]))
    except Exception as exc:  # noqa: BLE001 - malformed key
        raise _CannotCheck(
            f"the pinned log key does not parse: {exc}."
        ) from None
    try:
        verify_checkpoint(keyring, entry)
    except VerificationError as exc:
        raise RekorError(
            f"the entry's checkpoint does not verify against the pinned log "
            f"key: {exc}"
        ) from None


@dataclasses.dataclass(frozen=True)
class RekorV2Committer:
    """The Rekor `Committer`: one log entry per closed epoch head."""

    rekor: RekorClient
    conn: sqlite3.Connection
    rekor_name: str
    key_pinner: Callable[[str], PinnedLogKey] = pin_log_key

    scheme: str = REKOR_SCHEME

    def __post_init__(self) -> None:
        if not isinstance(self.rekor, RekorClient):
            raise RekorError(
                f"RekorV2Committer takes a RekorClient, got "
                f"{type(self.rekor).__name__}."
            )
        if not isinstance(self.conn, sqlite3.Connection):
            raise RekorError(
                f"RekorV2Committer takes a sqlite3.Connection, got "
                f"{type(self.conn).__name__}."
            )
        if not isinstance(self.rekor_name, str) or not self.rekor_name.strip():
            raise RekorError(
                f"rekor_name={self.rekor_name!r}. The whole content of this "
                "scheme is *which transparency log* the heads were published "
                "to, so a committer with no name commits nothing anybody can "
                "check."
            )
        if not callable(self.key_pinner):
            raise RekorError(
                f"key_pinner={self.key_pinner!r} is not callable."
            )
        if self.scheme != REKOR_SCHEME:
            raise RekorError(
                f"a RekorV2Committer is {REKOR_SCHEME!r}, not {self.scheme!r}. "
                "A different scheme is a different adapter, not this one with "
                "a different label on it."
            )

    def __call__(self, heads: ChainHeads) -> Commitment:
        rows = self.conn.execute(
            "SELECT chain, epoch, head FROM epoch_heads ORDER BY chain, epoch"
        ).fetchall()
        if not rows:
            raise RekorError(
                "the artifact holds no epoch heads, so there is nothing to "
                "anchor. A commitment over zero epochs would verify and mean "
                "nothing."
            )
        log_key = self.key_pinner(self.rekor.base_url)
        receipts: list[bytes] = []
        for row in rows:
            chain = str(row["chain"])
            epoch = int(row["epoch"])
            head = bytes(row["head"])
            if len(head) != 32:
                raise RekorError(
                    f"epoch {epoch} of the {chain!r} chain holds a "
                    f"{len(head)}-byte head. Only 32-byte heads leave the "
                    "operator boundary."
                )
            receipt = self._anchor_one(chain, epoch, head, log_key)
            receipts.append(receipt)
        return Commitment(
            scheme=self.scheme,
            witness_id=self.rekor_name,
            heads=heads,
            token=base64.b64encode(receipts[-1]).decode("ascii"),
        )

    def _anchor_one(
        self, chain: str, epoch: int, head: bytes, log_key: PinnedLogKey
    ) -> bytes:
        """Anchor one epoch head: submit, verify the response, persist."""
        statement = _statement_bytes(chain, epoch, head)
        envelope, signature, public_der = _sign_envelope(statement)
        digest = hashlib.sha256(_pae(_PAYLOAD_TYPE, statement)).digest()
        request = _entry_request(digest, signature, public_der)
        response = self.rekor.submit(request)
        entry = _parse_entry(response)
        _check_entry_binds_envelope(entry, envelope, head)
        _check_inclusion_proof(entry)
        _check_checkpoint(entry, log_key)
        receipt = _canonical(
            {
                "scheme": REKOR_SCHEME,
                "entry": json.loads(response),
                "envelope": base64.b64encode(envelope).decode("ascii"),
                "log": {
                    "base_url": log_key.base_url,
                    "operator": log_key.operator,
                    "key_id": log_key.key_id_hex,
                    "public_key_der": base64.b64encode(
                        log_key.public_key_der
                    ).decode("ascii"),
                    "key_details": log_key.key_details,
                },
            }
        )
        store.store_anchor_receipt(self.conn, chain, epoch, REKOR_SCHEME, receipt)
        return receipt


def anchor_receipts(
    conn: sqlite3.Connection, *, scheme: str = REKOR_SCHEME
) -> list[tuple[str, int, bytes]]:
    """Every anchor receipt under `scheme`: `(chain, epoch, receipt JSON)`."""
    return _anchor_receipts(conn, scheme=scheme)


def _pinned_key_from_receipt(receipt: dict) -> PinnedLogKey:
    """The log key a receipt pins, or raise."""
    from sigstore_models.common import v1 as common_v1

    log = receipt.get("log")
    if not isinstance(log, dict):
        raise _CannotCheck("the receipt pins no log key.")
    try:
        public_key_der = base64.b64decode(log["public_key_der"], validate=True)
        key = PinnedLogKey(
            base_url=str(log["base_url"]),
            operator=log.get("operator"),
            key_id_hex=str(log["key_id"]),
            public_key_der=public_key_der,
            key_details=str(log["key_details"]),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise _CannotCheck(
            f"the receipt's pinned log key is malformed: {exc}."
        ) from None
    if not key.public_key_der or not key.key_id_hex or not key.key_details:
        raise _CannotCheck("the receipt's pinned log key is incomplete.")
    if key.operator is not None and not isinstance(key.operator, str):
        raise _CannotCheck("the receipt's pinned log key operator is not a string.")
    try:
        common_v1.PublicKeyDetails[key.key_details]
    except KeyError as exc:
        raise _CannotCheck(
            f"the pinned log key names an unknown algorithm "
            f"{key.key_details!r}."
        ) from None
    return key


def verify_anchors(conn: sqlite3.Connection) -> AnchorCheck:
    """Check every closed epoch's Rekor anchor against the artifact it is in."""
    heads = load_epoch_heads(conn)
    if heads is None:
        return AnchorCheck(
            AnchorState.COULD_NOT_EVALUATE,
            "this artifact has no epoch_heads table.",
            scheme=REKOR_SCHEME,
        )
    if not heads:
        return AnchorCheck(
            AnchorState.COULD_NOT_EVALUATE,
            "this artifact holds no epoch heads.",
            scheme=REKOR_SCHEME,
        )
    receipts = {
        (chain, epoch): receipt
        for chain, epoch, receipt in anchor_receipts(conn)
    }
    if not receipts:
        return AnchorCheck(
            AnchorState.COULD_NOT_EVALUATE,
            "this artifact holds no Rekor anchor receipts.",
            scheme=REKOR_SCHEME,
        )

    findings: list[EpochAnchor] = []
    for chain, epoch, head in heads:
        label = f"epoch {epoch} of the {chain!r} chain"
        receipt_bytes = receipts.get((chain, epoch))
        if receipt_bytes is None:
            findings.append(
                EpochAnchor(
                    chain,
                    epoch,
                    AnchorState.COULD_NOT_EVALUATE,
                    f"{label} has no Rekor receipt. Its published-ness could "
                    "not be established, which is not the same as established "
                    "absent.",
                )
            )
            continue
        try:
            receipt = json.loads(receipt_bytes)
            if not isinstance(receipt, dict) or receipt.get("scheme") != REKOR_SCHEME:
                raise RekorError("not a Rekor anchor receipt.")
            entry = _parse_entry(_canonical(receipt["entry"]))
            envelope = base64.b64decode(receipt["envelope"], validate=True)
            log_key = _pinned_key_from_receipt(receipt)
        except (ValueError, UnicodeDecodeError, KeyError, TypeError) as exc:
            findings.append(
                EpochAnchor(
                    chain,
                    epoch,
                    AnchorState.COULD_NOT_EVALUATE,
                    f"{label}'s receipt does not parse: {exc} The artifact "
                    "may carry a good receipt this reader cannot read.",
                )
            )
            continue
        except RekorError as exc:
            findings.append(
                EpochAnchor(
                    chain,
                    epoch,
                    AnchorState.COULD_NOT_EVALUATE,
                    f"{label}'s receipt does not parse: {exc} The artifact "
                    "may carry a good receipt this reader cannot read.",
                )
            )
            continue
        try:
            _check_entry_binds_envelope(entry, envelope, head)
            _check_inclusion_proof(entry)
            _check_checkpoint(entry, log_key)
        except _CannotCheck as exc:
            findings.append(
                EpochAnchor(
                    chain,
                    epoch,
                    AnchorState.COULD_NOT_EVALUATE,
                    f"{label}: {exc}",
                )
            )
            continue
        except RekorError as exc:
            findings.append(
                EpochAnchor(
                    chain, epoch, AnchorState.INVALID, f"{label}: {exc}"
                )
            )
            continue
        findings.append(
            EpochAnchor(
                chain,
                epoch,
                AnchorState.VALID,
                f"{label}'s head was published to {log_key.base_url} under "
                f"log key {log_key.key_id_hex[:16]}….",
            )
        )

    return aggregate_findings(
        findings,
        scheme=REKOR_SCHEME,
        valid_reason=(
            f"{len(findings)} epoch heads published, every entry naming this "
            "artifact's head and chaining to a checkpoint signed by the pinned "
            "log key."
        ),
    )
