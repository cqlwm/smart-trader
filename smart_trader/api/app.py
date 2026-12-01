"""只读 API 路由（P0）

路由只做参数解析、404 映射与依赖取用; 派生与聚合全部在 `service.py`。
"""

import secrets
from collections.abc import AsyncGenerator, Callable, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Literal, cast

from fastapi import (
    APIRouter,
    Depends,
    FastAPI,
    HTTPException,
    Query,
    Request,
    Response,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from smart_trader import log
from smart_trader.api import (
    account_service,
    command_service,
    config_service,
    log_service,
    position_ack_service,
    service,
)
from smart_trader.api.account_service import ExchangeAccountInUseError
from smart_trader.api.config_service import ConfigFieldImmutableError
from smart_trader.api.market_service import build_market_chart
from smart_trader.api.position_ack_service import (
    AckInvalidError,
    AckTargetUnavailableError,
)
from smart_trader.api.schemas import (
    CommandPage,
    CommandRequest,
    CommandView,
    ExchangeAccountCreateRequest,
    ExchangeAccountTestView,
    ExchangeAccountUpdateRequest,
    ExchangeAccountView,
    HealthView,
    KillSwitchRequest,
    LogEntryPage,
    LogFilesView,
    MarketChartView,
    OrderPage,
    OverviewView,
    PositionAckCreateRequest,
    PositionAckPage,
    PositionAckView,
    PositionDetailView,
    PositionPage,
    PositionView,
    RoundPage,
    RoundView,
    StrategyConfigCreateRequest,
    StrategyConfigUpdateRequest,
    StrategyConfigView,
    StrategyDisableRequest,
    StrategyEnableRequest,
    StrategySummaryView,
)
from smart_trader.exceptions import SmartTraderError
from smart_trader.exchange.accounts import ExchangeAccount
from smart_trader.market_provider import MarketDataProvider
from smart_trader.model import CommandAction, OrderStatus, Symbol
from smart_trader.runtime import RuntimeRegistry, RuntimeSnapshot
from smart_trader.storage.command_store import CommandStore
from smart_trader.storage.config_store import (
    ConfigKeyExistsError,
    ConfigNotDeletableError,
    ConfigNotFoundError,
    ConfigStore,
    ConfigVersionConflictError,
)
from smart_trader.storage.exchange_account_store import (
    ExchangeAccountInvalidError,
    ExchangeAccountNameExistsError,
    ExchangeAccountNotFoundError,
    ExchangeAccountStore,
    ExchangeAccountVersionConflictError,
)
from smart_trader.storage.position_ack_store import (
    PositionAckNotFoundError,
    PositionAckStore,
)
from smart_trader.storage.reader import OrderJournalReader
from smart_trader.storage.records import PositionAckRecord
from smart_trader.strategy.config_payload import StrategyConfigPayload

logger = log.getLogger(__name__)

OrderStatusFilter = Literal["open", "closed", "canceled", "rejected", "expired", "unconfirmed"]

router = APIRouter(prefix="/api")
# 健康检查免鉴权, 供监控 / 探活; 其余 /api 路由仍强制 Bearer
public_router = APIRouter(prefix="/api")


def _token_matches(request: Request) -> bool:
    """判断请求携带的 Authorization 是否与配置的 API Key 一致"""
    token = cast(str, request.app.state.token)
    provided = request.headers.get("authorization", "").encode()
    expected = f"Bearer {token}".encode()
    return secrets.compare_digest(provided, expected)


def _require_token(request: Request) -> None:
    """除健康检查外的 /api 请求强制校验 Authorization: Bearer"""
    if not _token_matches(request):
        raise HTTPException(status_code=401, detail="unauthorized")


def _validate_token(token: str | None) -> str:
    """空 token 表示配置缺失, 必须拒绝启动"""
    if token is None or not token.strip():
        raise ValueError(
            "SMART_TRADER_API_TOKEN 未配置: 控制台 API 拒绝以无鉴权状态启动"
        )
    return token.strip()


def _reader(request: Request) -> OrderJournalReader:
    return cast(OrderJournalReader, request.app.state.reader)


def _commands(request: Request) -> CommandStore:
    return cast(CommandStore, request.app.state.commands)


def _runtime_snapshot(request: Request) -> RuntimeSnapshot | None:
    path = cast(Path | None, request.app.state.runtime_path)
    if path is None:
        return None
    return RuntimeRegistry(path).read()


def _market_provider(request: Request) -> MarketDataProvider | None:
    return cast(
        MarketDataProvider | None, request.app.state.market_provider
    )


def _config_store(request: Request) -> ConfigStore:
    """配置仓储; 未注入时返回 503（与行情数据源同口径）"""
    store = cast(ConfigStore | None, request.app.state.configs)
    if store is None:
        raise HTTPException(status_code=503, detail="配置存储未配置")
    return store


def _fixed_take_profit_keys(request: Request) -> set[str]:
    """启用固定比例止盈的策略键; 未注入配置存储时视为全部未启用"""
    store = cast(ConfigStore | None, request.app.state.configs)
    if store is None:
        return set()
    return {
        record.strategy_key
        for record in store.list()
        if StrategyConfigPayload.from_json(record.payload).fixed_rate_take_profit
    }


def _account_store(request: Request) -> ExchangeAccountStore | None:
    return cast(ExchangeAccountStore | None, request.app.state.accounts)


def _require_account_store(request: Request) -> ExchangeAccountStore:
    store = _account_store(request)
    if store is None:
        raise HTTPException(status_code=503, detail="交易所账户存储未配置")
    return store


def _account_by_key(request: Request) -> dict[str, str] | None:
    """策略键 → 账户 ID; 配置是账户归属的事实来源

    未注入配置存储时返回 None, 由服务层退回运行态心跳的归属。
    """
    store = cast(ConfigStore | None, request.app.state.configs)
    if store is None:
        return None
    mapping: dict[str, str] = {}
    for record in store.list():
        try:
            payload = StrategyConfigPayload.from_json(record.payload)
        except (ValueError, TypeError):
            continue
        mapping[record.strategy_key] = payload.account_id
    return mapping


def _exchange_account_meta(request: Request) -> list[ExchangeAccount] | None:
    """账户元数据（不含密钥）; 未注入账户存储时返回 None"""
    store = _account_store(request)
    if store is None:
        return None
    return [ExchangeAccount.from_row(row) for row in store.list()]


def _ensure_account_usable(request: Request, account_id: str) -> None:
    """配置写入前校验账户存在且启用; 未注入账户存储时跳过"""
    store = _account_store(request)
    if store is None:
        return
    try:
        account_service.ensure_usable(store, account_id)
    except ExchangeAccountNotFoundError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except ExchangeAccountInvalidError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _ack_store(request: Request) -> PositionAckStore | None:
    return cast(PositionAckStore | None, request.app.state.acks)


def _require_ack_store(request: Request) -> PositionAckStore:
    store = _ack_store(request)
    if store is None:
        raise HTTPException(status_code=503, detail="人工仓位声明存储未配置")
    return store


def _active_acks(request: Request) -> list[PositionAckRecord] | None:
    """活跃的人工仓位声明; 未配置存储时不抑制告警"""
    store = _ack_store(request)
    return None if store is None else store.list_active()


def _log_dir(request: Request) -> Path:
    """日志页读取目录: 由统一入口注入, 与日志写入保持一致"""
    return cast(Path, request.app.state.log_dir)


@public_router.get("/health", response_model=HealthView)
def get_health(request: Request) -> HealthView:
    """服务时间 + 账本路径; 免鉴权, 仅报告携带的 Key 是否有效"""
    reader = _reader(request)
    return HealthView(
        status="ok",
        database=reader.db_path,
        server_time=datetime.now(UTC).isoformat(),
        authenticated=_token_matches(request),
    )


@router.get("/logs/files", response_model=LogFilesView)
def get_log_files(request: Request) -> LogFilesView:
    """运行日志文件列表（当前文件 + 轮转备份, 只暴露文件名）"""
    items = log_service.list_log_files(_log_dir(request))
    return LogFilesView(
        items=items, total_size=sum(item.size for item in items)
    )


@router.get("/logs/entries", response_model=LogEntryPage)
def get_log_entries(
    request: Request,
    file: str = log_service.LOG_FILE_NAME,
    limit: Annotated[int, Query(ge=1, le=log_service.MAX_LIMIT)] = 300,
    before_line: Annotated[int | None, Query(ge=0)] = None,
    levels: str | None = None,
    keyword: str | None = None,
) -> LogEntryPage:
    """读取日志条目: 异常堆栈归并进上一条, 支持级别/关键词过滤与分页"""
    try:
        parsed_levels = log_service.parse_levels(levels)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    try:
        return log_service.read_log_entries(
            _log_dir(request),
            file,
            limit=limit,
            before_line=before_line,
            levels=parsed_levels,
            keyword=keyword,
        )
    except log_service.LogFileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="log file not found") from exc
    except OSError as exc:
        # 读取期间文件被轮转/删除: 让前端刷新文件列表后重试
        raise HTTPException(
            status_code=409, detail="日志文件正在轮转, 请刷新"
        ) from exc


@router.get("/overview", response_model=OverviewView)
def get_overview(request: Request) -> OverviewView:
    """按账户分区的聚合与告警（账本 + 配置归属 + 运行态心跳）"""
    return service.build_overview(
        _reader(request),
        _runtime_snapshot(request),
        _active_acks(request),
        account_by_key=_account_by_key(request),
        accounts=_exchange_account_meta(request),
    )


@router.get("/strategies", response_model=list[StrategySummaryView])
def get_strategies(request: Request) -> list[StrategySummaryView]:
    """按 strategy_key 聚合的策略摘要（账本 + 配置归属 + 运行态心跳）"""
    return service.list_strategy_summaries(
        _reader(request),
        _runtime_snapshot(request),
        _active_acks(request),
        _account_by_key(request),
    )


@router.get(
    "/strategies/{strategy_key}/rounds", response_model=RoundPage
)
def get_strategy_rounds(
    request: Request,
    strategy_key: str,
    limit: Annotated[int, Query(ge=1, le=200)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> RoundPage:
    """策略执行轮次分页（序号倒序, 当前轮在最前）"""
    return service.list_round_views(
        _reader(request),
        strategy_key=strategy_key,
        limit=limit,
        offset=offset,
    )


@router.get("/rounds/{round_id}", response_model=RoundView)
def get_round(request: Request, round_id: str) -> RoundView:
    """单个轮次视图"""
    view = service.get_round_view(_reader(request), round_id)
    if view is None:
        raise HTTPException(status_code=404, detail="round not found")
    return view


@router.get("/exchange-accounts", response_model=list[ExchangeAccountView])
def get_exchange_accounts(request: Request) -> list[ExchangeAccountView]:
    """交易所账户列表（只返回元数据与 API Key 掩码）"""
    return account_service.list_account_views(_require_account_store(request))


@router.get("/exchange-accounts/{account_id}", response_model=ExchangeAccountView)
def get_exchange_account(
    request: Request, account_id: str
) -> ExchangeAccountView:
    view = account_service.get_account_view(
        _require_account_store(request), account_id
    )
    if view is None:
        raise HTTPException(status_code=404, detail="account not found")
    return view


@router.post(
    "/exchange-accounts", response_model=ExchangeAccountView, status_code=201
)
def create_exchange_account(
    request: Request, body: ExchangeAccountCreateRequest
) -> ExchangeAccountView:
    """新建账户; API Key/Secret 只写不读"""
    try:
        return account_service.create_account(
            _require_account_store(request), body
        )
    except ExchangeAccountNameExistsError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ExchangeAccountInvalidError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.put(
    "/exchange-accounts/{account_id}", response_model=ExchangeAccountView
)
def update_exchange_account(
    request: Request, account_id: str, body: ExchangeAccountUpdateRequest
) -> ExchangeAccountView:
    """更新账户; 密钥留空表示不修改"""
    store = _require_account_store(request)
    try:
        return account_service.update_account(
            store, _config_store(request), account_id, body
        )
    except ExchangeAccountNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ExchangeAccountVersionConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ExchangeAccountNameExistsError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ExchangeAccountInUseError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ExchangeAccountInvalidError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post(
    "/exchange-accounts/{account_id}/test",
    response_model=ExchangeAccountTestView,
)
def test_exchange_account(
    request: Request, account_id: str
) -> ExchangeAccountTestView:
    """连接测试并回写账户状态"""
    try:
        return account_service.test_account(
            _require_account_store(request), account_id
        )
    except ExchangeAccountNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/market/chart", response_model=MarketChartView)
def get_market_chart(
    request: Request,
    symbol: str,
    timeframe: str = "1m",
    limit: Annotated[int, Query(ge=20, le=1000)] = 300,
) -> MarketChartView:
    """K 线 + AlphaTrend 指标（公共行情, 不触达交易）"""
    provider = _market_provider(request)
    if provider is None:
        raise HTTPException(status_code=503, detail="行情数据源未配置")
    try:
        market = provider.get()
    except Exception as exc:  # 边界: 行情初始化失败不得拖垮控制台
        logger.exception("行情数据源初始化失败")
        raise HTTPException(status_code=503, detail="行情数据源不可用") from exc

    try:
        return build_market_chart(
            market, Symbol.from_ccxt(symbol), timeframe, limit
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except SmartTraderError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.get("/configs/defaults", response_model=StrategyConfigPayload)
def get_config_defaults(request: Request) -> StrategyConfigPayload:
    """新建配置表单的默认值（必须先于 /configs/{strategy_key} 声明）"""
    _config_store(request)
    return StrategyConfigPayload()


@router.get("/configs", response_model=list[StrategyConfigView])
def get_configs(request: Request) -> list[StrategyConfigView]:
    """全部策略配置（按策略键排序）"""
    return config_service.list_config_views(_config_store(request))


@router.get("/configs/{strategy_key}", response_model=StrategyConfigView)
def get_config(request: Request, strategy_key: str) -> StrategyConfigView:
    view = config_service.get_config_view(_config_store(request), strategy_key)
    if view is None:
        raise HTTPException(status_code=404, detail="config not found")
    return view


@router.post("/configs", response_model=StrategyConfigView, status_code=201)
def create_config(
    request: Request, body: StrategyConfigCreateRequest
) -> StrategyConfigView:
    """新建配置; 策略键冲突返回 409"""
    _ensure_account_usable(request, body.payload.account_id)
    try:
        return config_service.create_config(
            _config_store(request),
            strategy_key=body.strategy_key,
            enabled=body.enabled,
            payload=body.payload,
        )
    except ConfigKeyExistsError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.put("/configs/{strategy_key}", response_model=StrategyConfigView)
def update_config(
    request: Request, strategy_key: str, body: StrategyConfigUpdateRequest
) -> StrategyConfigView:
    """覆盖更新参数; 启停走 enable / disable 端点"""
    _ensure_account_usable(request, body.payload.account_id)
    try:
        return config_service.update_config(
            _config_store(request),
            strategy_key,
            expected_version=body.expected_version,
            payload=body.payload,
        )
    except ConfigNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (
        ConfigVersionConflictError,
        ConfigFieldImmutableError,
    ) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.delete("/configs/{strategy_key}", status_code=204)
def delete_config(
    request: Request,
    strategy_key: str,
    expected_version: Annotated[int, Query(ge=1)],
) -> Response:
    """删除已停用配置; 账本历史保留, 策略键可重新创建"""
    try:
        config_service.delete_config(
            _config_store(request),
            strategy_key,
            expected_version=expected_version,
        )
    except ConfigNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (ConfigVersionConflictError, ConfigNotDeletableError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return Response(status_code=204)


@router.post(
    "/strategies/{strategy_key}/disable", response_model=StrategyConfigView
)
def disable_strategy(
    request: Request, strategy_key: str, body: StrategyDisableRequest
) -> StrategyConfigView:
    """请求停用: 立即暂停, 运行时按 position_policy 处置持仓"""
    try:
        return config_service.disable_config(
            _config_store(request),
            strategy_key,
            policy=body.position_policy,
            expected_version=body.expected_version,
        )
    except ConfigNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ConfigVersionConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post(
    "/strategies/{strategy_key}/enable", response_model=StrategyConfigView
)
def enable_strategy(
    request: Request, strategy_key: str, body: StrategyEnableRequest
) -> StrategyConfigView:
    """重新启用策略并恢复运行意图"""
    try:
        return config_service.enable_config(
            _config_store(request),
            strategy_key,
            expected_version=body.expected_version,
        )
    except ConfigNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ConfigVersionConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/positions", response_model=list[PositionView])
def get_positions(
    request: Request,
    strategy_key: str | None = None,
    include_closed: bool = False,
) -> list[PositionView]:
    """逻辑仓位派生视图"""
    return service.list_position_views(
        _reader(request),
        strategy_key=strategy_key,
        include_closed=include_closed,
        fixed_take_profit_keys=_fixed_take_profit_keys(request),
    )


@router.get("/positions/archived", response_model=PositionPage)
def get_archived_positions(
    request: Request,
    strategy_key: str | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> PositionPage:
    """归档仓位分页: 更新时间倒序, 最近归档的排在最前"""
    return service.list_archived_position_views(
        _reader(request),
        strategy_key=strategy_key,
        limit=limit,
        offset=offset,
        fixed_take_profit_keys=_fixed_take_profit_keys(request),
    )


@router.get("/positions/{position_id}", response_model=PositionDetailView)
def get_position_detail(request: Request, position_id: str) -> PositionDetailView:
    """仓位详情 + 全部订单"""
    detail = service.get_position_detail(
        _reader(request),
        position_id,
        fixed_take_profit_keys=_fixed_take_profit_keys(request),
    )
    if detail is None:
        raise HTTPException(status_code=404, detail="position not found")
    return detail


@router.get("/orders", response_model=OrderPage)
def get_orders(
    request: Request,
    strategy_key: str | None = None,
    status: OrderStatusFilter | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> OrderPage:
    """订单分页; status=unconfirmed 映射 status IS NULL"""
    unconfirmed = status == "unconfirmed"
    parsed = (
        None
        if status is None or status == "unconfirmed"
        else OrderStatus(status)
    )
    return service.list_order_views(
        _reader(request),
        strategy_key=strategy_key,
        status=parsed,
        unconfirmed=unconfirmed,
        limit=limit,
        offset=offset,
    )


@router.post(
    "/strategies/{strategy_key}/commands",
    response_model=CommandView,
    status_code=202,
)
def submit_strategy_command(
    request: Request, strategy_key: str, body: CommandRequest
) -> CommandView:
    """提交策略级控制命令（pause / resume / close_all / cancel_entries）"""
    if body.action is CommandAction.KILL_SWITCH:
        raise HTTPException(
            status_code=400,
            detail="kill_switch 请使用 POST /api/commands/kill-switch",
        )
    try:
        record = _commands(request).submit(
            action=body.action,
            strategy_key=strategy_key,
            idempotency_key=body.idempotency_key,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if body.action in (CommandAction.PAUSE, CommandAction.RESUME):
        # 持久化暂停意图: 进程重启后仍保持暂停, 不会自动恢复交易
        store = cast(ConfigStore | None, request.app.state.configs)
        if store is not None:
            try:
                store.set_desired_running(
                    strategy_key, body.action is CommandAction.RESUME
                )
            except ConfigNotFoundError:
                pass
    return command_service.command_view(record)


@router.post(
    "/commands/kill-switch", response_model=CommandView, status_code=202
)
def submit_kill_switch(request: Request, body: KillSwitchRequest) -> CommandView:
    """全局 kill switch: 所有可控策略先全平再暂停"""
    record = _commands(request).submit(
        action=CommandAction.KILL_SWITCH,
        strategy_key=None,
        idempotency_key=body.idempotency_key,
    )
    return command_service.command_view(record)


@router.get("/commands", response_model=CommandPage)
def get_commands(
    request: Request,
    strategy_key: str | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> CommandPage:
    """命令审计（按提交时间倒序）"""
    return command_service.list_command_views(
        _commands(request),
        strategy_key=strategy_key,
        limit=limit,
        offset=offset,
    )


@router.get("/commands/{command_id}", response_model=CommandView)
def get_command(request: Request, command_id: str) -> CommandView:
    view = command_service.get_command_view(_commands(request), command_id)
    if view is None:
        raise HTTPException(status_code=404, detail="command not found")
    return view


@router.get("/position-acks", response_model=PositionAckPage)
def get_position_acks(
    request: Request,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> PositionAckPage:
    """人工仓位声明审计（含已撤销, 按最新优先）"""
    return position_ack_service.list_ack_page(
        _require_ack_store(request), limit=limit, offset=offset
    )


@router.post(
    "/strategies/{strategy_key}/position-acks",
    response_model=PositionAckView,
    status_code=201,
)
def create_position_ack(
    request: Request, strategy_key: str, body: PositionAckCreateRequest
) -> PositionAckView:
    """标记人工外部仓位; 新建即替换该策略的旧声明"""
    try:
        return position_ack_service.create_ack(
            _require_ack_store(request),
            _runtime_snapshot(request),
            strategy_key,
            external_qty=body.external_qty,
            note=body.note,
        )
    except AckTargetUnavailableError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except AckInvalidError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post(
    "/position-acks/{ack_id}/revoke", response_model=PositionAckView
)
def revoke_position_ack(request: Request, ack_id: str) -> PositionAckView:
    """撤销人工仓位声明（幂等, 保留审计）"""
    try:
        return position_ack_service.revoke_ack(
            _require_ack_store(request), ack_id
        )
    except PositionAckNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


def create_app(
    reader: OrderJournalReader,
    command_store: CommandStore,
    *,
    token: str | None,
    cors_origins: Sequence[str] = (),
    static_dir: Path | None = None,
    runtime_path: Path | None = None,
    market_provider: MarketDataProvider | None = None,
    config_store: ConfigStore | None = None,
    ack_store: PositionAckStore | None = None,
    account_store: ExchangeAccountStore | None = None,
    log_dir: Path | None = None,
    on_startup: Callable[[], None] | None = None,
    on_shutdown: Callable[[], None] | None = None,
) -> FastAPI:
    """装配控制台 API; 依赖注入 app.state 便于测试

    @param token API Key, 空值直接拒绝启动（除 /api/health 外的请求强制 Bearer 校验）
    @param log_dir 运行日志目录; 为空时取日志模块的实际落盘目录
    @param cors_origins 允许跨域的浏览器来源; 空序列不启用 CORS
    @param on_startup 应用启动钩子（统一入口用它启动策略运行时）
    @param on_shutdown 应用停止钩子（统一入口用它停止策略运行时）
    """
    token_value = _validate_token(token)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncGenerator[None, None]:
        if on_startup is not None:
            on_startup()
        try:
            yield
        finally:
            if on_shutdown is not None:
                on_shutdown()

    app = FastAPI(
        title="Smart Trader Console API", version="0.1.0", lifespan=lifespan
    )
    app.state.reader = reader
    app.state.commands = command_store
    app.state.token = token_value
    app.state.runtime_path = runtime_path
    app.state.market_provider = market_provider
    app.state.configs = config_store
    app.state.acks = ack_store
    app.state.accounts = account_store
    app.state.log_dir = log_dir if log_dir is not None else Path(log.active_log_dir())
    if cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=list(cors_origins),
            allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
            allow_headers=["Authorization", "Content-Type", "Accept"],
            allow_credentials=False,
        )
    app.include_router(public_router)
    app.include_router(
        router,
        dependencies=[Depends(_require_token)],
    )
    if static_dir is not None:
        index = static_dir / "index.html"
        if not index.is_file():
            raise ValueError(f"静态目录缺少 index.html: {static_dir}")
        app.mount("/", StaticFiles(directory=str(static_dir), html=True), name="web")
    return app
