"""012 迁移脚本: 模拟盘状态/订单/持仓表"""

import sqlite3
import subprocess
import sys
from pathlib import Path

from smart_trader.storage.paper_store import PaperExchangeStore

SCRIPT = (
    Path(__file__).parent.parent
    / "scripts"
    / "migrations"
    / "012_add_paper_tables.py"
)


def _run(db_path: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), str(db_path)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def test_migration_creates_paper_tables(tmp_path: Path):
    db_path = tmp_path / "paper.db"
    conn = sqlite3.connect(db_path)
    conn.close()

    result = _run(db_path)

    assert result.returncode == 0, f"迁移失败: {result.stdout} {result.stderr}"
    conn = sqlite3.connect(db_path)
    try:
        tables = {
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        indexes = {
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            )
        }
    finally:
        conn.close()
    assert {
        "paper_account_state",
        "paper_orders",
        "paper_positions",
    } <= tables
    assert "idx_paper_orders_symbol" in indexes

    store = PaperExchangeStore(str(db_path))
    store.close()


def test_migration_is_idempotent(tmp_path: Path):
    db_path = tmp_path / "paper.db"
    conn = sqlite3.connect(db_path)
    conn.close()

    assert _run(db_path).returncode == 0
    result = _run(db_path)

    assert result.returncode == 0
    assert "ready" in result.stdout
