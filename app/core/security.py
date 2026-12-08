import hmac

from cryptography.fernet import Fernet, InvalidToken


def constant_time_equals(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())


class SecretBox:
    """Fernet-based encryption for credentials stored in the database."""

    def __init__(self, key: str):
        if not key:
            raise ValueError("SECRET_KEY is not configured")
        self._fernet = Fernet(key.encode())

    def encrypt(self, plaintext: str) -> str:
        return self._fernet.encrypt(plaintext.encode()).decode()

    def decrypt(self, token: str) -> str:
        try:
            return self._fernet.decrypt(token.encode()).decode()
        except InvalidToken as exc:
            raise ValueError("cannot decrypt secret (wrong SECRET_KEY?)") from exc
