"""Payload canonicalisation, signature verification, and the mock out-of-band (step-up) channel.

In the web app the signing key lives in the browser: a non-extractable ECDSA P-256 key made with
WebCrypto, used only after the mock biometric prompt passes. The backend never sees it.
`MockDevice` is the same thing in Python, for tests and scripts.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature, encode_dss_signature

from backend.shared.config import PAYLOAD_TTL_S
from backend.shared.money import fmt, to_cents


def canonical(obj) -> str:
    """Sorted keys, no whitespace, numbers as JSON floats. The exact string that is signed."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def payload_hash(payload_canonical: str) -> str:
    return hashlib.sha256(payload_canonical.encode()).hexdigest()


def build_payload(session_id: str, customer_id: str, drafts: list[dict], step_up: bool,
                  ttl_seconds: int = PAYLOAD_TTL_S) -> dict:
    """Amounts go in as strings with 2 decimals ("50.00"), never floats (docs/security.md)."""
    now = int(time.time())
    drafts = [{**d, "amount": fmt(to_cents(d["amount"]))} for d in drafts]
    return {"session_id": session_id, "customer_id": customer_id, "drafts": drafts, "step_up_required": step_up,
            "nonce": secrets.token_hex(12), "issued_at": now, "expires_at": now + ttl_seconds}


def load_public_key(spki_b64: str) -> ec.EllipticCurvePublicKey:
    key = serialization.load_der_public_key(base64.b64decode(spki_b64))
    if not isinstance(key, ec.EllipticCurvePublicKey) or key.curve.name != "secp256r1":
        raise ValueError("device key must be ECDSA P-256")
    return key


def verify(public_key: ec.EllipticCurvePublicKey, payload_canonical: str, signature_b64: str) -> bool:
    """Signature is raw r||s (64 bytes), the format WebCrypto produces."""
    try:
        raw = base64.b64decode(signature_b64)
        if len(raw) != 64:
            return False
        der = encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))
        public_key.verify(der, payload_canonical.encode(), ec.ECDSA(hashes.SHA256()))
        return True
    except (InvalidSignature, ValueError):
        return False


class MockDevice:
    """Python stand-in for the browser device key (used by tests)."""

    def __init__(self, device_id: str = "DEVICE-TEST"):
        self.device_id = device_id
        self._key = ec.generate_private_key(ec.SECP256R1())

    def public_key_b64(self) -> str:
        return base64.b64encode(self._key.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)).decode()

    def sign(self, payload_canonical: str, biometric_passed: bool) -> str:
        if not biometric_passed:
            raise PermissionError("Biometric check failed; key stays locked")
        r, s = decode_dss_signature(self._key.sign(payload_canonical.encode(), ec.ECDSA(hashes.SHA256())))
        return base64.b64encode(r.to_bytes(32, "big") + s.to_bytes(32, "big")).decode()


class OtpService:
    """Out-of-band step-up (mock hardware token / SMS): one-time codes only. The gateway turns a correct code
    into an approval token stored in its own table. Pending codes stay in memory (a restart fails closed)."""

    def __init__(self):
        self._codes: dict[str, str] = {}

    def send(self, session_id: str) -> str:
        code = f"{secrets.randbelow(10**6):06d}"
        self._codes[session_id] = code
        return code

    def discard(self, session_id: str) -> None:
        """Forget a pending code (the payload it belonged to was replaced)."""
        self._codes.pop(session_id, None)

    def verify(self, session_id: str, code: str) -> bool:
        expected = self._codes.get(session_id)
        if not code or expected is None or not hmac.compare_digest(expected, code):
            return False
        del self._codes[session_id]
        return True
