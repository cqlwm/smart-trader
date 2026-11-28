import type { RoundView } from "../api/types";
import { EmptyState, Pill, PnL, StatCard } from "./ui";
import {
  formatNumber,
  formatSigned,
  formatUtc,
  roundCloseReasonLabel,
  roundStatusLabel,
} from "../utils/format";

const statusVariant: Record<
  RoundView["status"],
  "green" | "blue" | "dim"
> = {
  running: "green",
  closing: "blue",
  closed: "dim",
};

function progressOf(round: RoundView): number | null {
  if (round.target_amount <= 0) {
    return null;
  }
  return Math.max(0, Math.min(1, round.total_pnl / round.target_amount));
}

function CurrentRoundPanel({ round }: { round: RoundView }) {
  const progress = progressOf(round);
  const goalText =
    round.target_amount > 0
      ? `目标 ${formatSigned(round.target_amount)}`
      : "轮次目标未启用";
  return (
    <section className="panel reveal" aria-label="当前轮次">
      <div className="panel-head">
        <div>
          <h2 className="panel-title">当前轮次 #{round.seq}</h2>
          <span className="panel-sub mono">
            ROUND {round.id} · {formatUtc(round.started_at)} UTC
          </span>
        </div>
        <Pill variant={statusVariant[round.status]}>
          {roundStatusLabel[round.status]}
        </Pill>
      </div>

      <div className="stat-grid round-stat-grid">
        <StatCard
          label="本轮累计盈亏 / TOTAL"
          value={formatSigned(round.total_pnl)}
          sub={`已实现 ${formatSigned(round.realized_pnl)} · 浮动 ${formatSigned(round.unrealized_pnl)}`}
          tone={
            round.total_pnl > 0
              ? "positive"
              : round.total_pnl < 0
                ? "negative"
                : "neutral"
          }
        />
        <StatCard
          label="最大浮亏 / R"
          value={formatNumber(round.max_loss)}
          sub="本轮累计盈亏最低点（含单层止损）"
          tone="amber"
        />
        <StatCard
          label="本轮目标 / TARGET"
          value={round.target_amount > 0 ? formatSigned(round.target_amount) : "—"}
          sub={goalText}
        />
        <StatCard
          label="目标进度 / PROGRESS"
          value={progress === null ? "—" : `${(progress * 100).toFixed(1)}%`}
          sub={
            progress === null
              ? "启用轮次止盈后显示"
              : `${formatSigned(round.total_pnl)} / ${formatSigned(round.target_amount)}`
          }
          tone={progress !== null && progress >= 1 ? "positive" : "neutral"}
        />
      </div>

      {progress !== null ? (
        <div className="round-progress-wrap">
          <div className="round-progress" aria-hidden="true">
            <span style={{ width: `${progress * 100}%` }} />
          </div>
          <span className="mono dim">
            {round.status === "closing" ? "收尾中 · 禁止开新仓" : "运行中"}
          </span>
        </div>
      ) : null}
    </section>
  );
}

export function RoundTable({
  rounds,
  emptyTitle,
  emptyHint,
}: {
  rounds: RoundView[];
  emptyTitle: string;
  emptyHint: string;
}) {
  if (rounds.length === 0) {
    return <EmptyState title={emptyTitle} hint={emptyHint} />;
  }

  const current = rounds.find((round) => round.status !== "closed");

  return (
    <>
      {current ? <CurrentRoundPanel round={current} /> : null}

      <section className="panel reveal">
        <div className="panel-head">
          <div>
            <h2 className="panel-title">轮次历史</h2>
            <span className="panel-sub mono">
              ROUNDS · {rounds.length} ROWS
            </span>
          </div>
          <span className="panel-note">以每一轮为统计单元</span>
        </div>
        <div className="table-scroll">
          <table className="data-table">
            <thead>
              <tr>
                <th>轮次 / ROUND</th>
                <th>状态</th>
                <th>累计盈亏</th>
                <th>已实现</th>
                <th>浮动</th>
                <th>最大浮亏 R</th>
                <th>目标</th>
                <th>结束原因</th>
                <th>开始 / 结束</th>
              </tr>
            </thead>
            <tbody>
              {rounds.map((round) => (
                <tr key={round.id}>
                  <td className="mono">#{round.seq}</td>
                  <td>
                    <Pill variant={statusVariant[round.status]}>
                      {roundStatusLabel[round.status]}
                    </Pill>
                  </td>
                  <td>
                    <PnL value={round.total_pnl} />
                  </td>
                  <td>
                    <PnL value={round.realized_pnl} />
                  </td>
                  <td>
                    <PnL value={round.unrealized_pnl} />
                  </td>
                  <td>
                    <span className="mono">{formatNumber(round.max_loss)}</span>
                  </td>
                  <td className="mono">
                    {round.target_amount > 0
                      ? formatSigned(round.target_amount)
                      : "—"}
                  </td>
                  <td>
                    {round.close_reason
                      ? roundCloseReasonLabel[round.close_reason]
                      : "—"}
                  </td>
                  <td className="mono dim">
                    {formatUtc(round.started_at)}
                    <br />
                    {round.closed_at ? formatUtc(round.closed_at) : "—"}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>
    </>
  );
}
