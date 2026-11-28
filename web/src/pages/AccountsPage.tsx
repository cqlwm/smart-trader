import { useEffect, useState } from "react";

import {
  useCreateExchangeAccount,
  useExchangeAccounts,
  useTestExchangeAccount,
  useUpdateExchangeAccount,
} from "../api/hooks";
import type {
  ExchangeAccountCreateRequest,
  ExchangeAccountType,
  ExchangeAccountUpdateRequest,
  ExchangeAccountView,
} from "../api/types";
import {
  EmptyState,
  ErrorPanel,
  LoadingBlock,
  PageHeader,
  Pill,
  RefreshButton,
} from "../components/ui";
import {
  accountStatusLabel,
  accountTypeLabel,
  formatUtc,
} from "../utils/format";

interface AccountDraft {
  name: string;
  accountType: ExchangeAccountType;
  apiKey: string;
  apiSecret: string;
  paperInitialBalance: string;
  paperFeeRate: string;
  paperSlippageRate: string;
  enabled: boolean;
}

const emptyDraft: AccountDraft = {
  name: "",
  accountType: "live",
  apiKey: "",
  apiSecret: "",
  paperInitialBalance: "10000",
  paperFeeRate: "0.0005",
  paperSlippageRate: "0",
  enabled: true,
};

function messageOf(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

function parseNumber(label: string, raw: string): number {
  const trimmed = raw.trim();
  const value = Number(trimmed);
  if (trimmed === "" || !Number.isFinite(value)) {
    throw new Error(`${label} 必须是数字`);
  }
  return value;
}

function draftFrom(account: ExchangeAccountView): AccountDraft {
  return {
    name: account.name,
    accountType: account.account_type,
    apiKey: "",
    apiSecret: "",
    paperInitialBalance: String(account.paper_initial_balance),
    paperFeeRate: String(account.paper_fee_rate),
    paperSlippageRate: String(account.paper_slippage_rate),
    enabled: account.enabled,
  };
}

export function AccountsPage() {
  const accounts = useExchangeAccounts();
  const createAccount = useCreateExchangeAccount();
  const updateAccount = useUpdateExchangeAccount();
  const testAccount = useTestExchangeAccount();
  const [editing, setEditing] = useState<ExchangeAccountView | null>(null);
  const [creating, setCreating] = useState(false);
  const [draft, setDraft] = useState<AccountDraft>(emptyDraft);
  const [formError, setFormError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  useEffect(() => {
    if (editing !== null) {
      setDraft(draftFrom(editing));
    }
  }, [editing]);

  function startCreate() {
    setCreating(true);
    setEditing(null);
    setDraft(emptyDraft);
    setFormError(null);
    setNotice(null);
  }

  function startEdit(account: ExchangeAccountView) {
    setCreating(false);
    setEditing(account);
    setFormError(null);
    setNotice(null);
  }

  function cancelForm() {
    setCreating(false);
    setEditing(null);
    setFormError(null);
  }

  function patch<K extends keyof AccountDraft>(key: K, value: AccountDraft[K]) {
    setDraft((current) => ({ ...current, [key]: value }));
  }

  async function save() {
    setFormError(null);
    setNotice(null);
    try {
      const paper = draft.accountType === "paper";
      if (creating) {
        const body: ExchangeAccountCreateRequest = {
          name: draft.name.trim(),
          exchange: "binance",
          account_type: draft.accountType,
          api_key: paper ? null : draft.apiKey.trim() || null,
          api_secret: paper ? null : draft.apiSecret.trim() || null,
          paper_initial_balance: paper
            ? parseNumber("初始资金", draft.paperInitialBalance)
            : 10000,
          paper_fee_rate: paper
            ? parseNumber("手续费率", draft.paperFeeRate)
            : 0.0005,
          paper_slippage_rate: paper
            ? parseNumber("滑点率", draft.paperSlippageRate)
            : 0,
          enabled: draft.enabled,
        };
        const created = await createAccount.mutateAsync(body);
        setNotice(`账户 ${created.name} 已创建。`);
      } else if (editing !== null) {
        const body: ExchangeAccountUpdateRequest = {
          expected_version: editing.version,
          name: draft.name.trim(),
          enabled: draft.enabled,
        };
        if (!paper && draft.apiKey.trim() && draft.apiSecret.trim()) {
          body.api_key = draft.apiKey.trim();
          body.api_secret = draft.apiSecret.trim();
        }
        if (paper) {
          body.paper_initial_balance = parseNumber(
            "初始资金",
            draft.paperInitialBalance,
          );
          body.paper_fee_rate = parseNumber(
            "手续费率",
            draft.paperFeeRate,
          );
          body.paper_slippage_rate = parseNumber(
            "滑点率",
            draft.paperSlippageRate,
          );
        }
        const updated = await updateAccount.mutateAsync({
          accountId: editing.id,
          body,
        });
        setNotice(`账户 ${updated.name} 已保存；密钥更新需重启 run.py 生效。`);
        setEditing(updated);
      }
      setCreating(false);
    } catch (error) {
      setFormError(messageOf(error));
    }
  }

  async function toggleEnabled(account: ExchangeAccountView) {
    setNotice(null);
    setFormError(null);
    try {
      await updateAccount.mutateAsync({
        accountId: account.id,
        body: {
          expected_version: account.version,
          enabled: !account.enabled,
        },
      });
      setNotice(
        `账户 ${account.name} 已${account.enabled ? "停用" : "启用"}。`,
      );
    } catch (error) {
      setFormError(messageOf(error));
    }
  }

  async function test(account: ExchangeAccountView) {
    setNotice(null);
    setFormError(null);
    try {
      const result = await testAccount.mutateAsync(account.id);
      setNotice(
        `${account.name}: ${accountStatusLabel[result.status]}${
          result.message ? ` · ${result.message}` : ""
        }`,
      );
    } catch (error) {
      setFormError(messageOf(error));
    }
  }

  const showForm = creating || editing !== null;
  const paper = draft.accountType === "paper";
  const busy = createAccount.isPending || updateAccount.isPending;

  return (
    <>
      <PageHeader
        kicker="03 / ACCOUNTS"
        title="交易所账户"
        description="策略在创建时选择账户；实盘 / Demo 密钥只写不读，内部模拟盘使用公共行情在本地撮合。"
        meta={
          accounts.data ? `${accounts.data.length} 个账户` : undefined
        }
        actions={
          <div className="config-head-actions">
            <button
              type="button"
              className="button button-amber"
              onClick={startCreate}
            >
              新建账户
            </button>
            <RefreshButton
              onClick={() => {
                void accounts.refetch();
              }}
              busy={accounts.isFetching}
            />
          </div>
        }
      />

      {notice ? <div className="config-notice reveal">{notice}</div> : null}
      {formError ? (
        <div className="config-error config-error-block reveal">
          {formError}
        </div>
      ) : null}

      {showForm ? (
        <section className="panel config-editor reveal">
          <div className="panel-head">
            <div>
              <h2 className="panel-title">
                {creating ? "新建交易所账户" : `编辑 ${editing?.name ?? ""}`}
              </h2>
              <span className="panel-sub mono">
                {creating ? "CREATE ACCOUNT" : `VERSION ${editing?.version}`}
              </span>
            </div>
            <span className="panel-note">
              密钥不会回显；留空表示不修改
            </span>
          </div>

          <div className="config-form">
            <div className="config-section">
              <div className="config-section-title">账户</div>
              <div className="config-grid">
                <label className="config-field">
                  <span>账户名称</span>
                  <input
                    type="text"
                    value={draft.name}
                    onChange={(event) => patch("name", event.target.value)}
                  />
                </label>
                <label className="config-field">
                  <span>账户类型 · 创建后不可变</span>
                  <select
                    value={draft.accountType}
                    disabled={!creating}
                    onChange={(event) =>
                      patch(
                        "accountType",
                        event.target.value as ExchangeAccountType,
                      )
                    }
                  >
                    <option value="live">live · 币安实盘</option>
                    <option value="demo">demo · 币安 Demo</option>
                    <option value="paper">paper · 内部模拟盘</option>
                  </select>
                </label>
                <label className="config-toggle config-field">
                  <input
                    type="checkbox"
                    checked={draft.enabled}
                    onChange={(event) =>
                      patch("enabled", event.target.checked)
                    }
                  />
                  <span>启用</span>
                </label>
              </div>
            </div>

            {paper ? (
              <div className="config-section">
                <div className="config-section-title">模拟盘参数</div>
                <div className="config-grid">
                  <label className="config-field">
                    <span>初始资金（USDT）</span>
                    <input
                      type="text"
                      inputMode="decimal"
                      value={draft.paperInitialBalance}
                      onChange={(event) =>
                        patch("paperInitialBalance", event.target.value)
                      }
                    />
                  </label>
                  <label className="config-field">
                    <span>手续费率</span>
                    <input
                      type="text"
                      inputMode="decimal"
                      value={draft.paperFeeRate}
                      onChange={(event) =>
                        patch("paperFeeRate", event.target.value)
                      }
                    />
                  </label>
                  <label className="config-field">
                    <span>滑点率</span>
                    <input
                      type="text"
                      inputMode="decimal"
                      value={draft.paperSlippageRate}
                      onChange={(event) =>
                        patch("paperSlippageRate", event.target.value)
                      }
                    />
                  </label>
                </div>
              </div>
            ) : (
              <div className="config-section">
                <div className="config-section-title">API 凭据</div>
                <div className="config-grid">
                  <label className="config-field">
                    <span>API Key</span>
                    <input
                      type="password"
                      autoComplete="off"
                      value={draft.apiKey}
                      placeholder={
                        creating ? "必填" : "留空表示不修改"
                      }
                      onChange={(event) =>
                        patch("apiKey", event.target.value)
                      }
                    />
                  </label>
                  <label className="config-field">
                    <span>API Secret</span>
                    <input
                      type="password"
                      autoComplete="off"
                      value={draft.apiSecret}
                      placeholder={
                        creating ? "必填" : "留空表示不修改"
                      }
                      onChange={(event) =>
                        patch("apiSecret", event.target.value)
                      }
                    />
                  </label>
                </div>
                <p className="config-hint">
                  密钥加密存储在服务端，接口只返回掩码；更新密钥需重启
                  run.py 才生效。
                </p>
              </div>
            )}

            <div className="config-form-foot">
              <button
                type="button"
                className="button button-amber"
                onClick={() => {
                  void save();
                }}
                disabled={busy}
              >
                {busy ? "保存中" : "保存"}
              </button>
              <button
                type="button"
                className="button"
                onClick={cancelForm}
                disabled={busy}
              >
                取消
              </button>
            </div>
          </div>
        </section>
      ) : null}

      {accounts.isPending ? <LoadingBlock label="读取交易所账户" /> : null}
      {accounts.isError ? (
        <ErrorPanel
          message={messageOf(accounts.error)}
          onRetry={() => {
            void accounts.refetch();
          }}
        />
      ) : null}

      {accounts.data ? (
        accounts.data.length === 0 ? (
          <EmptyState
            title="还没有交易所账户"
            hint="先创建一个实盘 / Demo / 内部模拟账户，再到策略配置中选择。"
          />
        ) : (
          <section className="panel reveal">
            <div className="panel-head">
              <div>
                <h2 className="panel-title">账户实例</h2>
                <span className="panel-sub mono">
                  ACCOUNTS · {accounts.data.length} ROWS
                </span>
              </div>
              <span className="panel-note">
                被策略引用的账户禁止停用
              </span>
            </div>
            <div className="table-scroll">
              <table className="data-table">
                <thead>
                  <tr>
                    <th>账户 / ACCOUNT</th>
                    <th>类型</th>
                    <th>API Key</th>
                    <th>状态</th>
                    <th>启用</th>
                    <th>最近验证 · UTC</th>
                    <th>操作</th>
                  </tr>
                </thead>
                <tbody>
                  {accounts.data.map((account) => (
                    <tr key={account.id}>
                      <td>
                        <div className="cell-stack">
                          <span className="cell-primary">{account.name}</span>
                          <span className="cell-sub mono">{account.id}</span>
                        </div>
                      </td>
                      <td>
                        <Pill
                          variant={
                            account.account_type === "live"
                              ? "red"
                              : account.account_type === "demo"
                                ? "amber"
                                : "blue"
                          }
                        >
                          {accountTypeLabel[account.account_type]}
                        </Pill>
                      </td>
                      <td className="mono dim">
                        {account.account_type === "paper"
                          ? "—"
                          : account.api_key_hint || "未配置"}
                      </td>
                      <td>
                        <Pill
                          variant={
                            account.status === "valid"
                              ? "green"
                              : account.status === "invalid"
                                ? "red"
                                : "dim"
                          }
                          title={account.validation_error ?? undefined}
                        >
                          {accountStatusLabel[account.status]}
                        </Pill>
                      </td>
                      <td>
                        <Pill variant={account.enabled ? "green" : "dim"}>
                          {account.enabled ? "启用" : "停用"}
                        </Pill>
                      </td>
                      <td className="mono dim">
                        {formatUtc(account.last_validated_at)}
                      </td>
                      <td>
                        <div className="config-head-actions">
                          <button
                            type="button"
                            className="button"
                            onClick={() => startEdit(account)}
                          >
                            编辑
                          </button>
                          <button
                            type="button"
                            className="button"
                            onClick={() => {
                              void test(account);
                            }}
                            disabled={testAccount.isPending}
                          >
                            测试
                          </button>
                          <button
                            type="button"
                            className="button"
                            onClick={() => {
                              void toggleEnabled(account);
                            }}
                            disabled={updateAccount.isPending}
                          >
                            {account.enabled ? "停用" : "启用"}
                          </button>
                        </div>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </section>
        )
      ) : null}

      <p className="foot-note reveal">
        账户类型创建后不可修改；策略创建后同样不能换账户。密钥更新与账户增删改需重启
        run.py 才会被策略运行时使用。
      </p>
    </>
  );
}
