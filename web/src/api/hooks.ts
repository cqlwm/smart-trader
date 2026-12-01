import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { apiDelete, apiGet, apiPost, apiPut } from "./client";
import type {
  CommandAction,
  CommandPage,
  CommandView,
  DisablePositionPolicy,
  ExchangeAccountCreateRequest,
  ExchangeAccountTestView,
  ExchangeAccountUpdateRequest,
  ExchangeAccountView,
  HealthView,
  LogEntryPage,
  LogFilesView,
  MarketChartView,
  OrderPage,
  OrderStatus,
  OverviewView,
  PositionDetailView,
  PositionAckView,
  PositionPage,
  PositionView,
  RoundPage,
  StrategyConfigCreateRequest,
  StrategyConfigPayload,
  StrategyConfigUpdateRequest,
  StrategyConfigView,
  StrategySummaryView,
} from "./types";

const REFRESH_MS = 10_000;

export function useHealth() {
  return useQuery({
    queryKey: ["health"],
    queryFn: () => apiGet<HealthView>("/api/health"),
    refetchInterval: REFRESH_MS,
  });
}

export function useOverview() {
  return useQuery({
    queryKey: ["overview"],
    queryFn: () => apiGet<OverviewView>("/api/overview"),
    refetchInterval: REFRESH_MS,
  });
}

export function useStrategies() {
  return useQuery({
    queryKey: ["strategies"],
    queryFn: () => apiGet<StrategySummaryView[]>("/api/strategies"),
    refetchInterval: REFRESH_MS,
  });
}

export function usePositions(
  strategyKey: string,
  includeClosed: boolean,
  enabled = true,
) {
  const params = new URLSearchParams();
  if (strategyKey) {
    params.set("strategy_key", strategyKey);
  }
  params.set("include_closed", String(includeClosed));
  return useQuery({
    queryKey: ["positions", strategyKey, includeClosed],
    queryFn: () => apiGet<PositionView[]>(`/api/positions?${params.toString()}`),
    refetchInterval: REFRESH_MS,
    enabled,
  });
}

export function useArchivedPositions(
  strategyKey: string,
  limit: number,
  offset: number,
  enabled = true,
) {
  const params = new URLSearchParams();
  if (strategyKey) {
    params.set("strategy_key", strategyKey);
  }
  params.set("limit", String(limit));
  params.set("offset", String(offset));
  return useQuery({
    queryKey: ["positions-archived", strategyKey, limit, offset],
    queryFn: () =>
      apiGet<PositionPage>(`/api/positions/archived?${params.toString()}`),
    refetchInterval: REFRESH_MS,
    enabled,
  });
}

export function usePositionDetail(positionId: string | null) {
  return useQuery({
    queryKey: ["position", positionId],
    queryFn: () => apiGet<PositionDetailView>(`/api/positions/${positionId}`),
    enabled: positionId !== null,
    refetchInterval: REFRESH_MS,
  });
}

export function useRounds(
  strategyKey: string,
  limit: number,
  offset: number,
  enabled = true,
) {
  const params = new URLSearchParams();
  params.set("limit", String(limit));
  params.set("offset", String(offset));
  return useQuery({
    queryKey: ["rounds", strategyKey, limit, offset],
    queryFn: () =>
      apiGet<RoundPage>(
        `/api/strategies/${encodeURIComponent(strategyKey)}/rounds?${params.toString()}`,
      ),
    refetchInterval: REFRESH_MS,
    enabled: enabled && strategyKey !== "",
  });
}

export function useOrders(
  strategyKey: string,
  status: OrderStatus | "unconfirmed" | "",
  limit: number,
  offset: number,
) {
  const params = new URLSearchParams();
  if (strategyKey) {
    params.set("strategy_key", strategyKey);
  }
  if (status) {
    params.set("status", status);
  }
  params.set("limit", String(limit));
  params.set("offset", String(offset));
  return useQuery({
    queryKey: ["orders", strategyKey, status, limit, offset],
    queryFn: () => apiGet<OrderPage>(`/api/orders?${params.toString()}`),
    refetchInterval: REFRESH_MS,
  });
}

const COMMAND_POLL_MS = 3_000;

export function useCommands(strategyKey = "", limit = 20) {
  const params = new URLSearchParams();
  if (strategyKey) {
    params.set("strategy_key", strategyKey);
  }
  params.set("limit", String(limit));
  params.set("offset", "0");
  return useQuery({
    queryKey: ["commands", strategyKey, limit],
    queryFn: () => apiGet<CommandPage>(`/api/commands?${params.toString()}`),
    refetchInterval: COMMAND_POLL_MS,
  });
}

export interface SubmitCommandInput {
  strategyKey: string;
  action: Exclude<CommandAction, "kill_switch">;
  idempotencyKey: string;
}

export function useSubmitCommand() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (input: SubmitCommandInput) =>
      apiPost<CommandView>(
        `/api/strategies/${encodeURIComponent(input.strategyKey)}/commands`,
        {
          action: input.action,
          idempotency_key: input.idempotencyKey,
        },
      ),
    onSuccess: (_data, input) => {
      void client.invalidateQueries({ queryKey: ["commands"] });
      void client.invalidateQueries({ queryKey: ["strategies"] });
      void client.invalidateQueries({ queryKey: ["config", input.strategyKey] });
      void client.invalidateQueries({ queryKey: ["configs"] });
    },
  });
}

export function useKillSwitch() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (idempotencyKey: string) =>
      apiPost<CommandView>("/api/commands/kill-switch", {
        idempotency_key: idempotencyKey,
      }),
    onSuccess: () => {
      void client.invalidateQueries({ queryKey: ["commands"] });
    },
  });
}

export function useMarketChart(
  symbol: string,
  timeframe: string,
  limit = 300,
) {
  const params = new URLSearchParams({
    symbol,
    timeframe,
    limit: String(limit),
  });
  return useQuery({
    queryKey: ["market", symbol, timeframe, limit],
    queryFn: () =>
      apiGet<MarketChartView>(`/api/market/chart?${params.toString()}`),
    refetchInterval: REFRESH_MS,
    retry: 1,
  });
}

export function useConfigs() {
  return useQuery({
    queryKey: ["configs"],
    queryFn: () => apiGet<StrategyConfigView[]>("/api/configs"),
    refetchInterval: REFRESH_MS,
  });
}

export function useExchangeAccounts() {
  return useQuery({
    queryKey: ["exchange-accounts"],
    queryFn: () => apiGet<ExchangeAccountView[]>("/api/exchange-accounts"),
    refetchInterval: REFRESH_MS,
  });
}

export function useCreateExchangeAccount() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (input: ExchangeAccountCreateRequest) =>
      apiPost<ExchangeAccountView>("/api/exchange-accounts", input),
    onSuccess: () => {
      void client.invalidateQueries({ queryKey: ["exchange-accounts"] });
    },
  });
}

export interface UpdateExchangeAccountInput {
  accountId: string;
  body: ExchangeAccountUpdateRequest;
}

export function useUpdateExchangeAccount() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (input: UpdateExchangeAccountInput) =>
      apiPut<ExchangeAccountView>(
        `/api/exchange-accounts/${encodeURIComponent(input.accountId)}`,
        input.body,
      ),
    onSuccess: () => {
      void client.invalidateQueries({ queryKey: ["exchange-accounts"] });
    },
  });
}

export function useTestExchangeAccount() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (accountId: string) =>
      apiPost<ExchangeAccountTestView>(
        `/api/exchange-accounts/${encodeURIComponent(accountId)}/test`,
        {},
      ),
    onSuccess: () => {
      void client.invalidateQueries({ queryKey: ["exchange-accounts"] });
    },
  });
}

export function useConfig(strategyKey: string) {
  return useQuery({
    queryKey: ["config", strategyKey],
    queryFn: () =>
      apiGet<StrategyConfigView>(
        `/api/configs/${encodeURIComponent(strategyKey)}`,
      ),
    enabled: strategyKey !== "",
    refetchInterval: REFRESH_MS,
  });
}

export function useConfigDefaults(enabled: boolean) {
  return useQuery({
    queryKey: ["config-defaults"],
    queryFn: () => apiGet<StrategyConfigPayload>("/api/configs/defaults"),
    enabled,
    staleTime: Infinity,
  });
}

export function useCreateConfig() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (input: StrategyConfigCreateRequest) =>
      apiPost<StrategyConfigView>("/api/configs", input),
    onSuccess: () => {
      void client.invalidateQueries({ queryKey: ["configs"] });
      void client.invalidateQueries({ queryKey: ["strategies"] });
    },
  });
}

export interface UpdateConfigInput {
  strategyKey: string;
  body: StrategyConfigUpdateRequest;
}

export function useUpdateConfig() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (input: UpdateConfigInput) =>
      apiPut<StrategyConfigView>(
        `/api/configs/${encodeURIComponent(input.strategyKey)}`,
        input.body,
      ),
    onSuccess: (_data, input) => {
      void client.invalidateQueries({ queryKey: ["configs"] });
      void client.invalidateQueries({ queryKey: ["config", input.strategyKey] });
      void client.invalidateQueries({ queryKey: ["strategies"] });
    },
  });
}

export interface DisableStrategyInput {
  strategyKey: string;
  policy: DisablePositionPolicy;
  expectedVersion: number;
}

export function useDisableStrategy() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (input: DisableStrategyInput) =>
      apiPost<StrategyConfigView>(
        `/api/strategies/${encodeURIComponent(input.strategyKey)}/disable`,
        {
          position_policy: input.policy,
          expected_version: input.expectedVersion,
        },
      ),
    onSuccess: (_data, input) => {
      void client.invalidateQueries({ queryKey: ["configs"] });
      void client.invalidateQueries({ queryKey: ["config", input.strategyKey] });
      void client.invalidateQueries({ queryKey: ["strategies"] });
    },
  });
}

export interface EnableStrategyInput {
  strategyKey: string;
  expectedVersion: number;
}

export function useEnableStrategy() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (input: EnableStrategyInput) =>
      apiPost<StrategyConfigView>(
        `/api/strategies/${encodeURIComponent(input.strategyKey)}/enable`,
        { expected_version: input.expectedVersion },
      ),
    onSuccess: (_data, input) => {
      void client.invalidateQueries({ queryKey: ["configs"] });
      void client.invalidateQueries({ queryKey: ["config", input.strategyKey] });
      void client.invalidateQueries({ queryKey: ["strategies"] });
    },
  });
}

export interface DeleteConfigInput {
  strategyKey: string;
  expectedVersion: number;
}

export function useDeleteConfig() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (input: DeleteConfigInput) =>
      apiDelete(
        `/api/configs/${encodeURIComponent(input.strategyKey)}?expected_version=${input.expectedVersion}`,
      ),
    onSuccess: (_data, input) => {
      client.removeQueries({ queryKey: ["config", input.strategyKey] });
      void client.invalidateQueries({ queryKey: ["configs"] });
      void client.invalidateQueries({ queryKey: ["strategies"] });
    },
  });
}

export interface CreatePositionAckInput {
  strategyKey: string;
  externalQty: number;
  note: string;
}

export function useCreatePositionAck() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (input: CreatePositionAckInput) =>
      apiPost<PositionAckView>(
        `/api/strategies/${encodeURIComponent(input.strategyKey)}/position-acks`,
        { external_qty: input.externalQty, note: input.note },
      ),
    onSuccess: () => {
      void client.invalidateQueries({ queryKey: ["overview"] });
      void client.invalidateQueries({ queryKey: ["strategies"] });
    },
  });
}

export function useRevokePositionAck() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (ackId: string) =>
      apiPost<PositionAckView>(
        `/api/position-acks/${encodeURIComponent(ackId)}/revoke`,
        {},
      ),
    onSuccess: () => {
      void client.invalidateQueries({ queryKey: ["overview"] });
      void client.invalidateQueries({ queryKey: ["strategies"] });
    },
  });
}

const LOG_FOLLOW_MS = 3_000;
const LOG_FILES_REFRESH_MS = 30_000;

export function useLogFiles() {
  return useQuery({
    queryKey: ["log-files"],
    queryFn: () => apiGet<LogFilesView>("/api/logs/files"),
    refetchInterval: LOG_FILES_REFRESH_MS,
  });
}

export interface LogEntriesQuery {
  file: string;
  limit: number;
  beforeLine: number | null;
  levels: string;
  keyword: string;
}

function logEntriesPath(query: LogEntriesQuery): string {
  const params = new URLSearchParams();
  params.set("file", query.file);
  params.set("limit", String(query.limit));
  if (query.beforeLine !== null) {
    params.set("before_line", String(query.beforeLine));
  }
  if (query.levels) {
    params.set("levels", query.levels);
  }
  if (query.keyword) {
    params.set("keyword", query.keyword);
  }
  return `/api/logs/entries?${params.toString()}`;
}

/** 读取一页日志（自动跟随与"加载更早"共用） */
export function fetchLogEntries(query: LogEntriesQuery): Promise<LogEntryPage> {
  return apiGet<LogEntryPage>(logEntriesPath(query));
}

export function useLogEntries(
  query: LogEntriesQuery,
  follow: boolean,
  enabled = true,
) {
  return useQuery({
    queryKey: [
      "log-entries",
      query.file,
      query.limit,
      query.beforeLine,
      query.levels,
      query.keyword,
    ],
    queryFn: () => fetchLogEntries(query),
    // 只有尾部窗口需要跟随；翻看更早的页面不轮询
    refetchInterval:
      follow && query.beforeLine === null ? LOG_FOLLOW_MS : false,
    enabled: enabled && query.file !== "",
  });
}
