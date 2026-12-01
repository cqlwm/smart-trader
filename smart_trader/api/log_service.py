"""运行日志读取: 文件白名单、条目归并、过滤与分页

读取语义:
- 文件名为 `smart_trader.log` 或其轮转备份 `smart_trader.log.N`，其余一律拒绝；
- 日志按条目返回：匹配格式头的行开启新条目，后续不匹配的行（异常堆栈）并入上一条；
- 读取是流式的：只保留目标窗口，不把整个文件读进内存；
- 分页以条目首行的绝对行号为游标（`before_line`），文件只追加时游标稳定。
"""

import re
from collections import deque
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

from smart_trader.api.schemas import LogEntryPage, LogEntryView, LogFileView

LOG_FILE_NAME = "smart_trader.log"
MAX_LIMIT = 2000
MAX_ENTRY_CHARS = 8000

_LEVELS = frozenset({"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"})
_BACKUP_RE = re.compile(rf"^{re.escape(LOG_FILE_NAME)}\.(\d+)$")
_BACKUP_INDEX_RE = re.compile(r"\.(\d+)$")
_HEADER_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3} - .+? - (?P<level>[A-Z]+) - "
)


class LogFileNotFoundError(Exception):
    """日志文件不存在，或文件名不在白名单内"""


def parse_levels(raw: str | None) -> frozenset[str] | None:
    """解析逗号分隔的级别过滤参数；空值表示不过滤

    @raise ValueError: 出现未知级别
    """
    if raw is None:
        return None
    levels = frozenset(
        part.strip().upper() for part in raw.split(",") if part.strip()
    )
    unknown = levels - _LEVELS
    if unknown:
        raise ValueError(f"未知的日志级别: {', '.join(sorted(unknown))}")
    return levels or None


def list_log_files(log_dir: Path) -> list[LogFileView]:
    """列出当前日志与轮转备份：当前文件在前，备份按序号升序（.1 最新）"""
    try:
        root = log_dir.resolve(strict=True)
    except OSError:
        return []
    if not root.is_dir():
        return []

    try:
        children = list(root.iterdir())
    except OSError:
        return []

    found: list[tuple[str, int, float]] = []
    for path in children:
        if not _is_allowed_name(path.name) or path.is_symlink():
            continue
        try:
            if not path.is_file():
                continue
            stat = path.stat()
        except OSError:
            continue
        found.append((path.name, stat.st_size, stat.st_mtime))

    found.sort(key=lambda item: _sort_key(item[0]))
    return [
        LogFileView(
            name=name,
            size=size,
            modified_at=_iso(mtime),
            is_current=name == LOG_FILE_NAME,
        )
        for name, size, mtime in found
    ]


def read_log_entries(
    log_dir: Path,
    file_name: str,
    *,
    limit: int = 300,
    before_line: int | None = None,
    levels: frozenset[str] | None = None,
    keyword: str | None = None,
) -> LogEntryPage:
    """读取日志条目窗口

    @param limit 最多返回的条目数（调用方负责范围校验）
    @param before_line 只返回首行行号小于该值的条目；None 表示取尾部
    @param levels 级别过滤；None/空集表示不过滤
    @param keyword 大小写不敏感的子串过滤，作用于整条条目（含堆栈）
    @raise LogFileNotFoundError: 文件名非法或文件不存在
    """
    if limit < 1:
        raise ValueError("limit 必须大于 0")

    path = _resolve_file(log_dir, file_name)
    stat = path.stat()
    needle = keyword.strip().casefold() if keyword and keyword.strip() else None

    window: deque[tuple[LogEntryView, int]] = deque(maxlen=limit)
    older_matched = 0
    total_lines = 0

    try:
        for start, level, text, end in _iter_entries(path):
            total_lines = end
            if before_line is not None and start >= before_line:
                continue
            if levels and level not in levels:
                continue
            if needle is not None and needle not in text.casefold():
                continue
            if len(window) == limit:
                older_matched += 1
            window.append((_entry_view(start, level, text), end))
    except FileNotFoundError as exc:
        raise LogFileNotFoundError(file_name) from exc

    items = [item for item, _ in window]
    return LogEntryPage(
        file=file_name,
        items=items,
        start_line=items[0].line_no if items else None,
        end_line=window[-1][1] if window else None,
        has_more=older_matched > 0,
        total_lines=total_lines,
        size=stat.st_size,
        modified_at=_iso(stat.st_mtime),
    )


def _is_allowed_name(name: str) -> bool:
    if name == LOG_FILE_NAME:
        return True
    return _BACKUP_RE.fullmatch(name) is not None


def _sort_key(name: str) -> tuple[int, int]:
    if name == LOG_FILE_NAME:
        return (0, 0)
    match = _BACKUP_INDEX_RE.search(name)
    return (1, int(match.group(1)) if match else 0)


def _resolve_file(log_dir: Path, file_name: str) -> Path:
    """把白名单文件名解析为日志目录内的真实文件；拒绝路径穿越与符号链接逃逸"""
    if not _is_allowed_name(file_name):
        raise LogFileNotFoundError(file_name)
    try:
        root = log_dir.resolve(strict=True)
        path = (root / file_name).resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise LogFileNotFoundError(file_name) from exc
    if path.parent != root or not path.is_file():
        raise LogFileNotFoundError(file_name)
    return path


def _iter_entries(
    path: Path,
) -> Iterator[tuple[int, str | None, str, int]]:
    """流式产出 (首行行号, 级别, 条目文本, 结束行号)"""
    start: int | None = None
    level: str | None = None
    lines: list[str] = []
    line_no = -1

    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for line_no, raw in enumerate(handle):
            line = raw.rstrip("\n")
            match = _HEADER_RE.match(line)
            if match:
                if start is not None:
                    yield start, level, "\n".join(lines), line_no
                start = line_no
                level = match.group("level")
                lines = [line]
            elif start is None:
                # 文件开头没有格式头（旧格式 / 从轮转备份续读的堆栈）
                start = line_no
                level = None
                lines = [line]
            else:
                lines.append(line)

    if start is not None:
        yield start, level, "\n".join(lines), line_no + 1


def _entry_view(line_no: int, level: str | None, text: str) -> LogEntryView:
    truncated = len(text) > MAX_ENTRY_CHARS
    return LogEntryView(
        line_no=line_no,
        level=level,
        text=text[:MAX_ENTRY_CHARS] if truncated else text,
        truncated=truncated,
    )


def _iso(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, UTC).isoformat()
