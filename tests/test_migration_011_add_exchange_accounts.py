"""011 迁移脚本: 建账户表 / 从 .env 播种 default / 回填存量策略 account_id"""

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

from smart_trader.exchange.account_crypto import SecretCipher

SCRIPT = (
    Path(__file__).parent.parent
    / "scripts"
    / "migrations"
    / "011_add_exchange_accounts.py"
)
SECRET = "migration-master-key"

_LEGACY_DDL = """
CREATE TABLE strategy_configs (
    strategy_key TEXT PRIMARY KEY,
    payload TEXT NOT NULL
)
"""


def _run(db_path: Path, *, secret: str = SECRET) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env.update(
        {
            "BINANCE_API_KEY_MAIN": "abcdefghijkl",
            "BINANCE_API_SECRET_MAIN": "secret-value-123",
            "BINANCE_IS_TEST_MAIN": "True",
            "SMART_TRADER_SECRET_KEY": secret,
        }
    )
    return subprocess.run(
        [sys.executable, str(SCRIPT), str(db_path)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        env=env,
    )


def _seed_legacy(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(_LEGACY_DDL)
        conn.execute(
            "INSERT INTO strategy_configs (strategy_key, payload) VALUES (?, ?)",
            ("legacy", json.dumps({"symbol": "DOGE/USDT"})),
        )
        conn.commit()
    finally:
        conn.close()


def _payload(db_path: Path) -> dict[str, object]:
    conn = sqlite3.connect(db_path)
    try:
        raw = conn.execute(
            "SELECT payload FROM strategy_configs WHERE strategy_key='legacy'"
        ).fetchone()[0]
    finally:
        conn.close()
    return json.loads(raw)


def test_migration_seeds_default_and_migrates_payload(tmp_path: Path):
    db_path = tmp_path / "legacy.db"
    _seed_legacy(db_path)

    result = _run(db_path)

    assert result.returncode == 0, f"迁移失败: {result.stdout} {result.stderr}"
    assert _payload(db_path)["account_id"] == "default"

    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute(
            "SELECT account_type, api_key_encrypted, api_secret_encrypted, "
            "api_key_hint FROM exchange_accounts WHERE id='default'"
        ).fetchone()
    finally:
        conn.close()
    assert row is not None
    account_type, key_cipher, secret_cipher, hint = row
    assert account_type == "demo", "BINANCE_IS_TEST_MAIN=True 应播种 demo"
    assert "abcdefghijkl" not in key_cipher
    assert "secret-value-123" not in secret_cipher
    assert hint == "abcd****ijkl"
    cipher = SecretCipher(SECRET)
    assert cipher.decrypt(key_cipher) == "abcdefghijkl"
    assert cipher.decrypt(secret_cipher) == "secret-value-123"


def test_migration_is_idempotent(tmp_path: Path):
    db_path = tmp_path / "legacy.db"
    _seed_legacy(db_path)
    assert _run(db_path).returncode == 0

    result = _run(db_path)

    assert result.returncode == 0
    assert "payload_skipped=1" in result.stdout
    conn = sqlite3.connect(db_path)
    try:
        count = conn.execute("SELECT COUNT(*) FROM exchange_accounts").fetchone()[0]
    finally:
        conn.close()
    assert count == 1


def test_migration_aborts_without_master_key(tmp_path: Path):
    db_path = tmp_path / "legacy.db"
    _seed_legacy(db_path)

    result = _run(db_path, secret="")

    assert result.returncode == 1
    assert "SMART_TRADER_SECRET_KEY" in result.stdout
    conn = sqlite3.connect(db_path)
    try:
        exists = conn.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type='table' AND name='exchange_accounts'"
        ).fetchone()
    finally:
        conn.close()
    assert exists is None, "前置校验失败时不得部分建表"
