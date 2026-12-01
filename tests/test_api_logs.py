"""日志只读 API: 文件列表、条目读取、过滤、分页与错误映射"""

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from smart_trader.api.app import create_app
from smart_trader.api.log_service import LOG_FILE_NAME
from smart_trader.storage.command_store import CommandStore
from smart_trader.storage.order_journal import OrderJournal
from smart_trader.storage.reader import OrderJournalReader
from tests.api_harness import AUTH_HEADERS, TEST_TOKEN


def _line(seconds: int, level: str, message: str) -> str:
    return (
        f"2026-12-01 00:00:{seconds:02d},000 - smart_trader.test - {level} - {message}"
    )


@pytest.fixture
def log_dir(tmp_path: Path) -> Path:
    path = tmp_path / "logs"
    path.mkdir()
    (path / LOG_FILE_NAME).write_text(
        "\n".join(
            [
                _line(0, "INFO", "started"),
                _line(1, "WARNING", "slow network"),
                _line(2, "ERROR", "order rejected"),
                "Traceback (most recent call last):",
                "SmartTraderError: order rejected",
                _line(3, "INFO", "recovered"),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (path / f"{LOG_FILE_NAME}.1").write_text(
        _line(0, "INFO", "older") + "\n", encoding="utf-8"
    )
    return path


@pytest.fixture
def client(tmp_path: Path, log_dir: Path) -> Iterator[TestClient]:
    db_path = tmp_path / "smart_trader.db"
    journal = OrderJournal(str(db_path))
    reader = OrderJournalReader(str(db_path))
    commands = CommandStore(str(db_path))
    try:
        with TestClient(
            create_app(
                reader, commands, token=TEST_TOKEN, log_dir=log_dir
            ),
            headers=AUTH_HEADERS,
        ) as instance:
            yield instance
    finally:
        reader.close()
        commands.close()
        journal.close()


def test_list_files_returns_current_and_backups(client: TestClient) -> None:
    response = client.get("/api/logs/files")

    assert response.status_code == 200
    body = response.json()
    assert [item["name"] for item in body["items"]] == [
        LOG_FILE_NAME,
        f"{LOG_FILE_NAME}.1",
    ]
    assert body["items"][0]["is_current"] is True
    assert body["total_size"] == sum(item["size"] for item in body["items"])
    assert body["total_size"] > 0


def test_entries_default_returns_tail(client: TestClient) -> None:
    response = client.get(
        "/api/logs/entries", params={"file": LOG_FILE_NAME}
    )

    assert response.status_code == 200
    body = response.json()
    assert body["file"] == LOG_FILE_NAME
    assert [item["level"] for item in body["items"]] == [
        "INFO",
        "WARNING",
        "ERROR",
        "INFO",
    ], "应返回全部条目（尾部窗口）"
    assert body["total_lines"] == 6
    assert body["start_line"] == 0
    assert body["has_more"] is False


def test_entries_level_filter_keeps_traceback(client: TestClient) -> None:
    response = client.get(
        "/api/logs/entries",
        params={"file": LOG_FILE_NAME, "levels": "ERROR"},
    )

    assert response.status_code == 200
    items = response.json()["items"]
    assert len(items) == 1
    assert items[0]["level"] == "ERROR"
    assert "Traceback" in items[0]["text"]


def test_entries_keyword_filter(client: TestClient) -> None:
    response = client.get(
        "/api/logs/entries",
        params={"file": LOG_FILE_NAME, "keyword": "REJECTED"},
    )

    assert response.status_code == 200
    items = response.json()["items"]
    assert [item["level"] for item in items] == ["ERROR"]


def test_entries_before_line_paginates(client: TestClient) -> None:
    first = client.get(
        "/api/logs/entries",
        params={"file": LOG_FILE_NAME, "limit": 2},
    ).json()
    cursor = first["items"][0]["line_no"]

    second = client.get(
        "/api/logs/entries",
        params={"file": LOG_FILE_NAME, "limit": 2, "before_line": cursor},
    )

    assert second.status_code == 200
    body = second.json()
    assert [item["level"] for item in body["items"]] == ["INFO", "WARNING"]
    assert body["has_more"] is False


@pytest.mark.parametrize(
    "file_name",
    ["../smart_trader.log", "/etc/passwd", "other.log", "smart_trader.log.bak"],
)
def test_entries_rejects_path_outside_whitelist(
    client: TestClient, file_name: str
) -> None:
    response = client.get("/api/logs/entries", params={"file": file_name})

    assert response.status_code == 404, "非白名单文件必须返回 404"


def test_entries_missing_file_returns_404(client: TestClient) -> None:
    response = client.get(
        "/api/logs/entries", params={"file": f"{LOG_FILE_NAME}.5"}
    )

    assert response.status_code == 404


@pytest.mark.parametrize(
    "params",
    [
        {"levels": "TRACE"},
        {"limit": 0},
        {"limit": 2001},
        {"before_line": -1},
    ],
)
def test_entries_rejects_invalid_query(
    client: TestClient, params: dict[str, str | int]
) -> None:
    response = client.get(
        "/api/logs/entries", params={"file": LOG_FILE_NAME, **params}
    )

    assert response.status_code == 422


def test_files_returns_empty_when_log_dir_missing(tmp_path: Path) -> None:
    db_path = tmp_path / "smart_trader.db"
    journal = OrderJournal(str(db_path))
    reader = OrderJournalReader(str(db_path))
    commands = CommandStore(str(db_path))
    try:
        with TestClient(
            create_app(
                reader,
                commands,
                token=TEST_TOKEN,
                log_dir=tmp_path / "missing",
            ),
            headers=AUTH_HEADERS,
        ) as instance:
            response = instance.get("/api/logs/files")

        assert response.status_code == 200
        assert response.json() == {"items": [], "total_size": 0}
    finally:
        reader.close()
        commands.close()
        journal.close()
