import hashlib
import hmac
import logging
import time
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

from cryptography.fernet import Fernet, InvalidToken

logger = logging.getLogger(__name__)


class SecretCipher:
    """Fernet (AES-128-CBC + HMAC-SHA256) encryption for voucher codes, PINs, and sessions."""

    def __init__(self, key_str: str, fallback_key_file: Path):
        if key_str:
            key_bytes = key_str.strip().encode("utf-8")
            self._fernet = Fernet(key_bytes)
        else:
            fallback_key_file.parent.mkdir(parents=True, exist_ok=True)
            if fallback_key_file.is_file():
                key_bytes = fallback_key_file.read_bytes().strip()
            else:
                key_bytes = Fernet.generate_key()
                fallback_key_file.write_bytes(key_bytes)
                try:
                    fallback_key_file.chmod(0o600)
                except Exception:
                    pass
                logger.warning(
                    "VOUCHER_ENCRYPTION_KEY not set in env; generated local key at %s. "
                    "Set VOUCHER_ENCRYPTION_KEY in .env before production!",
                    fallback_key_file,
                )
            self._fernet = Fernet(key_bytes)

    def encrypt(self, plaintext: Optional[str]) -> Optional[str]:
        if plaintext is None or plaintext == "":
            return None
        return self._fernet.encrypt(plaintext.encode("utf-8")).decode("utf-8")

    def decrypt(self, ciphertext: Optional[str]) -> Optional[str]:
        if ciphertext is None or ciphertext == "":
            return None
        try:
            return self._fernet.decrypt(ciphertext.encode("utf-8")).decode("utf-8")
        except InvalidToken:
            logger.error("Failed to decrypt stored secret (key mismatch or corrupted data)")
            return None


def verify_api_secret(provided: Optional[str], expected: str) -> bool:
    if not expected or not provided:
        return False
    return hmac.compare_digest(provided.strip(), expected.strip())


def sign_webhook_payload(
    raw_body: bytes,
    secret: str,
    timestamp: Optional[int] = None,
) -> tuple[str, str]:
    """Returns (timestamp_str, 'sha256=<hex>') for replay-safe HMAC-SHA256 verification in NestJS."""
    ts = str(int(timestamp if timestamp is not None else time.time()))
    msg = f"{ts}.".encode("utf-8") + raw_body
    digest = hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()
    return ts, f"sha256={digest}"


def verify_webhook_signature(
    raw_body: bytes,
    secret: str,
    timestamp_header: Optional[str],
    signature_header: Optional[str],
    max_age_seconds: int = 300,
) -> bool:
    """Verifies HMAC-SHA256 signature with replay-window protection."""
    if not secret or not timestamp_header or not signature_header:
        return False
    try:
        ts_int = int(timestamp_header.strip())
    except ValueError:
        return False
    if abs(int(time.time()) - ts_int) > max_age_seconds:
        return False
    _, expected_sig = sign_webhook_payload(raw_body, secret, timestamp=ts_int)
    return hmac.compare_digest(expected_sig, signature_header.strip())


def validate_webhook_url(
    url: Optional[str],
    allowed_hosts: tuple[str, ...] = (),
) -> Optional[str]:
    """Prevents SSRF attacks on callback_url by enforcing http/https and optional host allowlist."""
    if not url or not url.strip():
        return None
    clean = url.strip()
    parsed = urlparse(clean)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("callback_url must be a valid http:// or https:// URL")
    host = parsed.hostname.lower()
    if host in ("169.254.169.254", "metadata.google.internal", "0.0.0.0"):
        raise ValueError("Restricted metadata/wildcard hosts are forbidden in callback_url")
    if allowed_hosts and host not in allowed_hosts:
        raise ValueError(
            f"callback_url host '{host}' is not in ALLOWED_WEBHOOK_HOSTS ({', '.join(allowed_hosts)})"
        )
    return clean


def mask_secret(value: Optional[str], visible_tail: int = 4) -> str:
    """Masks sensitive strings before logging."""
    if not value:
        return ""
    if len(value) <= visible_tail:
        return "*" * len(value)
    return ("*" * (len(value) - visible_tail)) + value[-visible_tail:]
