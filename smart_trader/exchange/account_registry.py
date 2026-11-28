"""交易所账户解析与客户端缓存

- `live` / `demo`: 解密账户凭据并构建 Binance 交易所；
- `paper`: 构建内部模拟盘；
- 成功实例按 `account_id` 缓存；失败不缓存，便于下次重试；
- 向所有已构建的 paper 实例分发完成 K 线。
"""

import threading
from collections.abc import Callable

from smart_trader import log
from smart_trader.exchange.accounts import ExchangeAccount
from smart_trader.exchange.binance.binance_exchange import create_binance_exchange
from smart_trader.exchange.paper.paper_exchange import PaperExchange
from smart_trader.exchange.ports import TradingAccountPort
from smart_trader.model import ExchangeAccountType, Kline
from smart_trader.storage.exchange_account_store import (
    ExchangeAccountInvalidError,
    ExchangeAccountNotFoundError,
    ExchangeAccountStore,
)
from smart_trader.storage.paper_store import PaperExchangeStore

logger = log.getLogger(__name__)

ExchangeBuilder = Callable[[str, str, bool], TradingAccountPort]


class ExchangeAccountRegistry:
    """按账户懒构建并缓存交易所客户端"""

    def __init__(
        self,
        account_store: ExchangeAccountStore,
        paper_store: PaperExchangeStore,
        *,
        exchange_builder: ExchangeBuilder = create_binance_exchange,
    ) -> None:
        self._accounts = account_store
        self._paper_store = paper_store
        self._exchange_builder = exchange_builder
        self._cache: dict[str, TradingAccountPort] = {}
        self._lock = threading.Lock()

    def resolve(self, account_id: str) -> TradingAccountPort:
        """解析账户并返回交易/账户端口

        @raise ExchangeAccountNotFoundError / ExchangeAccountInvalidError
        """
        cached = self._cache.get(account_id)
        if cached is not None:
            return cached
        with self._lock:
            cached = self._cache.get(account_id)
            if cached is not None:
                return cached
            row = self._accounts.get(account_id)
            if row is None:
                raise ExchangeAccountNotFoundError(account_id)
            if not row.enabled:
                raise ExchangeAccountInvalidError(
                    f"交易所账户已停用: {account_id}"
                )
            if row.account_type is ExchangeAccountType.PAPER:
                exchange: TradingAccountPort = PaperExchange(
                    account_id,
                    self._paper_store,
                    initial_balance=row.paper_initial_balance,
                    fee_rate=row.paper_fee_rate,
                    slippage_rate=row.paper_slippage_rate,
                )
            else:
                api_key, api_secret = self._accounts.credentials(account_id)
                exchange = self._exchange_builder(
                    api_key,
                    api_secret,
                    row.account_type is ExchangeAccountType.DEMO,
                )
            self._cache[account_id] = exchange
            logger.info(
                "交易所账户已构建: %s type=%s",
                account_id,
                row.account_type.value,
            )
            return exchange

    def on_kline(self, kline: Kline) -> None:
        """向所有已构建的模拟盘分发完成 K 线（真实账户忽略）"""
        with self._lock:
            paper = [
                exchange
                for exchange in self._cache.values()
                if isinstance(exchange, PaperExchange)
            ]
        for exchange in paper:
            exchange.on_kline(kline)

    def account(self, account_id: str) -> ExchangeAccount | None:
        """账户元数据（不构建客户端）"""
        row = self._accounts.get(account_id)
        return None if row is None else ExchangeAccount.from_row(row)

    def close(self) -> None:
        """释放缓存（ccxt 客户端随进程退出回收）"""
        with self._lock:
            self._cache.clear()
