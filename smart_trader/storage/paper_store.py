"""内部模拟盘持久化（SQLite）

三张表与策略账本完全分离：

- `paper_account_state`: 初始资金 / 现金 / 已实现盈亏 / 累计手续费；
- `paper_orders`: 模拟盘订单事实（custom_id 唯一）；
- `paper_positions`: 按 symbol 的净持仓（平均成本）。

成交事务由 `fill_order()` 在一个连接事务内完成：更新订单 → 更新持仓 →
更新账户状态。v1 不做部分成交、保证金与强平。
"""

from datetime import UTC, datetime

from pydantic import BaseModel, ConfigDict
from sqlalchemy import delete, insert, select, text, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Connection

from smart_trader.model import OrderSide, OrderStatus, PositionSide
from smart_trader.storage import schema
from smart_trader.storage.engine import create_engine_for_path
from smart_trader.storage.records import (
    PaperAccountStateRow,
    PaperOrderRow,
    PaperPositionRow,
)


def _now() -> str:
    return datetime.now(UTC).isoformat()


class PaperFillResult(BaseModel):
    """一次模拟成交的结果"""

    model_config = ConfigDict(extra="forbid")

    order: PaperOrderRow
    realized_pnl: float
    fee: float


class PaperExchangeStore:
    """模拟盘状态仓储"""

    def __init__(self, db_path: str):
        self._engine = create_engine_for_path(db_path)
        with self._engine.connect() as conn:
            self._require_tables(conn)

    @staticmethod
    def _require_tables(conn: Connection) -> None:
        present = {
            str(row[0])
            for row in conn.execute(
                text("SELECT name FROM sqlite_master WHERE type='table'")
            )
        }
        missing = [
            table
            for table in (
                "paper_account_state",
                "paper_orders",
                "paper_positions",
            )
            if table not in present
        ]
        if missing:
            raise ValueError(
                f"模拟盘表不存在: {missing}; 请执行 "
                "scripts/migrations/012_add_paper_tables.py <db_path>"
            )

    def close(self) -> None:
        self._engine.dispose()

    # ---- 状态 ----

    def ensure_state(
        self, account_id: str, initial_balance: float
    ) -> PaperAccountStateRow:
        """首次使用时初始化账户状态; 已存在则原样返回"""
        now = _now()
        with self._engine.begin() as conn:
            conn.execute(
                sqlite_insert(schema.paper_account_state)
                .values(
                    account_id=account_id,
                    initial_balance=initial_balance,
                    cash_balance=initial_balance,
                    realized_pnl=0.0,
                    fees_paid=0.0,
                    updated_at=now,
                )
                .on_conflict_do_nothing(
                    index_elements=[schema.paper_account_state.c.account_id]
                )
            )
        state = self.state(account_id)
        if state is None:
            raise RuntimeError(f"模拟盘状态初始化失败: {account_id}")
        return state

    def state(self, account_id: str) -> PaperAccountStateRow | None:
        with self._engine.connect() as conn:
            row = (
                conn.execute(
                    select(schema.paper_account_state).where(
                        schema.paper_account_state.c.account_id == account_id
                    )
                )
                .mappings()
                .first()
            )
        return (
            None
            if row is None
            else PaperAccountStateRow.model_validate(dict(row))
        )

    # ---- 订单 ----

    def place_order(self, order: PaperOrderRow) -> PaperOrderRow:
        now = _now()
        row = order.model_copy(
            update={"created_at": order.created_at or now, "updated_at": now}
        )
        with self._engine.begin() as conn:
            conn.execute(
                insert(schema.paper_orders).values(**row.model_dump(mode="json"))
            )
        return row

    def get_order(
        self, account_id: str, custom_id: str
    ) -> PaperOrderRow | None:
        with self._engine.connect() as conn:
            row = (
                conn.execute(
                    select(schema.paper_orders).where(
                        schema.paper_orders.c.account_id == account_id,
                        schema.paper_orders.c.custom_id == custom_id,
                    )
                )
                .mappings()
                .first()
            )
        return None if row is None else PaperOrderRow.model_validate(dict(row))

    def open_orders(
        self, account_id: str, symbol: str
    ) -> list[PaperOrderRow]:
        with self._engine.connect() as conn:
            rows = (
                conn.execute(
                    select(schema.paper_orders)
                    .where(
                        schema.paper_orders.c.account_id == account_id,
                        schema.paper_orders.c.symbol == symbol,
                        schema.paper_orders.c.status == OrderStatus.OPEN.value,
                    )
                    .order_by(schema.paper_orders.c.created_at)
                )
                .mappings()
                .all()
            )
        return [PaperOrderRow.model_validate(dict(row)) for row in rows]

    def cancel_order(
        self, account_id: str, custom_id: str
    ) -> PaperOrderRow | None:
        now = _now()
        with self._engine.begin() as conn:
            conn.execute(
                update(schema.paper_orders)
                .where(
                    schema.paper_orders.c.account_id == account_id,
                    schema.paper_orders.c.custom_id == custom_id,
                    schema.paper_orders.c.status == OrderStatus.OPEN.value,
                )
                .values(status=OrderStatus.CANCELED.value, updated_at=now)
            )
        return self.get_order(account_id, custom_id)

    # ---- 成交 ----

    def fill_order(
        self,
        account_id: str,
        custom_id: str,
        *,
        fill_price: float,
        fee_rate: float,
    ) -> PaperFillResult | None:
        """全量成交一笔挂单; 非 OPEN 订单返回 None"""
        now = _now()
        with self._engine.begin() as conn:
            raw = (
                conn.execute(
                    select(schema.paper_orders).where(
                        schema.paper_orders.c.account_id == account_id,
                        schema.paper_orders.c.custom_id == custom_id,
                    )
                )
                .mappings()
                .first()
            )
            if raw is None:
                return None
            order = PaperOrderRow.model_validate(dict(raw))
            if order.status is not OrderStatus.OPEN:
                return None

            fee = fill_price * order.quantity * fee_rate
            position = self._position_in_tx(conn, account_id, order.symbol)
            updated, realized = self._apply_to_position(
                account_id,
                order.symbol,
                position,
                order.side,
                order.quantity,
                fill_price,
                now,
            )

            if updated.quantity <= 0:
                conn.execute(
                    delete(schema.paper_positions).where(
                        schema.paper_positions.c.account_id == account_id,
                        schema.paper_positions.c.symbol == order.symbol,
                    )
                )
            else:
                conn.execute(
                    sqlite_insert(schema.paper_positions)
                    .values(**updated.model_dump(mode="json"))
                    .on_conflict_do_update(
                        index_elements=[
                            schema.paper_positions.c.account_id,
                            schema.paper_positions.c.symbol,
                        ],
                        set_={
                            "position_side": updated.position_side.value,
                            "quantity": updated.quantity,
                            "avg_price": updated.avg_price,
                            "realized_pnl": updated.realized_pnl,
                            "updated_at": now,
                        },
                    )
                )

            filled_order = order.model_copy(
                update={
                    "filled_qty": order.quantity,
                    "avg_price": fill_price,
                    "status": OrderStatus.CLOSED,
                    "updated_at": now,
                }
            )
            conn.execute(
                update(schema.paper_orders)
                .where(
                    schema.paper_orders.c.account_id == account_id,
                    schema.paper_orders.c.custom_id == custom_id,
                )
                .values(
                    filled_qty=filled_order.filled_qty,
                    avg_price=filled_order.avg_price,
                    status=filled_order.status.value,
                    updated_at=now,
                )
            )

            state = self._state_in_tx(conn, account_id)
            realized_total = state.realized_pnl + realized
            fees_total = state.fees_paid + fee
            conn.execute(
                update(schema.paper_account_state)
                .where(
                    schema.paper_account_state.c.account_id == account_id
                )
                .values(
                    realized_pnl=realized_total,
                    fees_paid=fees_total,
                    cash_balance=(
                        state.initial_balance + realized_total - fees_total
                    ),
                    updated_at=now,
                )
            )
        return PaperFillResult(order=filled_order, realized_pnl=realized, fee=fee)

    # ---- 持仓 ----

    def positions(
        self, account_id: str, symbol: str | None = None
    ) -> list[PaperPositionRow]:
        stmt = select(schema.paper_positions).where(
            schema.paper_positions.c.account_id == account_id
        )
        if symbol is not None:
            stmt = stmt.where(schema.paper_positions.c.symbol == symbol)
        with self._engine.connect() as conn:
            rows = conn.execute(stmt).mappings().all()
        return [PaperPositionRow.model_validate(dict(row)) for row in rows]

    # ---- 内部 ----

    @staticmethod
    def _position_in_tx(
        conn: Connection, account_id: str, symbol: str
    ) -> PaperPositionRow | None:
        raw = (
            conn.execute(
                select(schema.paper_positions).where(
                    schema.paper_positions.c.account_id == account_id,
                    schema.paper_positions.c.symbol == symbol,
                )
            )
            .mappings()
            .first()
        )
        return None if raw is None else PaperPositionRow.model_validate(dict(raw))

    @staticmethod
    def _state_in_tx(conn: Connection, account_id: str) -> PaperAccountStateRow:
        raw = (
            conn.execute(
                select(schema.paper_account_state).where(
                    schema.paper_account_state.c.account_id == account_id
                )
            )
            .mappings()
            .first()
        )
        if raw is None:
            raise RuntimeError(f"模拟盘状态不存在: {account_id}")
        return PaperAccountStateRow.model_validate(dict(raw))

    @staticmethod
    def _apply_to_position(
        account_id: str,
        symbol: str,
        current: PaperPositionRow | None,
        side: OrderSide,
        quantity: float,
        fill_price: float,
        now: str,
    ) -> tuple[PaperPositionRow, float]:
        """平均成本法: 同向加仓 / 反向先平后反手

        @return (更新后的持仓, 本次成交实现的盈亏增量)
        """
        if current is None or current.quantity <= 0:
            return (
                PaperPositionRow(
                    account_id=account_id,
                    symbol=symbol,
                    position_side=(
                        PositionSide.LONG
                        if side is OrderSide.BUY
                        else PositionSide.SHORT
                    ),
                    quantity=quantity,
                    avg_price=fill_price,
                    realized_pnl=0.0,
                    updated_at=now,
                ),
                0.0,
            )
        same_direction = (
            side is OrderSide.BUY
            and current.position_side is PositionSide.LONG
        ) or (
            side is OrderSide.SELL
            and current.position_side is PositionSide.SHORT
        )
        if same_direction:
            total_qty = current.quantity + quantity
            avg = (
                current.avg_price * current.quantity + fill_price * quantity
            ) / total_qty
            return (
                current.model_copy(
                    update={
                        "quantity": total_qty,
                        "avg_price": avg,
                        "updated_at": now,
                    }
                ),
                0.0,
            )

        close_qty = min(current.quantity, quantity)
        sign = 1.0 if current.position_side is PositionSide.LONG else -1.0
        realized = (fill_price - current.avg_price) * close_qty * sign
        remaining_current = current.quantity - close_qty
        remaining_order = quantity - close_qty
        if remaining_current > 0:
            return (
                current.model_copy(
                    update={
                        "quantity": remaining_current,
                        "realized_pnl": current.realized_pnl + realized,
                        "updated_at": now,
                    }
                ),
                realized,
            )
        if remaining_order > 0:
            return (
                PaperPositionRow(
                    account_id=account_id,
                    symbol=symbol,
                    position_side=(
                        PositionSide.LONG
                        if side is OrderSide.BUY
                        else PositionSide.SHORT
                    ),
                    quantity=remaining_order,
                    avg_price=fill_price,
                    realized_pnl=current.realized_pnl + realized,
                    updated_at=now,
                ),
                realized,
            )
        return (
            current.model_copy(
                update={
                    "quantity": 0.0,
                    "realized_pnl": current.realized_pnl + realized,
                    "updated_at": now,
                }
            ),
            realized,
        )
