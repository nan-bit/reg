"""RFC 3161 timestamp anchoring for epoch heads. **Layer A** — part of the record."""

from __future__ import annotations

import abc
import base64
import dataclasses
import hashlib
import math
import sqlite3
import urllib.request
from typing import Sequence

from reg import store
from reg.anchor_common import (
    AnchorCheck,
    AnchorState,
    EpochAnchor,
    aggregate_findings,
    anchor_receipts as _anchor_receipts,
    load_epoch_heads,
)
from reg.commit import TSA_SCHEME, ChainHeads, Commitment

__all__ = [
    "TSA_SCHEME",
    "AnchorCheck",
    "AnchorError",
    "AnchorState",
    "EpochAnchor",
    "HttpTsaClient",
    "Rfc3161Committer",
    "TsaClient",
    "anchor_receipts",
    "verify_anchors",
]

_SHA256_OID = "2.16.840.1.101.3.4.2.1"


class AnchorError(Exception):
    """An anchor that will not be made, or a TSA exchange that failed."""


class TsaClient(abc.ABC):
    """The one timestamp request, behind an interface so tests never make it."""

    @abc.abstractmethod
    def timestamp(self, digest: bytes) -> bytes:
        """Witness `digest`; return the DER TimeStampResp."""


class HttpTsaClient(TsaClient):
    """A `TsaClient` over HTTPS to a real RFC 3161 TSA."""

    def __init__(self, url: str, *, timeout_s: float = 30.0) -> None:
        if not isinstance(url, str) or not url.startswith("https://"):
            raise AnchorError(
                f"TSA url must be an https:// URL, got {url!r}. A timestamp "
                "fetched over cleartext is fetched from whoever answered."
            )
        if (
            isinstance(timeout_s, bool)
            or not isinstance(timeout_s, (int, float))
            or not math.isfinite(timeout_s)
            or timeout_s <= 0
        ):
            raise AnchorError(f"timeout_s must be positive and finite, got {timeout_s!r}.")
        self._url = url
        self._timeout_s = float(timeout_s)

    @property
    def url(self) -> str:
        return self._url

    def timestamp(self, digest: bytes) -> bytes:
        if not isinstance(digest, bytes) or len(digest) != 32:
            raise AnchorError(
                f"a TSA witnesses a 32-byte digest, got "
                f"{type(digest).__name__} of length "
                f"{len(digest) if isinstance(digest, bytes) else '?'}."
            )
        from rfc3161_client import HashAlgorithm, TimestampRequestBuilder

        request = (
            TimestampRequestBuilder()
            .data(digest)
            .hash_algorithm(HashAlgorithm.SHA256)
            .cert_request(cert_request=True)
            .build()
        )
        http_request = urllib.request.Request(
            self._url,
            data=request.as_bytes(),
            headers={"Content-Type": "application/timestamp-query"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(http_request, timeout=self._timeout_s) as resp:
                body = resp.read()
        except Exception as exc:  # noqa: BLE001 - transport failure is transport failure
            raise AnchorError(
                f"the TSA exchange with {self._url} failed: {exc}. Refusing "
                "rather than recording a gap as an anchor."
            ) from None
        if not body:
            raise AnchorError(
                f"the TSA at {self._url} returned an empty response."
            )
        return body


def _parse_response(resp_der: bytes):
    """Parse DER into a `TimeStampResponse`, or raise `AnchorError`."""
    from rfc3161_client import decode_timestamp_response

    try:
        return decode_timestamp_response(resp_der)
    except Exception as exc:  # noqa: BLE001 - the Rust parser raises ValueError
        raise AnchorError(
            f"the TSA response does not parse as a TimeStampResp: {exc}."
        ) from None


def _check_response_is_an_anchor(response, digest: bytes) -> None:
    """Refuse a response that does not witness `digest`."""
    from rfc3161_client import PKIStatus

    if int(response.status) != int(PKIStatus.GRANTED):
        raise AnchorError(
            f"the TSA did not grant the timestamp: status "
            f"{PKIStatus(int(response.status)).name}."
        )
    imprint = response.tst_info.message_imprint
    if imprint.hash_algorithm.dotted_string != _SHA256_OID:
        raise AnchorError(
            f"the TSA answered under hash algorithm "
            f"{imprint.hash_algorithm.dotted_string}, not SHA-256 "
            f"({_SHA256_OID}). This adapter is {TSA_SCHEME}; a token under "
            "another algorithm is not its token."
        )
    if imprint.message != hashlib.sha256(digest).digest():
        raise AnchorError(
            "the TSA's messageImprint is not SHA-256 over the digest it "
            "was sent. A token over something else is not an anchor for "
            "this epoch."
        )


@dataclasses.dataclass(frozen=True)
class Rfc3161Committer:
    """The TSA `Committer`: one timestamp token per closed epoch head."""

    tsa: TsaClient
    conn: sqlite3.Connection
    tsa_name: str

    scheme: str = TSA_SCHEME

    def __post_init__(self) -> None:
        if not isinstance(self.tsa, TsaClient):
            raise AnchorError(
                f"Rfc3161Committer takes a TsaClient, got "
                f"{type(self.tsa).__name__}."
            )
        if not isinstance(self.conn, sqlite3.Connection):
            raise AnchorError(
                f"Rfc3161Committer takes a sqlite3.Connection, got "
                f"{type(self.conn).__name__}."
            )
        if not isinstance(self.tsa_name, str) or not self.tsa_name.strip():
            raise AnchorError(
                f"tsa_name={self.tsa_name!r}. The whole content of this scheme "
                "is *which third party* witnessed the heads, so a committer "
                "with no name commits nothing anybody can check."
            )
        if self.scheme != TSA_SCHEME:
            raise AnchorError(
                f"a Rfc3161Committer is {TSA_SCHEME!r}, not {self.scheme!r}. A "
                "different scheme is a different adapter, not this one with a "
                "different label on it."
            )

    def __call__(self, heads: ChainHeads) -> Commitment:
        rows = self.conn.execute(
            "SELECT chain, epoch, head FROM epoch_heads ORDER BY chain, epoch"
        ).fetchall()
        if not rows:
            raise AnchorError(
                "the artifact holds no epoch heads, so there is nothing to "
                "anchor. A commitment over zero epochs would verify and mean "
                "nothing."
            )
        tokens: list[bytes] = []
        for row in rows:
            digest = bytes(row["head"])
            if len(digest) != 32:
                raise AnchorError(
                    f"epoch {int(row['epoch'])} of the {row['chain']!r} chain "
                    f"holds a {len(digest)}-byte head. Only 32-byte heads "
                    "leave the operator boundary."
                )
            resp_der = self.tsa.timestamp(digest)
            response = _parse_response(resp_der)
            _check_response_is_an_anchor(response, digest)
            store.store_anchor_receipt(
                self.conn,
                str(row["chain"]),
                int(row["epoch"]),
                TSA_SCHEME,
                resp_der,
            )
            tokens.append(resp_der)
        return Commitment(
            scheme=self.scheme,
            witness_id=self.tsa_name,
            heads=heads,
            token=base64.b64encode(tokens[-1]).decode("ascii"),
        )


def anchor_receipts(
    conn: sqlite3.Connection, *, scheme: str = TSA_SCHEME
) -> list[tuple[str, int, bytes]]:
    """Every anchor receipt under `scheme`: `(chain, epoch, receipt DER)`."""
    return _anchor_receipts(conn, scheme=scheme)


def _load_roots(roots: Sequence[bytes]) -> list:
    """DER trust roots into `cryptography` certificates, or raise AnchorError."""
    import cryptography.x509

    loaded = []
    for i, raw in enumerate(roots):
        if not isinstance(raw, bytes) or not raw:
            raise AnchorError(
                f"trust root {i} is not non-empty bytes. A root nobody can "
                "parse anchors nothing."
            )
        try:
            loaded.append(cryptography.x509.load_der_x509_certificate(raw))
        except Exception as exc:  # noqa: BLE001 - malformed certificate
            raise AnchorError(
                f"trust root {i} does not parse as a DER certificate: {exc}."
            ) from None
    return loaded


def verify_anchors(
    conn: sqlite3.Connection, roots: Sequence[bytes]
) -> AnchorCheck:
    """Check every closed epoch's TSA anchor against the artifact it is in."""
    from rfc3161_client import PKIStatus, VerificationError, VerifierBuilder

    heads = load_epoch_heads(conn)
    if heads is None:
        return AnchorCheck(
            AnchorState.COULD_NOT_EVALUATE,
            "this artifact has no epoch_heads table.",
            scheme=TSA_SCHEME,
        )
    if not heads:
        return AnchorCheck(
            AnchorState.COULD_NOT_EVALUATE,
            "this artifact holds no epoch heads.",
            scheme=TSA_SCHEME,
        )
    receipts = {
        (chain, epoch): receipt
        for chain, epoch, receipt in anchor_receipts(conn)
    }
    if not receipts:
        return AnchorCheck(
            AnchorState.COULD_NOT_EVALUATE,
            "this artifact holds no RFC 3161 anchor receipts.",
            scheme=TSA_SCHEME,
        )

    trust_roots = _load_roots(roots) if roots else []
    import cryptography.x509

    findings: list[EpochAnchor] = []
    for chain, epoch, head in heads:
        label = f"epoch {epoch} of the {chain!r} chain"
        receipt = receipts.get((chain, epoch))
        if receipt is None:
            findings.append(
                EpochAnchor(
                    chain, epoch, AnchorState.COULD_NOT_EVALUATE,
                    f"{label} has no anchor receipt. Its witnessed-ness could "
                    "not be established, which is not the same as established "
                    "absent.",
                )
            )
            continue
        try:
            response = _parse_response(receipt)
        except AnchorError as exc:
            findings.append(
                EpochAnchor(
                    chain, epoch, AnchorState.COULD_NOT_EVALUATE,
                    f"{label}'s token does not parse: {exc} The artifact may "
                    "carry a good token this reader cannot read.",
                )
            )
            continue
        if int(response.status) != int(PKIStatus.GRANTED):
            findings.append(
                EpochAnchor(
                    chain, epoch, AnchorState.COULD_NOT_EVALUATE,
                    f"{label}'s token has status "
                    f"{PKIStatus(int(response.status)).name}, not GRANTED. A "
                    "rejection witnesses nothing.",
                )
            )
            continue
        imprint = response.tst_info.message_imprint
        if imprint.hash_algorithm.dotted_string != _SHA256_OID:
            findings.append(
                EpochAnchor(
                    chain, epoch, AnchorState.INVALID,
                    f"{label}'s token is under hash algorithm "
                    f"{imprint.hash_algorithm.dotted_string}, not SHA-256. "
                    f"This scheme is {TSA_SCHEME}.",
                )
            )
            continue
        if imprint.message != hashlib.sha256(head).digest():
            findings.append(
                EpochAnchor(
                    chain, epoch, AnchorState.INVALID,
                    f"{label}'s token does not name this artifact's epoch "
                    "head: its messageImprint is not SHA-256 over this "
                    "artifact's head. The head, the token, or the receipt row "
                    "is not the one that was anchored.",
                )
            )
            continue
        if not trust_roots:
            findings.append(
                EpochAnchor(
                    chain, epoch, AnchorState.COULD_NOT_EVALUATE,
                    f"{label}'s token names this artifact's epoch head, but "
                    "no TSA trust roots were offered, so its signature was "
                    "not checked. An unchecked token is not a checked one.",
                )
            )
            continue
        builder = VerifierBuilder()
        for cert_der in response.signed_data.certificates:
            try:
                builder = builder.add_intermediate_certificate(
                    cryptography.x509.load_der_x509_certificate(cert_der)
                )
            except Exception:  # noqa: BLE001 - one bad embedded cert, keep going
                continue
        for root in trust_roots:
            builder = builder.add_root_certificate(root)
        try:
            builder.build().verify(response, hashlib.sha256(head).digest())
        except VerificationError as exc:
            findings.append(
                EpochAnchor(
                    chain, epoch, AnchorState.INVALID,
                    f"{label}'s token signature does not verify: {exc}",
                )
            )
            continue
        except Exception as exc:  # noqa: BLE001 - verifier refused the input
            findings.append(
                EpochAnchor(
                    chain, epoch, AnchorState.COULD_NOT_EVALUATE,
                    f"{label}'s token could not be verified: {exc}",
                )
            )
            continue
        findings.append(
            EpochAnchor(
                chain, epoch, AnchorState.VALID,
                f"{label}'s head was witnessed at "
                f"{response.tst_info.gen_time.isoformat()} under policy "
                f"{response.tst_info.policy.dotted_string}.",
            )
        )

    return aggregate_findings(
        findings,
        scheme=TSA_SCHEME,
        valid_reason=(
            f"{len(findings)} epoch heads witnessed, every token naming this "
            "artifact's head and chaining to a supplied root."
        ),
    )
