"""Single-operator authentication primitives for DutyFlow.

Kept free of third-party dependencies: PBKDF2-HMAC-SHA256 password hashes and
safe redirect handling only. Session storage lives in app.sessions.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import secrets
from typing import Any, Optional
from urllib.parse import urlsplit

PBKDF2_ALGORITHM = "pbkdf2_sha256"
PBKDF2_ITERATIONS = 600_000
PBKDF2_SALT_BYTES = 16
PBKDF2_DK_BYTES = 32
MIN_PASSWORD_LENGTH = 12


def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64decode(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def hash_password(password: str, *, iterations: int = PBKDF2_ITERATIONS) -> str:
    """Return a self-describing PBKDF2 hash: pbkdf2_sha256:iterations:salt:hash.

    Colons (not dollar signs) keep the value safe inside Docker Compose env
    files and shell environments without escaping.
    """
    if not password:
        raise ValueError("password must not be empty")
    if iterations < 100_000:
        raise ValueError("iterations must be at least 100000")
    salt = secrets.token_bytes(PBKDF2_SALT_BYTES)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, iterations, dklen=PBKDF2_DK_BYTES
    )
    return f"{PBKDF2_ALGORITHM}:{iterations}:{_b64encode(salt)}:{_b64encode(digest)}"


def verify_password(password: str, encoded: str) -> bool:
    """Constant-time verification; malformed or empty hashes fail closed."""
    if not password or not encoded:
        return False
    try:
        parts = encoded.split(":")
        if len(parts) != 4:
            return False
        algorithm, iter_raw, salt_raw, digest_raw = parts
        if algorithm != PBKDF2_ALGORITHM:
            return False
        iterations = int(iter_raw)
        if iterations < 100_000 or iterations > 2_000_000:
            return False
        salt = _b64decode(salt_raw)
        expected = _b64decode(digest_raw)
    except (ValueError, TypeError, binascii.Error):
        return False
    if len(salt) < 8 or len(expected) < 16:
        return False
    actual = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, iterations, dklen=len(expected)
    )
    return hmac.compare_digest(actual, expected)


def password_fingerprint(encoded: str) -> str:
    """Short fingerprint stored with a session so password rotation revokes it."""
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:16]


def safe_next(value: Optional[str]) -> str:
    """Only allow same-origin absolute paths as post-login redirect targets."""
    if not value:
        return "/"
    candidate = value.strip()
    if not candidate or len(candidate) > 512:
        return "/"
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in candidate):
        return "/"
    if "\\" in candidate:
        return "/"
    if not candidate.startswith("/") or candidate.startswith("//"):
        return "/"
    try:
        parsed = urlsplit(candidate)
    except ValueError:
        return "/"
    if parsed.scheme or parsed.netloc:
        return "/"
    if not parsed.path.startswith("/") or parsed.path.startswith("//"):
        return "/"
    if parsed.path in ("/login", "/logout"):
        return "/"
    target = parsed.path
    if parsed.query:
        target += "?" + parsed.query
    return target


def auth_config_issue(settings: Any) -> Optional[str]:
    """Return a human-readable configuration problem, or None when login is usable."""
    username = getattr(settings, "admin_username", "") or ""
    password_hash = getattr(settings, "admin_password_hash", "") or ""
    if not username:
        return "ADMIN_USERNAME is not configured"
    if not password_hash:
        return "ADMIN_PASSWORD_HASH is not configured"
    if not password_hash.startswith(PBKDF2_ALGORITHM + ":"):
        return "ADMIN_PASSWORD_HASH has an unsupported format"
    return None
