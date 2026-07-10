"""
HMAC SHA256 verification for inbound webhooks (Day 7 / Day 13).

Shopify and Meta both sign webhook payloads with an HMAC over the raw
request body, keyed by a per-integration secret. Verification must run
against the *raw* bytes before any JSON parsing — parsing first and
re-serializing to verify is a common bug that silently breaks on
whitespace/key-order differences and would let unsigned payloads through
on any parse quirk.
"""
from __future__ import annotations

import base64
import hashlib
import hmac


def verify_shopify_hmac(raw_body: bytes, received_hmac_b64: str, webhook_secret: str) -> bool:
    """
    Shopify sends the signature base64-encoded in the
    X-Shopify-Hmac-Sha256 header. Returns True only on exact match.
    """
    if not webhook_secret or not received_hmac_b64:
        return False

    computed = hmac.new(
        key=webhook_secret.encode("utf-8"),
        msg=raw_body,
        digestmod=hashlib.sha256,
    ).digest()
    computed_b64 = base64.b64encode(computed).decode("utf-8")

    # constant-time comparison — a naive `==` leaks timing information
    # that can be used to forge a valid signature byte-by-byte.
    return hmac.compare_digest(computed_b64, received_hmac_b64)


def verify_meta_hmac(raw_body: bytes, received_signature_header: str, app_secret: str) -> bool:
    """
    Meta (WhatsApp Cloud API / Graph API) sends `sha256=<hex digest>` in
    the X-Hub-Signature-256 header.
    """
    if not app_secret or not received_signature_header:
        return False
    if not received_signature_header.startswith("sha256="):
        return False

    received_hex = received_signature_header.removeprefix("sha256=")
    computed_hex = hmac.new(
        key=app_secret.encode("utf-8"),
        msg=raw_body,
        digestmod=hashlib.sha256,
    ).hexdigest()

    return hmac.compare_digest(computed_hex, received_hex)
