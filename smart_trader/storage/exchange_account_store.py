"""交易所账户仓储（exchange_accounts 表）

- 只写 `exchange_accounts`，不碰策略配置 / 账本；
- Key/Secret 写入即加密，读取接口只返回 `api_key_hint`；
- `credentials()` 是唯一的解密入口，仅供运行期构建交易所客户端；
- 更新使用 `version` 乐观锁；账户类型创建后不可修改。
"""

import secrets
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import insert, select, text, update
from sqlalchemy.engine import Connection
from sqlalchemy.exc import IntegrityError

from smart_trader.exceptions import ErrorCode, SmartTraderError
from smart_trader.exchange.account_crypto import SecretCipher, mask_secret
from smart_trader.model import (
    ExchangeAccountStatus,
    ExchangeAccountType,
    ExchangeName,
)
from smart_trader.storage import schema
from smart_trader.storage.engine import create_engine_for_path
from smart_trader.storage.records import ExchangeAccountRow


def _now() -> str:
    return datetime.now(UTC).isoformat()


class ExchangeAccountStoreError(SmartTraderError):
    """账户仓储错误基类"""


class ExchangeAccountNotFoundError(ExchangeAccountStoreError):
    def __init__(self, account_id: str):
        super().__init__(
            ErrorCode.EXCHANGE_ACCOUNT_NOT_FOUND,
            f"交易所账户不存在: {account_id}",
        )
        self.account_id = account_id


class ExchangeAccountNameExistsError(ExchangeAccountStoreError):
    def __init__(self, name: str):
        super().__init__(
            ErrorCode.EXCHANGE_ACCOUNT_NAME_EXISTS,
            f"交易所账户名称已存在: {name}",
        )
        self.name = name


class ExchangeAccountVersionConflictError(ExchangeAccountStoreError):
    def __init__(self, account_id: str, expected: int, actual: int):
        super().__init__(
            ErrorCode.EXCHANGE_ACCOUNT_VERSION_CONFLICT,
            f"交易所账户 {account_id} 版本冲突: 期望 {expected}, 当前 {actual}",
        )
        self.account_id = account_id
        self.expected = expected
        self.actual = actual


class ExchangeAccountInvalidError(ExchangeAccountStoreError):
    def __init__(self, message: str):
        super().__init__(ErrorCode.EXCHANGE_ACCOUNT_INVALID, message)


class ExchangeAccountStore:
    """交易所账户的读写仓储"""

    def __init__(self, db_path: str, cipher: SecretCipher | None):
        self._engine = create_engine_for_path(db_path)
        self._cipher = cipher
        with self._engine.connect() as conn:
            self._require_table(conn)

    @staticmethod
    def _require_table(conn: Connection) -> None:
        existing = conn.execute(
            text(
                "SELECT name FROM sqlite_master "
                "WHERE type='table' AND name='exchange_accounts'"
            )
        ).scalar_one_or_none()
        if existing is None:
            raise ValueError(
                "exchange_accounts 表不存在; 请执行 "
                "scripts/migrations/011_add_exchange_accounts.py <db_path>"
            )

    def close(self) -> None:
        self._engine.dispose()

    # ---- 写 ----

    def create(
        self,
        *,
        name: str,
        account_type: ExchangeAccountType,
        api_key: str | None = None,
        api_secret: str | None = None,
        paper_initial_balance: float = 10000.0,
        paper_fee_rate: float = 0.0005,
        paper_slippage_rate: float = 0.0,
        enabled: bool = True,
        created_by: str = "web",
        account_id: str | None = None,
    ) -> ExchangeAccountRow:
        """新建账户; live/demo 必须同时提供 Key/Secret"""
        clean_name = name.strip()
        if not clean_name:
            raise ExchangeAccountInvalidError("账户名称不能为空")
        key_cipher, secret_cipher, hint = self._prepare_credentials(
            account_type, api_key, api_secret
        )
        now = _now()
        row = ExchangeAccountRow(
            id=account_id or f"ACC{secrets.token_hex(nbytes=5)}",
            name=clean_name,
            exchange=ExchangeName.BINANCE,
            account_type=account_type,
            api_key_encrypted=key_cipher,
            api_secret_encrypted=secret_cipher,
            api_key_hint=hint,
            enabled=enabled,
            status=ExchangeAccountStatus.UNVALIDATED,
            paper_initial_balance=paper_initial_balance,
            paper_fee_rate=paper_fee_rate,
            paper_slippage_rate=paper_slippage_rate,
            version=1,
            created_by=created_by or "web",
            updated_by=created_by or "web",
            created_at=now,
            updated_at=now,
        )
        try:
            with self._engine.begin() as conn:
                conn.execute(
                    insert(schema.exchange_accounts).values(
                        **row.model_dump(mode="json")
                    )
                )
        except IntegrityError as exc:
            raise ExchangeAccountNameExistsError(clean_name) from exc
        return row

    def update(
        self,
        account_id: str,
        *,
        expected_version: int,
        name: str | None = None,
        api_key: str | None = None,
        api_secret: str | None = None,
        enabled: bool | None = None,
        paper_initial_balance: float | None = None,
        paper_fee_rate: float | None = None,
        paper_slippage_rate: float | None = None,
        updated_by: str = "web",
    ) -> ExchangeAccountRow:
        """更新账户; 密钥留空表示保留旧值，只填一个则拒绝"""
        current = self.get(account_id)
        if current is None:
            raise ExchangeAccountNotFoundError(account_id)
        if current.version != expected_version:
            raise ExchangeAccountVersionConflictError(
                account_id, expected_version, current.version
            )

        changes: dict[str, Any] = {}
        if name is not None:
            clean_name = name.strip()
            if not clean_name:
                raise ExchangeAccountInvalidError("账户名称不能为空")
            changes["name"] = clean_name
        if enabled is not None:
            changes["enabled"] = enabled
        if current.account_type is ExchangeAccountType.PAPER:
            if paper_initial_balance is not None:
                changes["paper_initial_balance"] = paper_initial_balance
            if paper_fee_rate is not None:
                changes["paper_fee_rate"] = paper_fee_rate
            if paper_slippage_rate is not None:
                changes["paper_slippage_rate"] = paper_slippage_rate
            if api_key or api_secret:
                raise ExchangeAccountInvalidError("模拟盘账户不需要 API Key")
        elif (api_key or "").strip() or (api_secret or "").strip():
            key_cipher, secret_cipher, hint = self._prepare_credentials(
                current.account_type, api_key, api_secret
            )
            changes["api_key_encrypted"] = key_cipher
            changes["api_secret_encrypted"] = secret_cipher
            changes["api_key_hint"] = hint
            # 凭据变化后旧的验证结果不再可信
            changes["status"] = ExchangeAccountStatus.UNVALIDATED.value
            changes["last_validated_at"] = None
            changes["validation_error"] = None

        changes.update(
            {
                "version": current.version + 1,
                "updated_by": updated_by or "web",
                "updated_at": _now(),
            }
        )
        try:
            with self._engine.begin() as conn:
                conn.execute(
                    update(schema.exchange_accounts)
                    .where(schema.exchange_accounts.c.id == account_id)
                    .values(**changes)
                )
        except IntegrityError as exc:
            raise ExchangeAccountNameExistsError(
                str(changes.get("name", current.name))
            ) from exc
        updated = self.get(account_id)
        if updated is None:
            raise ExchangeAccountNotFoundError(account_id)
        return updated

    def set_validation(
        self,
        account_id: str,
        status: ExchangeAccountStatus,
        *,
        error: str | None = None,
        checked_at: str | None = None,
    ) -> None:
        """回写连接测试结果（系统动作, 不递增用户版本号）"""
        with self._engine.begin() as conn:
            conn.execute(
                update(schema.exchange_accounts)
                .where(schema.exchange_accounts.c.id == account_id)
                .values(
                    status=status.value,
                    last_validated_at=checked_at or _now(),
                    validation_error=error,
                    updated_at=_now(),
                )
            )

    # ---- 读 ----

    def get(self, account_id: str) -> ExchangeAccountRow | None:
        with self._engine.connect() as conn:
            row = (
                conn.execute(
                    select(schema.exchange_accounts).where(
                        schema.exchange_accounts.c.id == account_id
                    )
                )
                .mappings()
                .first()
            )
        return None if row is None else ExchangeAccountRow.model_validate(dict(row))

    def get_by_name(self, name: str) -> ExchangeAccountRow | None:
        with self._engine.connect() as conn:
            row = (
                conn.execute(
                    select(schema.exchange_accounts).where(
                        schema.exchange_accounts.c.name == name.strip()
                    )
                )
                .mappings()
                .first()
            )
        return None if row is None else ExchangeAccountRow.model_validate(dict(row))

    def list(self) -> list[ExchangeAccountRow]:
        with self._engine.connect() as conn:
            rows = (
                conn.execute(
                    select(schema.exchange_accounts).order_by(
                        schema.exchange_accounts.c.name
                    )
                )
                .mappings()
                .all()
            )
        return [ExchangeAccountRow.model_validate(dict(row)) for row in rows]

    def credentials(self, account_id: str) -> tuple[str, str]:
        """解密账户凭据; 仅运行期构建客户端使用

        @raise ExchangeAccountInvalidError: 账户不存在 / 是 paper / 缺少主密钥或密文
        """
        row = self.get(account_id)
        if row is None:
            raise ExchangeAccountNotFoundError(account_id)
        if row.account_type is ExchangeAccountType.PAPER:
            raise ExchangeAccountInvalidError("模拟盘账户没有 API Key")
        if self._cipher is None:
            raise ExchangeAccountInvalidError(
                "SMART_TRADER_SECRET_KEY 未配置, 无法解密交易所账户密钥"
            )
        if not row.api_key_encrypted or not row.api_secret_encrypted:
            raise ExchangeAccountInvalidError("账户缺少 API Key/Secret 密文")
        return (
            self._cipher.decrypt(row.api_key_encrypted),
            self._cipher.decrypt(row.api_secret_encrypted),
        )

    # ---- 内部 ----

    def _prepare_credentials(
        self,
        account_type: ExchangeAccountType,
        api_key: str | None,
        api_secret: str | None,
    ) -> tuple[str | None, str | None, str]:
        if account_type is ExchangeAccountType.PAPER:
            if api_key or api_secret:
                raise ExchangeAccountInvalidError("模拟盘账户不需要 API Key")
            return None, None, ""
        key = (api_key or "").strip()
        secret = (api_secret or "").strip()
        if not key or not secret:
            raise ExchangeAccountInvalidError(
                "实盘/Demo 账户必须同时提供 API Key 与 API Secret"
            )
        if self._cipher is None:
            raise ExchangeAccountInvalidError(
                "SMART_TRADER_SECRET_KEY 未配置, 无法加密交易所账户密钥"
            )
        return (
            self._cipher.encrypt(key),
            self._cipher.encrypt(secret),
            mask_secret(key),
        )
