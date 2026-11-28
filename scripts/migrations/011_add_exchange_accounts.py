"""011: 新增交易所账户表，播种 .env 默认账户并迁移存量策略

用法:
    uv run python scripts/migrations/011_add_exchange_accounts.py <db_path>

前置:
    .env 设置 SMART_TRADER_SECRET_KEY（主密钥，用于加密账户 Key/Secret）。
    存量策略需要可用的默认账户；若 .env 存在 BINANCE_API_KEY_MAIN /
    BINANCE_API_SECRET_MAIN，本脚本会以 id=default 加密播种。

幂等:
    - exchange_accounts 已存在且 id=default 已存在时跳过播种；
    - payload 已含 account_id 的跳过；
    - 重复执行无害。
"""

import json
import os
import sqlite3
import sys
from datetime import UTC, datetime
from typing import Any, cast

import dotenv

from smart_trader.exchange.account_crypto import SecretCipher, mask_secret

_CREATE_ACCOUNTS = """
CREATE TABLE IF NOT EXISTS exchange_accounts (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    exchange TEXT NOT NULL,
    account_type TEXT NOT NULL,
    api_key_encrypted TEXT,
    api_secret_encrypted TEXT,
    api_key_hint TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'unvalidated',
    last_validated_at TEXT,
    validation_error TEXT,
    paper_initial_balance REAL NOT NULL DEFAULT 10000,
    paper_fee_rate REAL NOT NULL DEFAULT 0.0005,
    paper_slippage_rate REAL NOT NULL DEFAULT 0,
    version INTEGER NOT NULL DEFAULT 1,
    created_by TEXT NOT NULL DEFAULT 'web',
    updated_by TEXT NOT NULL DEFAULT 'web',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
)
"""

_INSERT_DEFAULT = """
INSERT INTO exchange_accounts (
    id, name, exchange, account_type, api_key_encrypted, api_secret_encrypted,
    api_key_hint, enabled, status, paper_initial_balance, paper_fee_rate,
    paper_slippage_rate, version, created_by, updated_by, created_at, updated_at
) VALUES (?, ?, 'binance', ?, ?, ?, ?, 1, 'unvalidated', 10000, 0.0005, 0, 1,
          'migration', 'migration', ?, ?)
"""


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return (
        conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
            (name,),
        ).fetchone()
        is not None
    )


def _default_exists(conn: sqlite3.Connection) -> bool:
    if not _table_exists(conn, "exchange_accounts"):
        return False
    return (
        conn.execute(
            "SELECT id FROM exchange_accounts WHERE id='default'"
        ).fetchone()
        is not None
    )


def _seed_default(conn: sqlite3.Connection) -> tuple[bool, str]:
    """从 .env 播种 default 账户; 返回 (是否已存在/已插入, 说明)"""
    api_key = (os.environ.get("BINANCE_API_KEY_MAIN") or "").strip()
    api_secret = (os.environ.get("BINANCE_API_SECRET_MAIN") or "").strip()
    is_test = (os.environ.get("BINANCE_IS_TEST_MAIN") or "") == "True"
    secret = (os.environ.get("SMART_TRADER_SECRET_KEY") or "").strip()
    if not api_key or not api_secret:
        return False, "BINANCE_API_KEY_MAIN / BINANCE_API_SECRET_MAIN 未配置"
    if not secret:
        return False, "SMART_TRADER_SECRET_KEY 未配置, 无法加密 .env 凭据"
    cipher = SecretCipher(secret)
    now = _now()
    conn.execute(
        _INSERT_DEFAULT,
        (
            "default",
            "默认账户（.env）",
            "demo" if is_test else "live",
            cipher.encrypt(api_key),
            cipher.encrypt(api_secret),
            mask_secret(api_key),
            now,
            now,
        ),
    )
    return True, "已从 .env 播种 default 账户"


def _migrate_payloads(conn: sqlite3.Connection) -> tuple[int, int]:
    """为存量策略补 account_id=default; 返回 (迁移数, 跳过数)"""
    if not _table_exists(conn, "strategy_configs"):
        return 0, 0
    migrated = 0
    skipped = 0
    rows = conn.execute(
        "SELECT strategy_key, payload FROM strategy_configs"
    ).fetchall()
    for strategy_key, payload in rows:
        data: Any = json.loads(payload)
        if not isinstance(data, dict):
            print(f"invalid payload: {strategy_key}")
            raise TypeError(f"策略 {strategy_key} 的 payload 不是对象")
        payload_data = cast(dict[str, Any], data)
        if "account_id" in payload_data:
            skipped += 1
            continue
        payload_data["account_id"] = "default"
        conn.execute(
            "UPDATE strategy_configs SET payload = ? WHERE strategy_key = ?",
            (
                json.dumps(payload_data, ensure_ascii=False, sort_keys=True),
                strategy_key,
            ),
        )
        migrated += 1
    return migrated, skipped


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print(
            "usage: uv run python scripts/migrations/"
            "011_add_exchange_accounts.py <db_path>"
        )
        return 2
    dotenv.load_dotenv()

    conn = sqlite3.connect(args[0])
    try:
        has_configs = _table_exists(conn, "strategy_configs")
        config_count = (
            int(
                conn.execute("SELECT COUNT(*) FROM strategy_configs").fetchone()[0]
            )
            if has_configs
            else 0
        )
        default_exists = _default_exists(conn)
        if config_count > 0 and not default_exists:
            api_key = (os.environ.get("BINANCE_API_KEY_MAIN") or "").strip()
            api_secret = (
                os.environ.get("BINANCE_API_SECRET_MAIN") or ""
            ).strip()
            secret = (
                os.environ.get("SMART_TRADER_SECRET_KEY") or ""
            ).strip()
            missing = [
                name
                for name, value in (
                    ("BINANCE_API_KEY_MAIN", api_key),
                    ("BINANCE_API_SECRET_MAIN", api_secret),
                    ("SMART_TRADER_SECRET_KEY", secret),
                )
                if not value
            ]
            if missing:
                print(
                    "存在存量策略配置, 但默认账户无法播种; 缺少环境变量: "
                    + ", ".join(missing)
                )
                print(
                    "请先在 .env 配置后重跑本脚本; 否则存量策略没有可用账户。"
                )
                return 1

        conn.execute(_CREATE_ACCOUNTS)
        seeded = False
        message = "default 账户已存在, 跳过播种"
        if not default_exists:
            seeded, message = _seed_default(conn)
        migrated, skipped = _migrate_payloads(conn)
        conn.commit()
        print(
            f"done: seeded={seeded}, {message}, payload_migrated={migrated}, "
            f"payload_skipped={skipped}"
        )
        return 0
    except Exception as exc:  # noqa: BLE001 - 迁移脚本必须打印失败并回滚
        conn.rollback()
        print(f"migration failed: {exc}")
        return 1
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
