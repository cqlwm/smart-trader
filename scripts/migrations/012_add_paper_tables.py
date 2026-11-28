"""012: 新增内部模拟盘状态表

用法:
    uv run python scripts/migrations/012_add_paper_tables.py <db_path>

幂等: 表/索引均按存在性检查, 重复执行无害。

背景: paper 账户需要独立于策略账本的订单、持仓与资金状态；
交易与账户查询由 `PaperExchange` 使用，撮合由完成 K 线驱动。
"""

import sqlite3
import sys

_CREATE_STATE = """
CREATE TABLE IF NOT EXISTS paper_account_state (
    account_id TEXT PRIMARY KEY,
    initial_balance REAL NOT NULL,
    cash_balance REAL NOT NULL,
    realized_pnl REAL NOT NULL DEFAULT 0,
    fees_paid REAL NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
)
"""

_CREATE_ORDERS = """
CREATE TABLE IF NOT EXISTS paper_orders (
    account_id TEXT NOT NULL,
    custom_id TEXT NOT NULL,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    quantity REAL NOT NULL,
    price REAL,
    filled_qty REAL NOT NULL DEFAULT 0,
    avg_price REAL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (account_id, custom_id)
)
"""

_CREATE_POSITIONS = """
CREATE TABLE IF NOT EXISTS paper_positions (
    account_id TEXT NOT NULL,
    symbol TEXT NOT NULL,
    position_side TEXT NOT NULL,
    quantity REAL NOT NULL,
    avg_price REAL NOT NULL DEFAULT 0,
    realized_pnl REAL NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (account_id, symbol)
)
"""

_CREATE_INDEXES = (
    (
        "CREATE INDEX IF NOT EXISTS idx_paper_orders_symbol "
        "ON paper_orders(account_id, symbol, status)"
    ),
)


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print(
            "usage: uv run python scripts/migrations/"
            "012_add_paper_tables.py <db_path>"
        )
        return 2

    conn = sqlite3.connect(args[0])
    try:
        conn.execute(_CREATE_STATE)
        conn.execute(_CREATE_ORDERS)
        conn.execute(_CREATE_POSITIONS)
        for statement in _CREATE_INDEXES:
            conn.execute(statement)
        conn.commit()
        print("done: paper_account_state / paper_orders / paper_positions ready")
        return 0
    except Exception as exc:  # noqa: BLE001 - 迁移脚本必须打印失败并回滚
        conn.rollback()
        print(f"migration failed: {exc}")
        return 1
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
