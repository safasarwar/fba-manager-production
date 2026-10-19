"""Password hashing (argon2id) and password policy."""

from __future__ import annotations

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

# OWASP minimum recommended argon2id parameters (19 MiB, 2 iterations, 1 lane). Stored hashes
# embed their parameters, so raising these later only needs check_needs_rehash on next login.
_hasher = PasswordHasher(time_cost=2, memory_cost=19 * 1024, parallelism=1)

# Verified when the username does not exist, so unknown and known users take the same time.
_DUMMY_HASH = _hasher.hash("timing-equaliser-not-a-real-password")

MAX_LENGTH = 256
_COMMON = {
    "password1234", "123456789012", "qwertyuiop12", "letmein12345", "welcome12345",
    "administrator", "passwordpassword", "iloveyou1234", "changeme1234", "amazonamazon",
}


class PasswordPolicyError(ValueError):
    pass


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(stored_hash: str | None, password: str) -> bool:
    """Constant-work verification. A None hash (unknown/inactive user) always returns False."""
    try:
        return _hasher.verify(stored_hash or _DUMMY_HASH, password) and stored_hash is not None
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def needs_rehash(stored_hash: str) -> bool:
    return _hasher.check_needs_rehash(stored_hash)


def validate_new_password(password: str, username: str, min_length: int) -> None:
    if len(password) < min_length:
        raise PasswordPolicyError(f"Password must be at least {min_length} characters")
    if len(password) > MAX_LENGTH:
        raise PasswordPolicyError(f"Password must be at most {MAX_LENGTH} characters")
    lowered = password.lower()
    if lowered in _COMMON or username.lower() in lowered:
        raise PasswordPolicyError("Password is too common or contains the username")
    if len(set(password)) < 6:
        raise PasswordPolicyError("Password is too repetitive")
