import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
} from "react";

import { fetchLogEntries, useLogEntries, useLogFiles } from "../api/hooks";
import type { LogEntryPage, LogEntryView } from "../api/types";
import {
  EmptyState,
  ErrorPanel,
  LoadingBlock,
  PageHeader,
  RefreshButton,
} from "../components/ui";
import { formatNumber, formatUtc } from "../utils/format";

const PAGE_SIZE = 500;
const LEVELS = ["ERROR", "WARNING", "INFO", "DEBUG"] as const;
type Level = (typeof LEVELS)[number];

function messageOf(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

function formatBytes(size: number): string {
  if (size < 1024) {
    return `${size} B`;
  }
  if (size < 1024 * 1024) {
    return `${(size / 1024).toFixed(1)} KB`;
  }
  return `${(size / (1024 * 1024)).toFixed(2)} MB`;
}

function levelClass(level: string | null): string {
  return level ? `is-${level.toLowerCase()}` : "is-unknown";
}

function LogEntryRow({
  entry,
  wrap,
}: {
  entry: LogEntryView;
  wrap: boolean;
}) {
  return (
    <div className={`log-entry ${levelClass(entry.level)}`}>
      <span className="log-line-no">{entry.line_no + 1}</span>
      <pre className={`log-text ${wrap ? "is-wrap" : ""}`}>{entry.text}</pre>
      {entry.truncated ? <span className="log-truncated">已截断</span> : null}
    </div>
  );
}

export function LogsPage() {
  const files = useLogFiles();
  const [file, setFile] = useState("");
  const [levels, setLevels] = useState<Set<Level>>(() => new Set());
  const [keyword, setKeyword] = useState("");
  const [debouncedKeyword, setDebouncedKeyword] = useState("");
  const [follow, setFollow] = useState(true);
  const [wrap, setWrap] = useState(false);
  const [olderPages, setOlderPages] = useState<LogEntryPage[]>([]);
  const [loadingOlder, setLoadingOlder] = useState(false);
  const [olderError, setOlderError] = useState<string | null>(null);

  const scrollRef = useRef<HTMLDivElement>(null);
  const prevScrollHeight = useRef(0);
  const loadingOlderRef = useRef(false);

  const levelsParam = Array.from(levels).sort().join(",");
  const query = {
    file,
    limit: PAGE_SIZE,
    beforeLine: null,
    levels: levelsParam,
    keyword: debouncedKeyword,
  };
  const tail = useLogEntries(query, follow, file !== "");

  const filterKey = `${file}|${levelsParam}|${debouncedKeyword}`;
  const filterKeyRef = useRef(filterKey);
  filterKeyRef.current = filterKey;

  useEffect(() => {
    if (!files.data) {
      return;
    }
    const names = new Set(files.data.items.map((item) => item.name));
    if (file === "" || !names.has(file)) {
      const preferred =
        files.data.items.find((item) => item.is_current) ?? files.data.items[0];
      setFile(preferred?.name ?? "");
    }
  }, [file, files.data]);

  useEffect(() => {
    const timer = window.setTimeout(
      () => setDebouncedKeyword(keyword.trim()),
      300,
    );
    return () => window.clearTimeout(timer);
  }, [keyword]);

  useEffect(() => {
    setOlderPages([]);
    setOlderError(null);
    prevScrollHeight.current = 0;
  }, [filterKey]);

  const scrollToBottom = useCallback(() => {
    const element = scrollRef.current;
    if (element !== null) {
      element.scrollTop = element.scrollHeight;
    }
  }, []);

  useEffect(() => {
    if (follow) {
      scrollToBottom();
    }
  }, [follow, tail.data, scrollToBottom]);

  useLayoutEffect(() => {
    const element = scrollRef.current;
    if (element === null || prevScrollHeight.current === 0) {
      return;
    }
    element.scrollTop += element.scrollHeight - prevScrollHeight.current;
    prevScrollHeight.current = 0;
  }, [olderPages]);

  function handleScroll() {
    const element = scrollRef.current;
    if (element === null) {
      return;
    }
    const atBottom =
      element.scrollHeight - element.scrollTop - element.clientHeight < 40;
    if (!atBottom && follow) {
      setFollow(false);
    }
  }

  function toggleLevel(level: Level) {
    setLevels((current) => {
      const next = new Set(current);
      if (next.has(level)) {
        next.delete(level);
      } else {
        next.add(level);
      }
      return next;
    });
  }

  async function loadOlder() {
    const base =
      olderPages.length > 0 ? olderPages[olderPages.length - 1] : tail.data;
    if (base === undefined || base.start_line === null || loadingOlderRef.current) {
      return;
    }
    loadingOlderRef.current = true;
    setLoadingOlder(true);
    setOlderError(null);
    prevScrollHeight.current = scrollRef.current?.scrollHeight ?? 0;
    const requestedKey = filterKey;
    try {
      const page = await fetchLogEntries({
        ...query,
        beforeLine: base.start_line,
      });
      if (filterKeyRef.current !== requestedKey) {
        return;
      }
      setOlderPages((current) => [...current, page]);
    } catch (error) {
      if (filterKeyRef.current === requestedKey) {
        prevScrollHeight.current = 0;
        setOlderError(messageOf(error));
      }
    } finally {
      loadingOlderRef.current = false;
      setLoadingOlder(false);
    }
  }

  function resetToLatest() {
    setOlderPages([]);
    setFollow(true);
    void tail.refetch();
  }

  function refresh() {
    void files.refetch();
    void tail.refetch();
  }

  const olderItems = olderPages.flatMap((page) => page.items);
  const items: LogEntryView[] = [...olderItems, ...(tail.data?.items ?? [])];
  const hasOlder =
    olderPages.length > 0
      ? olderPages[olderPages.length - 1].has_more
      : tail.data?.has_more === true;

  const meta =
    tail.data !== undefined
      ? `${formatBytes(tail.data.size)} · ${formatNumber(tail.data.total_lines)} 行 · ${formatUtc(tail.data.modified_at)}`
      : "—";

  const emptyFiles = files.isSuccess && files.data.items.length === 0;

  return (
    <section>
      <PageHeader
        kicker="P6 / RUNTIME LOGS"
        title="日志"
        description="远程查看服务器运行日志，定位异常、订单动作与策略状态"
        meta={meta}
        actions={
          <RefreshButton
            onClick={refresh}
            busy={files.isFetching || tail.isFetching}
          />
        }
      />

      {files.isPending ? <LoadingBlock label="读取日志文件列表" /> : null}

      {files.isError ? (
        <ErrorPanel message={messageOf(files.error)} onRetry={refresh} />
      ) : null}

      {emptyFiles ? (
        <EmptyState
          title="暂无日志文件"
          hint="请确认 LOG_DIR 已配置且服务已产生日志"
        />
      ) : null}

      {files.isSuccess && !emptyFiles ? (
        <div className="panel log-panel">
          <div className="log-toolbar">
            <label className="field">
              文件
              <select
                value={file}
                onChange={(event) => setFile(event.target.value)}
              >
                {files.data.items.map((item) => (
                  <option key={item.name} value={item.name}>
                    {item.name}
                    {item.is_current ? " · 当前" : ""}（{formatBytes(item.size)}）
                  </option>
                ))}
              </select>
            </label>

            <div className="chip-row">
              <button
                type="button"
                className={`chip ${levels.size === 0 ? "is-active" : ""}`}
                onClick={() => setLevels(new Set())}
              >
                全部
              </button>
              {LEVELS.map((level) => (
                <button
                  key={level}
                  type="button"
                  className={`chip level-chip-${level.toLowerCase()} ${
                    levels.has(level) ? "is-active" : ""
                  }`}
                  onClick={() => toggleLevel(level)}
                >
                  {level}
                </button>
              ))}
            </div>

            <label className="field log-search">
              关键词
              <input
                type="text"
                value={keyword}
                placeholder="策略键 / 订单号 / 错误码"
                onChange={(event) => setKeyword(event.target.value)}
              />
            </label>

            <label className="log-toggle">
              <input
                type="checkbox"
                checked={follow}
                onChange={(event) => setFollow(event.target.checked)}
              />
              自动跟随
            </label>
            <label className="log-toggle">
              <input
                type="checkbox"
                checked={wrap}
                onChange={(event) => setWrap(event.target.checked)}
              />
              自动换行
            </label>
          </div>

          {tail.isPending ? <LoadingBlock label="读取日志" /> : null}

          {tail.isError && tail.data === undefined ? (
            <ErrorPanel message={messageOf(tail.error)} onRetry={refresh} />
          ) : null}

          {tail.isSuccess || tail.data !== undefined ? (
            <>
              {tail.isError ? (
                <div className="log-inline-error">
                  刷新失败：{messageOf(tail.error)}
                </div>
              ) : null}
              {olderError !== null ? (
                <div className="log-inline-error">加载更早失败：{olderError}</div>
              ) : null}

              <div
                className="log-viewer"
                ref={scrollRef}
                onScroll={handleScroll}
              >
                {hasOlder ? (
                  <button
                    type="button"
                    className="log-more"
                    onClick={() => void loadOlder()}
                    disabled={loadingOlder}
                  >
                    {loadingOlder ? "加载中..." : "加载更早"}
                  </button>
                ) : null}

                {items.map((entry) => (
                  <LogEntryRow
                    key={`${entry.line_no}-${entry.level ?? "unknown"}`}
                    entry={entry}
                    wrap={wrap}
                  />
                ))}

                {items.length === 0 ? (
                  <EmptyState
                    title="暂无日志"
                    hint="当前文件或过滤条件没有匹配内容"
                  />
                ) : null}
              </div>

              {!follow ? (
                <button
                  type="button"
                  className="log-follow"
                  onClick={resetToLatest}
                >
                  回到最新 ↓
                </button>
              ) : null}
            </>
          ) : null}
        </div>
      ) : null}
    </section>
  );
}
