"""账户密钥加解密与掩码测试"""

import pytest

from smart_trader.exchange.account_crypto import (
    SecretCipher,
    SecretCipherError,
    cipher_from_env,
    mask_secret,
)


def test_encrypt_decrypt_roundtrip():
    cipher = SecretCipher("master-key-for-tests")

    token = cipher.encrypt("api-secret-value")

    assert token != "api-secret-value", "密文不得等于明文"
    assert cipher.decrypt(token) == "api-secret-value"


def test_different_master_key_cannot_decrypt():
    token = SecretCipher("key-a").encrypt("secret")

    with pytest.raises(SecretCipherError, match="SMART_TRADER_SECRET_KEY"):
        SecretCipher("key-b").decrypt(token)


def test_empty_secret_is_rejected():
    with pytest.raises(ValueError):
        SecretCipher("   ")


def test_empty_plaintext_is_rejected():
    cipher = SecretCipher("key")

    with pytest.raises(ValueError):
        cipher.encrypt("   ")


def test_cipher_from_env(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("SMART_TRADER_SECRET_KEY", raising=False)
    assert cipher_from_env() is None

    monkeypatch.setenv("SMART_TRADER_SECRET_KEY", "env-master")
    cipher = cipher_from_env()
    assert cipher is not None
    assert cipher.decrypt(cipher.encrypt("x")) == "x"


@pytest.mark.parametrize(
    "value,expected",
    [
        ("abcdefghijkl", "abcd****ijkl"),
        ("short", "****"),
        ("12345678", "****"),
        ("123456789", "1234****6789"),
    ],
)
def test_mask_secret(value: str, expected: str):
    assert mask_secret(value) == expected
