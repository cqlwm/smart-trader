"""010 迁移脚本: 新增 strategy_rounds 表与 grid_positions.round_id"""

import sqlite3
import subprocess
import sys
from pathlib import Path

SCRIPT = (
    Path(__file__).parent.parent
    / "scripts"
    / "migrations"
    / "010_add_strategy_rounds.py"
)

_LEGACY_DDL = """
CREATE TABLE grid_positions (
    id TEXT PRIMARY KEY,
    strategy_key TEXT NOT NULL,
    symbol TEXT NOT NULL,
    position_side TEXT NOT NULL,
    main_order_side TEXT NOT NULL,
    fixed_take_profit_rate REAL NOT NULL,
    signal_min_take_profit_rate REAL NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
)
"""


def _run(db_path: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), str(db_path)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def _seed_legacy(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(_LEGACY_DDL)
        conn.execute(
            "INSERT INTO grid_positions (id, strategy_key, symbol, position_side,"
            " main_order_side, fixed_take_profit_rate,"
            " signal_min_take_profit_rate, created_at, updated_at)"
            " VALUES ('POS1', 'dogeusdt_long_buy_1m', 'DOGE/USDT', 'long', 'buy',"
            " 0.01, 0.002, 't', 't')"
        )
        conn.commit()
    finally:
        conn.close()


def _tables(db_path: Path) -> set[str]:
    conn = sqlite3.connect(db_path)
    try:
        return {
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
    finally:
        conn.close()


def _columns(db_path: Path) -> set[str]:
    conn = sqlite3.connect(db_path)
    try:
        return {
            str(row[1])
            for row in conn.execute("PRAGMA table_info(grid_positions)")
        }
    finally:
        conn.close()


def _indexes(db_path: Path) -> set[str]:
    conn = sqlite3.connect(db_path)
    try:
        return {
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            )
        }
    finally:
        conn.close()


def test_migration_adds_round_table_and_round_id(tmp_path: Path):
    db_path = tmp_path / "legacy.db"
    _seed_legacy(db_path)

    result = _run(db_path)

    assert result.returncode == 0, f"迁移失败: {result.stdout} {result.stderr}"
    assert "strategy_rounds" in _tables(db_path)
    assert "round_id" in _columns(db_path)
    assert {
        "idx_strategy_rounds_current",
        "idx_strategy_rounds_seq",
        "idx_grid_positions_round",
    } <= _indexes(db_path)


def test_migration_is_idempotent(tmp_path: Path):
    db_path = tmp_path / "legacy.db"
    _seed_legacy(db_path)
    assert _run(db_path).returncode == 0

    result = _run(db_path)

    assert result.returncode == 0
    assert "round_id_added=False" in result.stdout, "重复执行不得重复加列"
    assert "round_id" in _columns(db_path)


def test_migration_rejects_missing_grid_positions(tmp_path: Path):
    db_path = tmp_path / "empty.db"
    sqlite3.connect(db_path).close()

    result = _run(db_path)

    assert result.returncode == 1
    assert "grid_positions 表不存在" in result.stdout
