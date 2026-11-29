"""Passphrase encryption of backup bundles (spec §7.1, ADR 0007).

An encrypted bundle is an ordinary bundle wrapped in the `age <https://age-encryption.org/v1>`_
format with a passphrase (scrypt) recipient. Anyone with the passphrase can also open it with the
standard ``age`` or ``rage`` tools: ``age -d backup.usmp > plain.usmp``. Nothing here implements
cryptography itself; it calls pyrage, the Python binding of the Rust ``age`` implementation.

pyrage is an optional extra (``pip install 'usmp-protocol[encryption]'``). Recognising an
encrypted file works without it; encrypting or decrypting raises :class:`EncryptionUnavailable`.

The passphrase is never stored, logged or put in an error message.
"""

import importlib.util
from pathlib import Path
from types import ModuleType

AGE_MAGIC = b"age-encryption.org/v1\n"
"""The first bytes of every age file. Plain bundles are ZIP files and start with ``PK``."""

MIN_PASSPHRASE = 8


INSTALL_HINT = "pipx install 'usmp-protocol[encryption]'"


class DecryptionError(Exception):
    """The passphrase is wrong, or the encrypted file is damaged."""


class EncryptionUnavailable(Exception):
    """Encrypted backups are not installed (the optional pyrage dependency is missing)."""


def available() -> bool:
    """True if encrypted backups can be written and read here."""
    return importlib.util.find_spec("pyrage") is not None


def require() -> None:
    """Raise :class:`EncryptionUnavailable` with how to install it, if it is missing."""
    if not available():
        raise EncryptionUnavailable(f"encrypted backups are not installed: {INSTALL_HINT}")


def _pyrage() -> ModuleType:
    require()
    import pyrage  # type: ignore[import-untyped]

    module: ModuleType = pyrage
    return module


def is_encrypted_bytes(head: bytes) -> bool:
    return head.startswith(AGE_MAGIC)


def is_encrypted(path: Path) -> bool:
    """True if the file at ``path`` is age-encrypted. Raises ``OSError`` if it cannot be read."""
    with Path(path).open("rb") as fh:
        return is_encrypted_bytes(fh.read(len(AGE_MAGIC)))


def check_passphrase(passphrase: str) -> None:
    """Refuse passphrases too short to protect a whole calendar."""
    if len(passphrase) < MIN_PASSPHRASE:
        raise ValueError(f"use a passphrase of at least {MIN_PASSPHRASE} characters")


def encrypt(data: bytes, passphrase: str) -> bytes:
    check_passphrase(passphrase)
    pyrage = _pyrage()
    result: bytes = pyrage.passphrase.encrypt(data, passphrase)
    return result


def decrypt(data: bytes, passphrase: str) -> bytes:
    pyrage = _pyrage()
    try:
        result: bytes = pyrage.passphrase.decrypt(data, passphrase)
    except pyrage.DecryptError as exc:
        raise DecryptionError("wrong passphrase, or the backup is damaged") from exc
    return result


__all__ = [
    "AGE_MAGIC",
    "INSTALL_HINT",
    "MIN_PASSPHRASE",
    "DecryptionError",
    "EncryptionUnavailable",
    "available",
    "check_passphrase",
    "decrypt",
    "encrypt",
    "is_encrypted",
    "is_encrypted_bytes",
    "require",
]
