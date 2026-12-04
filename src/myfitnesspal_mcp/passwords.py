import base64
import hashlib
import hmac
import secrets
import threading
import time

SCRYPT_N = 2**15
SCRYPT_R = 8
SCRYPT_P = 1
_MAXMEM = 64 * 1024 * 1024
MIN_PASSWORD_LENGTH = 12


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    derived = _scrypt(password, salt, SCRYPT_N, SCRYPT_R, SCRYPT_P)
    return "$".join(
        [
            "scrypt",
            str(SCRYPT_N),
            str(SCRYPT_R),
            str(SCRYPT_P),
            _b64(salt),
            _b64(derived),
        ]
    )


def verify_password(password: str, encoded: str) -> bool:
    try:
        scheme, n, r, p, salt, expected = encoded.split("$")
        if scheme != "scrypt":
            return False
        derived = _scrypt(password, _unb64(salt), int(n), int(r), int(p))
        return hmac.compare_digest(derived, _unb64(expected))
    except (ValueError, TypeError):
        return False


def is_password_hash(encoded: str) -> bool:
    parts = encoded.split("$")
    return len(parts) == 6 and parts[0] == "scrypt"


def _scrypt(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    return hashlib.scrypt(
        password.encode(), salt=salt, n=n, r=r, p=p, maxmem=_MAXMEM, dklen=32
    )


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode()


def _unb64(text: str) -> bytes:
    return base64.b64decode(text.encode(), validate=True)


class LoginThrottle:
    """Locks the login form after repeated wrong passwords, doubling the wait
    each time. It counts failures for the whole server, not per address: there
    is one account, and the client address behind a proxy can be forged."""

    def __init__(
        self,
        *,
        free_attempts: int = 5,
        base_delay: float = 30.0,
        max_delay: float = 900.0,
        clock=time.monotonic,
    ):
        self.free_attempts = free_attempts
        self.base_delay = base_delay
        self.max_delay = max_delay
        self._clock = clock
        self._lock = threading.Lock()
        self._failures = 0
        self._locked_until = 0.0

    def seconds_locked(self) -> int:
        with self._lock:
            return max(0, int(self._locked_until - self._clock() + 0.999))

    def record_failure(self) -> None:
        with self._lock:
            self._failures += 1
            extra = self._failures - self.free_attempts
            if extra >= 0:
                delay = min(self.base_delay * 2 ** min(extra, 20), self.max_delay)
                self._locked_until = self._clock() + delay

    def record_success(self) -> None:
        with self._lock:
            self._failures = 0
            self._locked_until = 0.0
