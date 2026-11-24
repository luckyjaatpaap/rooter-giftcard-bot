import hmac
import logging
from pathlib import Path
from typing import Optional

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
                    "Set VOUCHER_ENCRYPTION_KEY in Railway Variables before production!",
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
