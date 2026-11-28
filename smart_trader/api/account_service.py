"""交易所账户 API 服务：视图转换 / 创建 / 更新 / 连接测试 / 引用护栏"""

from datetime import UTC, datetime

from smart_trader.api.schemas import (
    ExchangeAccountCreateRequest,
    ExchangeAccountTestView,
    ExchangeAccountUpdateRequest,
    ExchangeAccountView,
)
from smart_trader.exceptions import ErrorCode, SmartTraderError
from smart_trader.exchange.binance.binance_exchange import create_binance_exchange
from smart_trader.model import ExchangeAccountStatus, ExchangeAccountType
from smart_trader.storage.config_store import ConfigStore
from smart_trader.storage.exchange_account_store import (
    ExchangeAccountInvalidError,
    ExchangeAccountNotFoundError,
    ExchangeAccountStore,
)
from smart_trader.storage.records import ExchangeAccountRow
from smart_trader.strategy.config_payload import StrategyConfigPayload


class ExchangeAccountInUseError(SmartTraderError):
    """账户被策略配置引用，禁止停用"""

    def __init__(self, account_id: str):
        super().__init__(
            ErrorCode.EXCHANGE_ACCOUNT_IN_USE,
            f"交易所账户 {account_id} 正被策略配置引用; 请先迁移相关策略",
        )
        self.account_id = account_id


def account_view(row: ExchangeAccountRow) -> ExchangeAccountView:
    """记录 → 视图；不包含任何密钥字段"""
    return ExchangeAccountView(
        id=row.id,
        name=row.name,
        exchange=row.exchange,
        account_type=row.account_type,
        api_key_hint=row.api_key_hint,
        enabled=row.enabled,
        status=row.status,
        last_validated_at=row.last_validated_at,
        validation_error=row.validation_error,
        paper_initial_balance=row.paper_initial_balance,
        paper_fee_rate=row.paper_fee_rate,
        paper_slippage_rate=row.paper_slippage_rate,
        version=row.version,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def list_account_views(store: ExchangeAccountStore) -> list[ExchangeAccountView]:
    return [account_view(row) for row in store.list()]


def get_account_view(
    store: ExchangeAccountStore, account_id: str
) -> ExchangeAccountView | None:
    row = store.get(account_id)
    return None if row is None else account_view(row)


def create_account(
    store: ExchangeAccountStore, request: ExchangeAccountCreateRequest
) -> ExchangeAccountView:
    row = store.create(
        name=request.name,
        account_type=request.account_type,
        api_key=_clean_secret(request.api_key),
        api_secret=_clean_secret(request.api_secret),
        paper_initial_balance=request.paper_initial_balance,
        paper_fee_rate=request.paper_fee_rate,
        paper_slippage_rate=request.paper_slippage_rate,
        enabled=request.enabled,
    )
    return account_view(row)


def update_account(
    store: ExchangeAccountStore,
    config_store: ConfigStore,
    account_id: str,
    request: ExchangeAccountUpdateRequest,
) -> ExchangeAccountView:
    if request.enabled is False and _is_referenced(config_store, account_id):
        raise ExchangeAccountInUseError(account_id)
    row = store.update(
        account_id,
        expected_version=request.expected_version,
        name=request.name,
        api_key=_clean_secret(request.api_key),
        api_secret=_clean_secret(request.api_secret),
        enabled=request.enabled,
        paper_initial_balance=request.paper_initial_balance,
        paper_fee_rate=request.paper_fee_rate,
        paper_slippage_rate=request.paper_slippage_rate,
    )
    return account_view(row)


def test_account(
    store: ExchangeAccountStore, account_id: str
) -> ExchangeAccountTestView:
    """连接测试: paper 直接 valid; live/demo 调 balance 验证鉴权"""
    row = store.get(account_id)
    if row is None:
        raise ExchangeAccountNotFoundError(account_id)
    checked_at = datetime.now(UTC).isoformat()
    if row.account_type is ExchangeAccountType.PAPER:
        store.set_validation(
            account_id, ExchangeAccountStatus.VALID, checked_at=checked_at
        )
        return ExchangeAccountTestView(
            account_id=account_id,
            status=ExchangeAccountStatus.VALID,
            message="模拟盘无需连接交易所",
            checked_at=checked_at,
        )
    try:
        api_key, api_secret = store.credentials(account_id)
        exchange = create_binance_exchange(
            api_key,
            api_secret,
            row.account_type is ExchangeAccountType.DEMO,
        )
        exchange.balance("USDT")
    except Exception as exc:  # noqa: BLE001 - 连接测试失败必须回写状态, 不抛 500
        message = _safe_error(exc, store, account_id)
        store.set_validation(
            account_id,
            ExchangeAccountStatus.INVALID,
            error=message,
            checked_at=checked_at,
        )
        return ExchangeAccountTestView(
            account_id=account_id,
            status=ExchangeAccountStatus.INVALID,
            message=message,
            checked_at=checked_at,
        )
    store.set_validation(
        account_id, ExchangeAccountStatus.VALID, checked_at=checked_at
    )
    return ExchangeAccountTestView(
        account_id=account_id,
        status=ExchangeAccountStatus.VALID,
        message="连接成功",
        checked_at=checked_at,
    )


def ensure_usable(store: ExchangeAccountStore, account_id: str) -> None:
    """创建/更新策略时校验账户存在且启用"""
    row = store.get(account_id)
    if row is None:
        raise ExchangeAccountNotFoundError(account_id)
    if not row.enabled:
        raise ExchangeAccountInvalidError(f"交易所账户已停用: {account_id}")


def _is_referenced(config_store: ConfigStore, account_id: str) -> bool:
    for record in config_store.list():
        try:
            payload = StrategyConfigPayload.from_json(record.payload)
        except (ValueError, TypeError):
            continue
        if payload.account_id == account_id:
            return True
    return False


def _clean_secret(value: str | None) -> str | None:
    if value is None:
        return None
    text = value.strip()
    return text or None


def _safe_error(
    exc: Exception, store: ExchangeAccountStore, account_id: str
) -> str:
    """错误摘要脱敏: 万一交易所响应回显凭据, 不允许落库"""
    message = f"{type(exc).__name__}: {exc}"
    try:
        api_key, api_secret = store.credentials(account_id)
        message = message.replace(api_key, "***").replace(api_secret, "***")
    except Exception:  # noqa: BLE001, S110 - 脱敏是尽力而为, 无凭据时返回原摘要
        pass
    return message[:500]
