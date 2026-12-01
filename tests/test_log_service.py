"""运行日志读取: 文件白名单、条目归并、过滤与分页"""

from pathlib import Path

import pytest

from smart_trader.api import log_service
from smart_trader.api.log_service import (
    LOG_FILE_NAME,
    LogFileNotFoundError,
    list_log_files,
    parse_levels,
    read_log_entries,
)


def _line(seconds: int, level: str, message: str) -> str:
    return (
        f"2026-12-01 00:00:{seconds:02d},000 - smart_trader.test - {level} - {message}"
    )


def _write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


def test_list_files_returns_current_then_backups_and_skips_others(
    tmp_path: Path,
) -> None:
    _write(tmp_path / LOG_FILE_NAME, "current")
    _write(tmp_path / f"{LOG_FILE_NAME}.1", "backup-1")
    _write(tmp_path / f"{LOG_FILE_NAME}.2", "backup-2")
    _write(tmp_path / "other.log", "other")
    (tmp_path / f"{LOG_FILE_NAME}.9").mkdir()

    files = list_log_files(tmp_path)

    assert [item.name for item in files] == [
        LOG_FILE_NAME,
        f"{LOG_FILE_NAME}.1",
        f"{LOG_FILE_NAME}.2",
    ], f"应只返回白名单文件且当前文件在最前, 实际 {[item.name for item in files]}"
    assert files[0].is_current is True, "当前日志文件必须标记 is_current"
    assert files[0].size == len(b"current")
    assert files[0].modified_at.endswith("+00:00"), "修改时间必须是 UTC ISO 格式"


def test_list_files_returns_empty_when_directory_missing(tmp_path: Path) -> None:
    assert list_log_files(tmp_path / "missing") == [], "目录不存在应返回空列表"


def test_read_tail_returns_last_entries_and_total_lines(tmp_path: Path) -> None:
    _write(
        tmp_path / LOG_FILE_NAME,
        "\n".join(_line(index, "INFO", f"message-{index}") for index in range(10))
        + "\n",
    )

    page = read_log_entries(tmp_path, LOG_FILE_NAME, limit=3)

    assert [item.text.rsplit("message-", 1)[1] for item in page.items] == [
        "7",
        "8",
        "9",
    ], "应返回最后三条日志"
    assert page.total_lines == 10
    assert page.start_line == 7, "start_line 必须是绝对行号"
    assert page.end_line == 10
    assert page.has_more is True, "更早还有日志时必须标记 has_more"


def test_before_line_paginates_older_entries(tmp_path: Path) -> None:
    _write(
        tmp_path / LOG_FILE_NAME,
        "\n".join(_line(index, "INFO", f"message-{index}") for index in range(10))
        + "\n",
    )

    page = read_log_entries(tmp_path, LOG_FILE_NAME, limit=3, before_line=7)
    assert [item.text.rsplit("message-", 1)[1] for item in page.items] == [
        "4",
        "5",
        "6",
    ]
    assert page.has_more is True

    oldest = read_log_entries(tmp_path, LOG_FILE_NAME, limit=3, before_line=1)
    assert [item.text.rsplit("message-", 1)[1] for item in oldest.items] == ["0"]
    assert oldest.has_more is False, "没有更早条目时 has_more 必须为 False"


def test_level_filter_keeps_whole_traceback_entry(tmp_path: Path) -> None:
    _write(
        tmp_path / LOG_FILE_NAME,
        "\n".join(
            [
                _line(0, "INFO", "started"),
                _line(1, "ERROR", "order rejected"),
                "Traceback (most recent call last):",
                '  File "x.py", line 1, in <module>',
                "SmartTraderError: order rejected",
                _line(2, "INFO", "recovered"),
            ]
        )
        + "\n",
    )

    page = read_log_entries(tmp_path, LOG_FILE_NAME, levels=frozenset({"ERROR"}))

    assert len(page.items) == 1, f"按 ERROR 过滤应只剩一条错误条目, 实际 {page.items}"
    assert page.items[0].level == "ERROR"
    assert "Traceback" in page.items[0].text, "异常堆栈必须归并进错误条目"
    assert "SmartTraderError" in page.items[0].text


def test_keyword_filter_is_case_insensitive(tmp_path: Path) -> None:
    _write(
        tmp_path / LOG_FILE_NAME,
        "\n".join(
            [
                _line(0, "INFO", "order accepted"),
                _line(1, "WARNING", "ORDER Rejected"),
            ]
        )
        + "\n",
    )

    page = read_log_entries(tmp_path, LOG_FILE_NAME, keyword="rejected")

    assert [item.level for item in page.items] == ["WARNING"], "关键词应忽略大小写"


def test_entries_without_header_are_grouped_as_unknown_level(tmp_path: Path) -> None:
    _write(
        tmp_path / LOG_FILE_NAME,
        "Traceback (most recent call last):\n  File \"x.py\", line 1\n",
    )

    page = read_log_entries(tmp_path, LOG_FILE_NAME)

    assert len(page.items) == 1
    assert page.items[0].level is None
    assert page.items[0].text.startswith("Traceback")


def test_long_entry_is_truncated_and_flagged(tmp_path: Path) -> None:
    long_message = "x" * (log_service.MAX_ENTRY_CHARS + 500)
    _write(tmp_path / LOG_FILE_NAME, _line(0, "INFO", long_message) + "\n")

    page = read_log_entries(tmp_path, LOG_FILE_NAME)

    assert len(page.items) == 1
    assert page.items[0].truncated is True, "超长日志必须标记截断"
    assert len(page.items[0].text) == log_service.MAX_ENTRY_CHARS


def test_crlf_and_invalid_bytes_do_not_break_reading(tmp_path: Path) -> None:
    path = tmp_path / LOG_FILE_NAME
    path.write_bytes(
        (_line(0, "INFO", "crlf line") + "\r\n").encode("utf-8")
        + b"\xff\xfe broken bytes\r\n"
        + (_line(1, "ERROR", "after") + "\r\n").encode("utf-8")
    )

    page = read_log_entries(tmp_path, LOG_FILE_NAME)

    assert all("\r" not in item.text for item in page.items), "返回文本不得残留 CR"
    assert [item.level for item in page.items] == ["INFO", "ERROR"]
    assert "broken bytes" in page.items[0].text, "无法解码的续行应并入上一条目"


@pytest.mark.parametrize(
    "file_name",
    [
        "../smart_trader.log",
        "/etc/passwd",
        "other.log",
        f"{LOG_FILE_NAME}.bak",
        "",
    ],
)
def test_rejects_files_outside_whitelist(
    tmp_path: Path, file_name: str
) -> None:
    _write(tmp_path / LOG_FILE_NAME, _line(0, "INFO", "ok") + "\n")

    with pytest.raises(LogFileNotFoundError):
        read_log_entries(tmp_path, file_name)


def test_rejects_symlink_escaping_log_dir(tmp_path: Path) -> None:
    outside = _write(tmp_path / "outside.log", _line(0, "INFO", "secret") + "\n")
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    (log_dir / LOG_FILE_NAME).symlink_to(outside)

    with pytest.raises(LogFileNotFoundError):
        read_log_entries(log_dir, LOG_FILE_NAME)


def test_missing_file_raises_not_found(tmp_path: Path) -> None:
    with pytest.raises(LogFileNotFoundError):
        read_log_entries(tmp_path, f"{LOG_FILE_NAME}.3")


def test_empty_file_returns_empty_page(tmp_path: Path) -> None:
    _write(tmp_path / LOG_FILE_NAME, "")

    page = read_log_entries(tmp_path, LOG_FILE_NAME)

    assert page.items == []
    assert page.start_line is None
    assert page.end_line is None
    assert page.total_lines == 0
    assert page.has_more is False


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, None),
        ("", None),
        ("ERROR", frozenset({"ERROR"})),
        ("error, warning", frozenset({"ERROR", "WARNING"})),
        (" INFO , ERROR ", frozenset({"INFO", "ERROR"})),
    ],
)
def test_parse_levels_accepts_known_levels(
    raw: str | None, expected: frozenset[str] | None
) -> None:
    assert parse_levels(raw) == expected


def test_parse_levels_rejects_unknown_level() -> None:
    with pytest.raises(ValueError, match="TRACE"):
        parse_levels("ERROR,TRACE")


def test_active_log_dir_prefers_initialized_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from smart_trader import log as log_module

    monkeypatch.setattr(log_module, "_active_log_dir", None)
    monkeypatch.setenv("LOG_DIR", str(tmp_path / "env-logs"))
    assert log_module.active_log_dir() == str(tmp_path / "env-logs")

    monkeypatch.setattr(
        log_module, "_active_log_dir", str(tmp_path / "active-logs")
    )
    assert log_module.active_log_dir() == str(tmp_path / "active-logs")
