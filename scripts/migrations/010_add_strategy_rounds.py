"""010: 新增策略执行轮次表与仓位归属列

用法:
    uv run python scripts/migrations/010_add_strategy_rounds.py <db_path>

幂等: 表/索引/列均按存在性检查, 重复执行无害。

背景: 轮次是策略之上的账务与目标单元。`strategy_rounds` 保存轮次状态、
已实现基线、最大浮亏 R、目标与最终快照；`grid_positions.round_id` 提供
仓位到轮次的稳定归属。存量活跃仓位不在此脚本收编, 由策略启动时写入当前轮次。
"""

import sqlite3
import sys

_CREATE_ROUNDS = """
CREATE TABLE IF NOT EXISTS strategy_rounds (
    id TEXT PRIMARY KEY,
    strategy_key TEXT NOT NULL,
    seq INTEGER NOT NULL,
    status TEXT NOT NULL,
    close_reason TEXT,
    realized_baseline REAL NOT NULL DEFAULT 0,
    max_loss REAL NOT NULL DEFAULT 0,
    realized_pnl REAL NOT NULL DEFAULT 0,
    unrealized_pnl REAL NOT NULL DEFAULT 0,
    total_pnl REAL NOT NULL DEFAULT 0,
    target_amount REAL NOT NULL DEFAULT 0,
    started_at TEXT NOT NULL,
    triggered_at TEXT,
    closed_at TEXT,
    updated_at TEXT NOT NULL
)
"""

_CREATE_INDEXES = (
    (
        "CREATE INDEX IF NOT EXISTS idx_strategy_rounds_current "
        "ON strategy_rounds(strategy_key, status)"
    ),
    (
        "CREATE INDEX IF NOT EXISTS idx_strategy_rounds_seq "
        "ON strategy_rounds(strategy_key, seq)"
    ),
)


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print(
            "usage: uv run python scripts/migrations/"
            "010_add_strategy_rounds.py <db_path>"
        )
        return 2

    conn = sqlite3.connect(args[0])
    try:
        existing = conn.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type='table' AND name='grid_positions'"
        ).fetchone()
        if existing is None:
            print(
                "grid_positions 表不存在; 请先执行 "
                "001_add_grid_positions_closed_reason.py <db_path>"
            )
            return 1

        conn.execute(_CREATE_ROUNDS)
        for statement in _CREATE_INDEXES:
            conn.execute(statement)

        columns = {
            str(row[1]) for row in conn.execute("PRAGMA table_info(grid_positions)")
        }
        added_column = False
        if "round_id" not in columns:
            conn.execute("ALTER TABLE grid_positions ADD COLUMN round_id TEXT")
            added_column = True
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_grid_positions_round "
            "ON grid_positions(round_id)"
        )

        conn.commit()
        print(
            f"done: strategy_rounds ready, round_id_added={added_column}"
        )
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
