"""交易所账户密钥加解密

- 主密钥来自 `SMART_TRADER_SECRET_KEY`，与账本 DB 分离；
- 使用 Fernet（AES128-CBC + HMAC）加密，密文才能落库；
- 只提供加解密与掩码，不提供任何日志输出，避免密钥片段进入日志系统。
"""

import base64
import hashlib
import os

from cryptography.fernet import Fernet, InvalidToken

_SECRET_ENV = "SMART_TRADER_SECRET_KEY"
_MASK_PREFIX = 4
_MASK_SUFFIX = 4


class SecretCipherError(ValueError):
    """密钥加解密失败（主密钥不匹配 / 密文损坏）"""


def _fernet_key(secret: str) -> bytes:
    """把任意长度的主密钥派生为 Fernet 要求的 32 字节 urlsafe base64 key"""
    digest = hashlib.sha256(secret.encode("utf-8")).digest()
    return base64.urlsafe_b64encode(digest)


class SecretCipher:
    """账户密钥加解密器"""

    def __init__(self, secret: str):
        value = secret.strip()
        if not value:
            raise ValueError(f"{_SECRET_ENV} 不能为空")
        self._fernet = Fernet(_fernet_key(value))

    def encrypt(self, value: str) -> str:
        """明文 → 密文; 空值拒绝（密钥必须由调用方显式提供）"""
        text = value.strip()
        if not text:
            raise ValueError("待加密的密钥不能为空")
        return self._fernet.encrypt(text.encode("utf-8")).decode("utf-8")

    def decrypt(self, token: str) -> str:
        """密文 → 明文

        @raise SecretCipherError: 主密钥不匹配或密文损坏
        """
        try:
            return self._fernet.decrypt(token.encode("utf-8")).decode("utf-8")
        except InvalidToken as exc:
            raise SecretCipherError(
                "密钥解密失败: SMART_TRADER_SECRET_KEY 与密文不匹配或密文已损坏"
            ) from exc


def cipher_from_env() -> SecretCipher | None:
    """从环境变量读取主密钥; 未配置返回 None（paper 账户不需要）"""
    secret = os.environ.get(_SECRET_ENV, "")
    return SecretCipher(secret) if secret.strip() else None


def mask_secret(value: str) -> str:
    """密钥掩码: 前 4 + **** + 后 4; 过短时全部隐藏"""
    text = value.strip()
    if len(text) <= _MASK_PREFIX + _MASK_SUFFIX:
        return "****"
    return f"{text[:_MASK_PREFIX]}****{text[-_MASK_SUFFIX:]}"
