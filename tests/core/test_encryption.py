import pytest

from usmp.core import encryption

PASSPHRASE = "correct horse battery"  # noqa: S105 - test value


def test_round_trip() -> None:
    sealed = encryption.encrypt(b"PK data", PASSPHRASE)

    assert encryption.is_encrypted_bytes(sealed)
    assert encryption.decrypt(sealed, PASSPHRASE) == b"PK data"


def test_without_pyrage_encrypted_files_are_recognised_but_not_opened(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sealed = encryption.encrypt(b"PK data", PASSPHRASE)
    monkeypatch.setattr("importlib.util.find_spec", lambda name: None)

    assert not encryption.available()
    assert encryption.is_encrypted_bytes(sealed)
    with pytest.raises(encryption.EncryptionUnavailable, match=r"usmp-protocol\[encryption\]"):
        encryption.decrypt(sealed, PASSPHRASE)
    with pytest.raises(encryption.EncryptionUnavailable):
        encryption.encrypt(b"PK data", PASSPHRASE)
