"""内部模拟盘交易所（v1）

- 只实现 `TradingPort` + `AccountPort`；行情由共享公共行情提供；
- 限价单在完成 K 线穿越委托价时全量成交；
- 手续费用 `PaperExchangeStore` 的账户状态累计；
- 所有状态持久化在 SQLite，不触达真实交易所。
"""

from smart_trader import log
from smart_trader.exceptions import ErrorCode, SmartTraderError
from smart_trader.exchange.ports import TradingAccountPort
from smart_trader.model import (
    Kline,
    OrderRequest,
    OrderResult,
    OrderSide,
    OrderStatus,
    OrderType,
    Position,
    Symbol,
)
from smart_trader.storage.paper_store import PaperExchangeStore
from smart_trader.storage.records import PaperOrderRow

logger = log.getLogger(__name__)


class PaperExchange(TradingAccountPort):
    """模拟盘交易/账户端口"""

    def __init__(
        self,
        account_id: str,
        store: PaperExchangeStore,
        *,
        initial_balance: float,
        fee_rate: float,
        slippage_rate: float,
    ) -> None:
        self._account_id = account_id
        self._store = store
        self._fee_rate = fee_rate
        self._slippage_rate = slippage_rate
        self._last_kline: dict[tuple[str, str], int] = {}
        store.ensure_state(account_id, initial_balance)

    # ---- TradingPort ----

    def place(self, request: OrderRequest) -> OrderResult:
        if not request.custom_id:
            raise SmartTraderError(
                ErrorCode.EXCHANGE_ERROR, "模拟盘下单必须提供 custom_id"
            )
        if request.type is not OrderType.LIMIT or request.price is None:
            raise SmartTraderError(
                ErrorCode.EXCHANGE_ERROR, "模拟盘 v1 只支持限价单"
            )
        row = PaperOrderRow(
            account_id=self._account_id,
            custom_id=request.custom_id,
            symbol=request.symbol.ccxt(),
            side=request.side,
            quantity=request.quantity,
            price=request.price,
            status=OrderStatus.OPEN,
        )
        stored = self._store.place_order(row)
        logger.info(
            "模拟盘挂单: %s %s %s @ %s (account=%s)",
            stored.symbol,
            stored.side.value,
            stored.quantity,
            stored.price,
            self._account_id,
        )
        return self._result(stored)

    def query(self, custom_id: str, symbol: Symbol) -> OrderResult | None:
        row = self._store.get_order(self._account_id, custom_id)
        return None if row is None else self._result(row)

    def cancel(self, custom_id: str, symbol: Symbol) -> OrderResult | None:
        row = self._store.cancel_order(self._account_id, custom_id)
        return None if row is None else self._result(row)

    # ---- AccountPort ----

    def balance(self, coin: str) -> float:
        state = self._store.state(self._account_id)
        if state is None or coin.upper() != "USDT":
            return 0.0
        return state.cash_balance

    def positions(self, symbol: Symbol | None = None) -> list[Position]:
        rows = self._store.positions(
            self._account_id, symbol.ccxt() if symbol is not None else None
        )
        return [
            Position(
                symbol=Symbol.from_ccxt(row.symbol),
                side=row.position_side,
                quantity=row.quantity,
                entry_price=row.avg_price,
            )
            for row in rows
            if row.quantity > 0
        ]

    # ---- K 线撮合 ----

    def on_kline(self, kline: Kline) -> None:
        """完成 K 线穿越限价即全量成交; 按 (symbol,timeframe) 丢弃旧 K 线"""
        if not kline.finished:
            return
        key = (kline.symbol.binance(), kline.timeframe)
        last = self._last_kline.get(key, 0)
        if kline.timestamp <= last:
            return
        self._last_kline[key] = kline.timestamp

        symbol = kline.symbol.ccxt()
        for order in self._store.open_orders(self._account_id, symbol):
            if order.price is None:
                continue
            if order.side is OrderSide.BUY and kline.low <= order.price:
                fill_price = order.price * (1 + self._slippage_rate)
            elif order.side is OrderSide.SELL and kline.high >= order.price:
                fill_price = order.price * (1 - self._slippage_rate)
            else:
                continue
            try:
                self._store.fill_order(
                    self._account_id,
                    order.custom_id,
                    fill_price=fill_price,
                    fee_rate=self._fee_rate,
                )
            except Exception:
                logger.exception(
                    "模拟盘成交失败: account=%s order=%s",
                    self._account_id,
                    order.custom_id,
                )

    # ---- 内部 ----

    def _result(self, row: PaperOrderRow) -> OrderResult:
        return OrderResult(
            custom_id=row.custom_id,
            symbol=Symbol.from_ccxt(row.symbol),
            side=row.side,
            status=row.status,
            quantity=row.quantity,
            filled_qty=row.filled_qty,
            price=row.price,
            avg_price=row.avg_price,
        )
