# 系统架构

## 一、分层与依赖方向

```
strategy / task / template              (业务编排: 网格、信号、止损)
        │
        ├──▶ execution (smart_trader/execution/)   执行编排: 追单、记账下单、对账
        │          │  │
        │          │  └──▶ storage (smart_trader/storage/)   订单日志: id/仓位/流水表 (sqlite, SQLAlchemy Core)
        │          │
        │          ▼
        │      ports (smart_trader/exchange/ports.py)   零实现、零第三方依赖
        │          ▲
        │          │  适配器实现端口
        └──────────┴── adapters (smart_trader/exchange/binance/binance_exchange.py)
                           ccxt / REST 细节只存在于这里

web (web/)                                 浏览器控制台（只读展示）
        │ HTTP / JSON
api (smart_trader/api/)                    只读 API: 账本查询 + 派生视图
        │
storage (queries.py / reader.py)           只读仓储: 只发 SELECT, 不建表/不写
```

依赖规则（强制）：

1. **业务层不得 import ccxt 或任何交易所 SDK 概念**（`setup_*`、raw 交易所对象等）；需要行情/交易/账户能力时只依赖 `smart_trader.exchange.ports` 的端口。raw ccxt 实例（`CcxtExchange` 的实现对象）不得越过适配器边界。
2. **适配器只做翻译**：领域对象 ⇄ 交易所参数/响应。不做重试编排、不做下单策略、不碰数据库。
3. **领域对象是唯一契约**：跨层传递的订单/持仓必须是 `OrderRequest` / `OrderResult` / `Position`，禁止使用 `dict[str, Any]` 承载订单语义。
4. 交易所异常在适配器内统一翻译为 `SmartTraderError` + `ErrorCode`，业务层不感知 ccxt 异常类型。
5. **storage 是纯数据层**：只做 sqlite 存取与事务，只依赖 `model` 与 SQLAlchemy（SQLAlchemy 仅限 storage 内部，对外只暴露 Pydantic 记录与 `OrderJournal`）；不 import ccxt、不依赖 execution / strategy。storage 之外的任何层不得 import sqlalchemy。
6. **所有下单路径必须经过 `JournaledTradingPort`**（策略常规单、追单的每次尝试）：id 预留与记账不可绕过，否则最终一致性失效（见第十一节）。
7. **只读侧不得写库、不得调交易所**：`api` 只依赖 `storage.reader`（`OrderJournalReader`）与 `strategy.grid_position` 的派生属性，不得 import `OrderJournal` 写方法、ccxt 或 execution；`web` 只依赖 API，不直连 sqlite / 交易所。

## 二、端口定义

`smart_trader/exchange/ports.py`，全部为 `abc.ABC` + `@abstractmethod`，按调用方需求拆分（接口隔离）：

| 端口 | 职责 | 方法 |
| --- | --- | --- |
| `MarketDataPort` | 只读行情与交易规则 | `symbol_info` / `latest_price` / `fetch_ohlcv` |
| `TradingPort` | 下单与订单查询 | `place` / `query` / `cancel` |
| `AccountPort` | 账户与持仓 | `balance` / `positions` |
| `Exchange` | 三端口组合接口（`Exchange(MarketDataPort, TradingPort, AccountPort, ABC)`） | 供装配层（bootstrap / template / demo）持有完整交易所能力 |

调用方按需注入，例如 `SignalGridStrategy` 只接受 `trading` + `market`，不持有账户能力。

**实现与替身一律显式继承端口**：`BinanceExchange(Exchange)`、测试侧 `FakeTradingPort(TradingPort)` / `FakeMarketDataPort(MarketDataPort)` / `StatefulFakeExchange(TradingPort)`。缺方法在实例化时立即报错，pyright 在类定义处校验签名（含测试替身，防 Fake 漂移掩盖适配器缺陷——Step 17 教训）。

**类型准则（Protocol vs ABC）**：
- **内部接口一律 `abc.ABC` + 显式继承**——实现都是我们自己的代码，层次可见、实例化强制完整、isinstance 可用。
- **Protocol 仅用于第三方形状接缝**——全项目唯一 Protocol 是适配器内的 `CcxtExchange`：它描述 raw ccxt 实例必须提供的最小表面，我们无法让 ccxt 继承我们的 ABC，测试 Fake 结构化满足。它标 `@runtime_checkable`，由一致性测试 `isinstance(ccxt.binance(), CcxtExchange)`（构造不触网）拦截"ccxt 改名/移除方法"的漂移。

## 三、执行策略（追单）的位置

`LimitOrderChaser`（`smart_trader/execution/limit_order_chaser.py`）是**执行策略**，不是适配器：

- 只依赖 `TradingPort` + `MarketDataPort`，不 import ccxt；
- 通过 GTX（post only）限价单逐档递进价格争取 maker 成交；
- 是否等待成交由调用方决定（`wait_for_fill`）。

调用关系：`SignalGridStrategy` 依据 `PlaceOrderBehavior` 决定用 `LimitOrderChaser` 还是直接 `TradingPort.place`；追单耗尽仍未挂上时，降级为一次常规限价单。

## 四、状态机（订单）

```
         place()                   交易所回报
  [无] ──────────▶ OPEN ────────────────────────▶ CLOSED   (完全成交)
                    │                                    
                    ├──────────────────────────▶ CANCELED (撤单 / 超时撤单)
                    ├──────────────────────────▶ REJECTED (确定性拒绝)
                    └──────────────────────────▶ EXPIRED  (过期, 含"查不到订单")
```

- 终态：`CLOSED` / `CANCELED` / `REJECTED` / `EXPIRED`（`OrderStatus.is_finished`）。
- `query`/`cancel` 遇到"订单不存在"返回 `None`，由调用方决定语义（策略层视为 `EXPIRED`）。
- 部分成交必须通过 `OrderResult.filled_qty` 传递，禁止用布尔值表示"成交完成"。

## 五、异常策略

- 适配器翻译：post only 被拒 → `ORDER_WOULD_TAKE_LIQUIDITY`；确定性拒绝 → `ORDER_REJECTED`；余额不足 → `INSUFFICIENT_FUNDS`；限频/网络 → `EXCHANGE_RATE_LIMITED` / `EXCHANGE_UNAVAILABLE`；币安 -1021 时间戳超前 → `EXCHANGE_TIMESTAMP_INVALID`（确定性，订单未成立，删预写行）；其它 → `EXCHANGE_ERROR`。
- 私有 ccxt 实例构造后做一次时钟校准：取 3 个样本中 RTT 最小者，用请求中点估算服务器时间，并保留 100ms 安全余量写入 `timeDifference`；ccxt 自带的"响应到达 - 服务器时间"会把单向延迟算成偏移，慢响应时会触发 -1021。运行期收到 -1021 时重新校时并**只重试一次**（覆盖系统时钟在进程运行中跳变/漂移的情况），仍失败则按 `EXCHANGE_TIMESTAMP_INVALID` 快速失败。
- 可重试 vs 不可重试由 `ErrorCode` 区分，重试逻辑在调用方（如追单器）。`-1021` 不得按瞬时网络错误重试，否则追单器会连续预写成百条 WAL 行。
- 业务层捕获 `SmartTraderError` 记录日志，不让单次下单失败终止整个数据循环。

## 六、模块地图

| 模块 | 职责 |
| --- | --- |
| `smart_trader/model.py` | 领域对象与枚举（Symbol / SymbolInfo / Kline / Order* / Position） |
| `smart_trader/exchange/ports.py` | 端口（ABC）+ `Exchange` 组合接口，零第三方依赖 |
| `smart_trader/exchange/binance/binance_exchange.py` | Binance 适配器，两层职责：`CcxtExchange` Protocol（ccxt 最小类型化接口，`@runtime_checkable`，入站载荷/出站参数用 TypedDict 词汇表声明消费面）+ builder 函数（`build_public_ccxt` / `build_private_ccxt`：构造选项/demo 开关/构造即 `load_markets`，`raw_factory` 注入缝供测试打桩）→ `BinanceExchange(Exchange)`（领域对象 ⇄ ccxt 翻译，只依赖注入的 `CcxtExchange`，双实例按能力分流）。组装入口 `create_binance_exchange`：公共实例（无密钥）承载行情，私有实例（`is_test=True` 时 demo）承载交易/账户。附带非端口能力 `cancel_open_orders`（demo 专用） |
| `smart_trader/storage/records.py` | 存储记录模型（Pydantic）：`GridPositionRow` / `OrderRecord`，存储层对外的数据契约 |
| `smart_trader/storage/schema.py` | 表结构元数据（SQLAlchemy Core）：schema 唯一来源（列/约束/索引），建库走 `metadata.create_all` |
| `smart_trader/storage/order_journal.py` | 订单日志仓储（SQLAlchemy Core 语句 + 事务）：`grid_positions`（逻辑仓位，含 `closed_reason` 归档原因；打开即校验结构，缺列时报错内联等价 ALTER 语句）+ `orders`（订单，`status` 为空承担 WAL） |
| `smart_trader/storage/queries.py` | 只读查询构造（SQLAlchemy Core SELECT）：仓位 / 订单 / 策略键；写仓储与只读仓储共用，避免第二份查询真相 |
| `smart_trader/storage/reader.py` | `OrderJournalReader`：只读账本（不建表、不写、不调交易所），供控制台 API 打开账本 |
| `smart_trader/storage/exchange_account_store.py` | `ExchangeAccountStore`：交易所账户 CRUD、密钥加解密、连接测试状态；读取接口只暴露元数据与掩码 |
| `smart_trader/storage/paper_store.py` | `PaperExchangeStore`：模拟盘账户状态 / 订单 / 持仓的 SQLite 持久化与成交流水事务 |
| `smart_trader/exchange/account_crypto.py` | `SecretCipher`：Fernet 加解密与密钥掩码，主密钥来自 `SMART_TRADER_SECRET_KEY` |
| `smart_trader/exchange/account_registry.py` | `ExchangeAccountRegistry`：按 `account_id` 懒构建并缓存 live/demo/paper 交易所；向 paper 账户分发 K 线 |
| `smart_trader/exchange/paper/paper_exchange.py` | `PaperExchange`：内部模拟盘（K 线穿越限价成交、手续费/滑点、持仓与盈亏），不触达交易所 |
| `smart_trader/strategy/round_manager.py` | `RoundManager`：策略执行轮次的账务、目标判定与状态机（`running` / `closing` / `closed`）；每根完成 K 线刷新已实现/浮动/累计盈亏与最大浮亏 R，目标达成后锁存收尾并驱动全平 |
| `smart_trader/storage/command_store.py` | `CommandStore`：只写 `commands` 表（提交 / 原子认领 / 完成 / 查询），不碰仓位与订单 |
| `smart_trader/strategy/control.py` | `ControllableStrategy` ABC：运行态快照 / 暂停 / 恢复 / 全平请求 / 撤销入场挂单 |
| `smart_trader/task/command_runner.py` | `CommandRunner`：策略运行时内的命令轮询线程，认领并执行 `commands` 行；每轮写运行态心跳 |
| `smart_trader/runtime.py` | `RuntimeRegistry`：`.data/runtime.json` 心跳文件（原子替换），记录可控策略的 key/symbol/方向/timeframe/is_running；API 读取后与账本摘要合并 |
| `smart_trader/strategy_runtime.py` | `StrategyRuntime`：按启用配置的 `data_source` 装配策略任务与事件循环（WS / Timer 可同时存在，各自在守护线程中运行）；没有启用配置或装配失败时只记日志，控制台继续可用 |
| `smart_trader/market_provider.py` | `MarketDataProvider`：线程安全惰性公共行情实例；控制台与策略运行时共享，失败不影响控制台其它页面 |
| `smart_trader/api/` | `schemas`（响应契约）+ `service`（账本派生与聚合）+ `market_service`（K线+AlphaTrend）+ `command_service`（命令视图）+ `account_service`（账户 CRUD/测试/引用护栏）+ `log_service`（运行日志文件列举与尾部读取，只读） + `app`（FastAPI 路由；P0 只读 + P1 命令提交 + P2 公共行情 + P5 账户管理 + P6 运行日志；可选启停钩子供统一入口挂载策略运行时） |
| `smart_trader/exchange/binance/binance_exchange.py` | 完整适配器 + `BinanceMarketData`（只读公共行情，无交易/账户能力）+ `create_public_market_data`（零凭据） |
| `web/` | React + Vite 控制台（总览 / 策略 / 账户 / 行情 / 日志），HashRouter；策略页为实例列表 + 详情（配置 / 轮次 / 持仓 / 归档 / 订单 / 行情 六个 Tab），账户页管理交易所账户与模拟盘参数，日志页远程查看服务器运行日志，`npm run build` 产物可由 API 托管 |
| `run.py` | 唯一进程入口：控制台 API + 策略运行时同进程；按每个策略配置的 `data_source` 装配 WS / Timer 循环 |
| `scripts/migrations/` | 库结构演化编号脚本（纯运维，与业务包解耦）：每次演化新增一个编号文件，手动对存量库执行一次；幂等，重复执行无害 |
| `smart_trader/execution/limit_order_chaser.py` | 追单执行策略 |
| `smart_trader/execution/journaled_trading.py` | 记账下单包装（TradingPort 装饰器）：预写仓位/订单 → 下单 → 回写结果 |
| `smart_trader/execution/order_reconciler.py` | 启动对账：扫 `status IS NULL` 的订单 → 查交易所 → 回写 |
| `smart_trader/strategy/` | 策略基类与网格策略。**四层职责边界**：`signal`（`Signal` ABC，只回答"行情现在是什么状态"）/ `entry_gate`（`EntryGate` 可组合入场闸门链）/ `exit_policy`（`ExitPolicy` 可组合离场策略链）/ `signal_grid_strategy`（**只做装配 + 仓位与订单管理**，不做任何入场/离场判定）。网格策略其余模块：`grid_position`（仓位对象 + `load_positions` 批量还原）/ `signal_grid_config`（配置 + `CloseOutcome`）/ `grid_order_gateway`（记账下单入口）/ `position_lifecycle`（订单结算：入场单成交结算[盘中] / 撤剩余入场单[出场流程] / 出场单跟踪[每根完成K线]）/ `position_reconciler`（持仓对账：每根完成K线以交易所实际持仓为准收敛本地缺口，外部平仓场景的归档与可平量修正）/ `alpha_trend_signal`（`AlphaTrendSignal` 实现，`alpha_trend_grids_signal.py` 已删除，语义由 `SignalKind.TRIGGER` 承载）/ `inverted_signal`（`InvertedSignal` 组合包装器：只反转非中性方向，供 `alpha_trend_inverse` 配置物化） |
| `smart_trader/data_event_loop.py` / `task/` | 数据事件循环与任务分发。两种数据源模式：`BinanceDataEventLoop`（WebSocket 推送，解析一次为 Kline 后分发）与 `TimerDataEventLoop`（按 timeframe 定时经 REST 拉取，见第九节）；事件载荷统一为 `Kline` 领域对象 |

## 七、演进状态

| 阶段 | 内容 | 状态 |
| --- | --- | --- |
| Step 0 | 架构文档落地（本文） | 已完成 |
| Step 1 | 领域订单对象 + 端口签名 + 适配器翻译 + 追单器解耦 + 删除 `ExSpotClient`/`place_order_v2`/`exchange_name` | 已完成 |
| Step 2 | `DataEventLoop` 任务异常隔离 + K 线解析下沉；平仓按实际成交量记账 | 已完成 |
| Step 3 | 去掉 `_v2` 命名（`grids_strategy_v2` → `signal_grid_strategy`）；`OrderRecorder.record` 死逻辑修正 + 原子落盘 | 已完成 |
| Step 4 | WebSocket 断线重连（`on_close` 不再终止循环）+ 可注入会话工厂 + 优雅退出 | 已完成 |
| Step 5 | 见下"待办清单" | 待办 |
| Step 6 | `order_file_path` → `strategy_key`；sqlite 订单日志（id 表 WAL + order 表）；`JournaledTradingPort` 记账下单 + 启动对账（见第十一节） | 已完成 |
| Step 7 | 语义正名：`Order` → `GridPosition`（逻辑仓位）、`OrderManager` → `GridPositionManager`；行为零变化 | 已完成 |
| Step 8 | 数据模型拆分：`orders` 表拆为 `grid_positions`（逻辑仓位）+ `orders`（纯订单流水）；storage 层命名对齐（`OrderRow` → 分家） | 已完成 |
| Step 9 | 存储层 SQLAlchemy Core 化：拆分 `records` / `schema` / `order_journal`；DDL 单一来源；泛型 upsert；WAL + busy_timeout；DDL 等价性测试（设计见 `.memory/03-coding-design.md`） | 已完成 |
| Step 10 | 逻辑仓位重构：`grid_positions` 只存参数与运行时状态，价格/数量/相位由 `orders` 派生；删 `order_ids`（WAL 改由 `orders.status` 为空承担）；入/出场按 `position_side` 归类；`current_stop_price` → `trailing_stop_price` | 已完成 |
| Step 11 | 删除 `GridPositionManager`：仓位登记表内联进策略（`positions` / `add_position` / `remove_positions`），批量还原下沉为 `grid_position.load_positions`；`load_positions(force)` 的 `force` 参数随之删除（唯一调用点在 `__init__`）；行为零变化 | 已完成 |
| Step 12 | 回调互斥重构：`on_kline_lock` + `on_kline_finished_lock` 合并为 `_callback_lock`；`_call_on_kline_finished` 阻塞等待（交易决策永不被跳过），`_call_on_kline` 非阻塞（盘中更新可跳过 + warning 日志）；`SignalGridStrategy._positions_lock` 随之删除（回调已串行化） | 已完成 |
| Step 13 | **信号抽象重构（职责边界）**：`Signal` 只输出行情状态（`MarketSignal` / `SignalDirection`），删 `side`/`run`/`is_entry`/`is_exit`/`reverse`；入场判定下沉为可组合 `EntryGate` 闸门链，离场判定下沉为可组合 `ExitPolicy` 策略链（`force` 表达"可覆盖休息中的出场挂单"）；`AlphaTrendGridsSignal` 删除，语义由 `SignalKind.TRIGGER` 承载；`SignalKind` 取代闸门的 bool flag；`PositionLimit` 成为仓位上限与"达到上限止损"的唯一权威来源；**删除 `position_reverse`**（方向直接来自 config，顺势加仓应写新信号 + 正常闸门）；**修掉 `close_position` 手动全平触发止损回调并暂停策略的缺陷**（拆 `stop_loss_reached` 与 `force_all` 两个独立触发源）；`AlphaTrendSignal` 改用 v2 指标的趋势累积计数，去掉 `first_run` 历史反推（该反推含当前 K 线，导致重启后漏信号）；`check_open_position` 由 98 行降到 5 行（只剩闸门调用 + 建仓），策略内不再出现任何入场/离场判定；新增 `ErrorCode.MARKET_DATA_UNAVAILABLE`（设计见 `.memory/03-coding-design.md` 第三节、模型见 `02-domain-model.md` 第八节） | 已完成 |
| Step 14 | 集成测试三层（行为端到端与账本不变量 / 进程内恢复 / SIGKILL 子进程档，设计见第八节） | 待实施 |
| Step 15 | 事件载荷统一为 `Kline`（解析点唯一）；新增 `TimerDataEventLoop` 定时拉取型事件循环（周期边界触发 `on_kline_finished` / 周期中点触发 `on_kline`，设计见第九节）；timeframe 换算收敛为 `model.timeframe_seconds` 单一权威；新增独立入口 `run_timer.py` | 已完成 |
| Step 16 | 适配器双 ccxt 实例按能力分流：`_public_exchange`（生产、**无密钥**）承载行情，`_private_exchange`（`is_test=True` 时 demo）承载交易/账户——与 WS 模式"生产行情流 + demo 交易"语义对齐，行情路径零凭据 | 已完成 |
| Step 17 | **修复 `fetch_ohlcv` 位置传参缺陷**：适配器把 `limit` 传入 ccxt `fetch_ohlcv(symbol, timeframe, since, limit)` 的 `since` 槽（`startTime≈1970`），恒拉数据集最老 500 根K线——定时模式的"陈旧K线"告警与 **WS 模式的历史初始化（300 根"历史"实为 2020 年数据）** 皆源于此；`CcxtExchange` Protocol 与 `FakeCcxtExchange` 的 `fetch_ohlcv` 签名随之对齐 ccxt 原生（否则错位会被类型检查与测试双重掩盖），并补回归测试。此前记录的"demo 行情镜像不稳定"结论有误，实为此缺陷 | 已完成 |
| Step 18 | **`CcxtExchange` 契约双侧静态校验 + 组装缝**：此前 Protocol 只校验测试侧 Fake，真实 ccxt 侧经 `cast`/`Any` 赋值盲信（声明了 ccxt 上不存在的方法只有运行时才暴露）。新增 `CcxtBinanceExchange` 显式继承 Protocol（pyright 从此校验真实实现侧），入站载荷与出站参数引入 TypedDict 词汇表（`CcxtOrder` / `CcxtPosition` / `CcxtOrderParams` 等，键按实际消费方式声明必填性，`CcxtOrder` 保持 total=False 以允许注入残缺响应），适配器内 4 处 `cast` 清零；`BinanceSwapClient` 改为纯依赖注入（删除 `__new__` 注入 hack 与死代码 `create_ccxt_binance`），组装入口 `create_binance_swap_client`；修复 7cc0f9d 遗留红测试（测试引用从未实现的 `create_exchange` 参数），构造期契约测试改经 wrapper 的 `raw_factory` 注入打桩；顺手修复存量 `data_event_loop.py` 的 pyright strict 报错（恢复被误删的 `cast` 用法，运行时零变化）。后续收敛：Protocol 成员 `fapiPublicGetExchangeInfo` 更名 `exchange_info`（seam 只表达需求，币安端点名归 wrapper 委托实现），client 交易规则缓存领域化为 parsed `SymbolInfo`（按 `symbol.binance()` 键，raw dict 不再滞留 client 状态） | 已完成 |
| Step 19 | **client 包整体迁入 exchange 包 + 端口 ABC 化（两层适配器）**：`client/ports.py` → `exchange/ports.py`、`client/binance_client.py` → `exchange/binance/binance_exchange.py`，`client/` 包删除。三端口由 `typing.Protocol` 改为 `abc.ABC` + `@abstractmethod`，新增 `Exchange` 组合接口（装配层持有完整能力）；`BinanceExchange` 与测试 Fake（`FakeTradingPort` / `FakeMarketDataPort` / `StatefulFakeExchange` / `JournaledTradingPort`）显式继承端口。Protocol 收敛为唯一第三方接缝 `CcxtExchange`（标 `@runtime_checkable`，新增真实 ccxt 实例一致性测试）。**删除纯委托层 `CcxtBinanceExchange`**：构造逻辑（public/private/demo/load_markets）收进 builder 函数 `build_public_ccxt` / `build_private_ccxt`（`raw_factory` 注入缝保留），适配器从三层收敛为两层——`BinanceExchange` 对 `CcxtExchange` 类型双实例的每个调用点从此直接受 Protocol 静态校验（Step 17 的 limit/since 槽位错位正属此类错误）；接缝成员 `exchange_info` 随之回归 ccxt 方言名 `fapiPublicGetExchangeInfo`（Step 18 的"seam 只表达需求"改名依附于 wrapper 委托层，wrapper 删除后接缝必须描述 raw 实例的真实表面，一致性测试才能拦截成员漂移）。命名对齐：`BinanceSwapClient`→`BinanceExchange`、`create_binance_swap_client`→`create_binance_exchange`、`bootstrap.create_binance_client`→`create_binance_exchange`；`cancel_open_orders` 保留为非端口能力（demo 专用）。类型准则（内部 ABC / Protocol 仅限第三方接缝）见第二节 | 已完成 |
| Step 20 | **顺势逐层加仓 + 逆势逐层减仓**：新增 `TrendSpacingGate`（顺势阶梯闸门：以最外层仓位为基准，盈利方向走出间距才加仓；与 `GridSpacingGate` 互斥装配，由 `trend_spacing_rate` 选择，见 `02-domain-model.md` 八.3.2）与 `LayeredReducePolicy`（信号反向命中时每根完成 K 线只减最外层一层、亏损也减、`force=True` 撤单重挂保证实际减仓；与 `SignalExitPolicy` 二选一，`enable_exit_signal` 仍为总开关）；`ExitContext` 增加 `positions` 字段（与 `EntryContext` 对称，纯数据）；config 新增 `trend_spacing_rate` / `enable_layered_reduce`（设计见 `03-coding-design.md` 三.10/三.11） | 已完成 |
| Step 21 | **修复入场单成交永不结算的职责耦合缺陷**：`_on_kline` 原以 `resting_take_profit is None → return` 整体短路，未开启限价止盈的配置下入场单成交永远无人结算（`position.quantity` 恒 0、账本停 `open`、止盈/止损/间距全失真；实测事故见 `03-coding-design.md` 三.12）。拆分：`PositionLifecycle.settle_entry_fills`（盘中每 tick 无条件只结算不撤单，None 时按同 `OrderReconciler` 的 5s 最小年龄口径防 settle 延迟）与 `settle_pending_entries`（撤剩余入场单 + 结算，仅出场流程调用）；`_on_kline` 休息止盈块独立守卫 | 已完成 |
| Step 22 | **修复固定止损费率开仓后冻结的缺陷（实测事故）**：原实现开仓时把 `stop_loss_rate` 一次性烘焙进 `trailing_stop_price`，`StopLossPolicy` 也只读该字段 —— 之后修改 config 的 `order_stop_loss_rate` 或库里的 `stop_loss_rate` 对存量仓位永远无效（字段看着是活参数，实际是死快照）。拆分语义：**固定止损**按 `仓位均价 × (1 ∓ stop_loss_rate)` 实时判定（活参数，`_open_position` 不再为纯固定止损写快照字段）；**跟踪止损**独占 `trailing_stop_price`（ratchet 字段，播种口径不变）；`enable_stop_loss` 仍是总开关，`enable_trailing_stop` 只选模式（设计见 `02-domain-model.md` 八.5、`03-coding-design.md` 三.13） | 已完成 |
| Step 23 | **信号离场拆分为两个独立开关**：`enable_exit_signal`（总开关）+ `enable_layered_reduce`（口味）删除，改为 `enable_signal_take_profit`（信号止盈, 默认 True → `SignalExitPolicy`）与 `enable_signal_stop_loss`（信号止损, 默认 False → `LayeredReducePolicy`）；二者独立装配可并存 —— 最外层由止损 force 剥（亏损也减），内层盈利层由止盈离场，同层命中走 force 合并；config 加 `extra="forbid"` 拦截拼写漂移（设计见 `03-coding-design.md` 三.11） | 已完成 |
| Step 24 | **信号离场按盈亏状态分派**：反向信号命中时同一层按盈亏走且仅走一个分支 —— 浮盈（`ratio > 0`）+ `enable_signal_take_profit` → 止盈（非 force）；浮亏（`ratio < 0`）+ `enable_signal_stop_loss` → 止损（force，仅最外层逐层）；持平不触发。`LayeredReducePolicy` 从"不要求盈利"收紧为"必须浮亏"，`SignalExitPolicy` 从"盈利 ≥ min_rate"改为"浮盈即止盈"，`exit_signal_take_profit_min_rate` 删除（防 死参数 教训重演）（设计见 `03-coding-design.md` 三.11） | 已完成 |
| Step 25 | **`ExitContext.close` 必填 + `_exit_context` 无行情契约**：删除 `close=0.0` 静默兜底（0.0 会变成止损/止盈判定的"真实价格"），`kline is None` 抛 `MARKET_DATA_UNAVAILABLE`，与入场侧 `EntryContext.require_close` 对称（设计见 `03-coding-design.md` 三.14） | 已完成 |
| Step 26 | **交易所响应解析"缺失 ≠ 零值"**：`_to_float` 拆分"缺失(None)"与"0"；`amount` 缺失抛 `ORDER_RESPONSE_INVALID`、`filled` 缺失归 0、`price/average` 的 0 与缺失都归 None；`Position.entry_price` 必填；`JournaledTradingPort` 的 `or ""` 空串仓位号缺陷修复（穿透 `in_` 过滤导致成交事实静默丢失）+ 数据校验弃用 `assert`（`python -O` 剥离）统一改 `if...raise SmartTraderError`（设计见 `03-coding-design.md` 三.15） | 已完成 |
| Step 27 | **持仓对账（外部平仓同步）**：新增 `PositionReconciler`（`strategy/position_reconciler.py`），每根完成 K 线经 `AccountPort.positions` 查询交易所实际持仓并与本地派生量比对：本地多出（外部手动平仓）按 LIFO（最外层优先，盈利方向极值层先分摊）分摊缺口 —— 被全吃的仓位先撤挂单结算再内部归档（不下对冲单），部分被吃的仓位记录外部扣减量供平仓下单 clamp；交易所多于本地（来源不明仓位）仅告警不自动改动；查询/撤单异常单仓容忍，下一根重试。策略构造新增必需依赖 `account: AccountPort`；启动时在 `load_positions` 之后立即对账一次（设计见 `03-coding-design.md` 三.16，不变量见第十节 12） | 已完成 |
| Step 28 | **归档原因落库（审计可查）**：`grid_positions` 新增 `closed_reason` 列（`PositionCloseReason` 枚举：`EXIT_SETTLED` / `EXTERNAL_RECONCILED` / `ORPHAN_REAPED` / `ENTRY_DISCARDED`），与 `active=0` 同语句写入。**结构演化与业务包完全解耦**：schema.py 是"当前结构"的唯一声明，代码不维护迁移历史；演化以编号脚本归档于 `scripts/migrations/`（`001_add_grid_positions_closed_reason.py`，幂等，手动对每个存量库执行一次），`OrderJournal` 打开缺列旧库时从 schema 元数据动态生成等价 ALTER 语句并响亮报错（有专门测试锁定不自动改表）。`_archive` 按归档来源分组传 reason，`CloseOutcome.archived` 拆为 `exit_settled` / `entry_discarded` 两个具名列表 —— 顺带修复"出场结算耗尽的仓位在 `check_close_position` 被误判为 `entry_discarded` 覆盖 `EXIT_SETTLED`"的重复归档缺陷（归档判定收进"确有入场单被撤"分支）。**审计列必须排在表尾**：`ALTER ADD COLUMN` 只能追加，schema/冻结契约中 `closed_reason` 置于 `updated_at` 之后才能保证手动演化后结构与契约一致（设计见 `02-domain-model.md` 七、`03-coding-design.md` 三.16） | 已完成 |
| Step 29 | **顺势回踩带加仓 + 第二层特例 + 信号止损双层门槛**：`TrendSpacingGate` 增加两条放行分支 —— 只有一层已成交仓位时第二层无条件加仓（逆势/顺势都加）；两层及以上按价格高低取最外层两层 `quantity > 0` 的仓位均价，收盘价落在两者闭区间内即加仓（小回踩不破最外层两层开仓价，仍视为顶部加仓成功；示例 `100,101,103,106` + `105` → `100,101,103,105,106`）；`LayeredReducePolicy` 从"每根只剥最外层一层"改为"全仓浮亏层 ≥ 2 才触发，触发后全部浮亏层一次性 force 离场"（单层浮亏的震荡不触发，减少磨损）；对账 LIFO 的最外层定义不再与减仓策略的"单层选择"耦合（设计见 `02-domain-model.md` 八.3.2/八.4、`03-coding-design.md` 三.10/三.11） | 已完成 |
| Step 30 | **只读 Web 控制台（P0）**：新增 `storage/queries.py`（SELECT 共用）+ `storage/reader.py`（`OrderJournalReader`：不建表、不写、不调交易所）+ `smart_trader/api/`（FastAPI 只读端点 health/overview/strategies/positions/orders）+ `run_api.py`；`web/` 三页 React 控制台（总览/持仓/订单），HashRouter + Vite 代理，构建产物可由 API 托管；写仓储的读方法改为复用 `queries.py`（行为零变化） | 已完成 |
| Step 31 | **P1 控制面（命令表 + 策略内执行）**：新增 `commands` 表（`CommandAction` / `CommandStatus`，`strategy_key=NULL` 表示全局）与 `CommandStore`（提交 / 原子认领 / 完成，幂等键去重）；`ControllableStrategy` ABC + `SignalGridStrategy` 的暂停 / 恢复 / 全平请求 / 撤销入场挂单（持 `_callback_lock`，复用 `PositionLifecycle.settle_pending_entries`）；`CommandRunner` 在策略进程内每 2s 轮询认领，异常记录并标记 failed；新增 `.data/runtime.json` 运行态心跳（`RuntimeRegistry`），解决"运行中但尚未写账本"的策略在只读策略列表中不可见的问题；API 合并心跳与账本摘要，前端总览页接入暂停/恢复/全平/撤入场单、全局 kill switch、运行态与命令历史 | 已完成 |
| Step 32 | **P2 行情与指标**：适配器抽出 `_MarketDataMixin`，新增 `BinanceMarketData` / `create_public_market_data`（零凭据、行情-only，显式实现 `MarketDataPort`）；API 新增 `GET /api/market/chart`（惰性 `MarketDataProvider`，初始化失败 503 不影响控制台其它页面），复用策略层 `alpha_trend_indicator` 输出 K 线 + AlphaTrend 点；前端新增"行情"页（lightweight-charts v5 蜡烛图 + AlphaTrend 线 + 订单 IN/OUT 标记 + 活跃仓位入场/止损/止盈价格线），10s 刷新 | 已完成 |
| Step 33 | **入口合并（单进程）**：删除 `run_timer.py` / `run_api.py`，`run.py` 成为唯一入口（控制台 API + 策略运行时同进程）。新增 `StrategyRuntime`：按每个配置行的 `data_source` 分别装配 WS / Timer 任务与循环，两循环可同时运行（守护线程）；启停由 FastAPI lifespan 钩子统一管理；无启用配置或装配失败只记日志，控制台继续可用。`build_strategy_tasks` 空集合改为返回空列表；`BinanceDataEventLoop.stop()` 关闭当前连接以支持线程化优雅停机。**代价**：进程重启会同时中断交易（第十二节部署形态已改写） | 已完成 |
| Step 34 | **AlphaTrend 反向信号**：新增组合式 `InvertedSignal`（`strategy/inverted_signal.py`），只反转非中性方向（`SignalDirection.opposite()`），入场闸门与离场策略共享同一 `MarketSignal`，因此两侧同时反向；`StrategySignalType` 新增 `ALPHA_TREND_INVERSE = "alpha_trend_inverse"`，配置载荷物化/回写与控制台选项同步。单配置仍只持一个方向（多空双向反手需 long / short 两个配置） | 已完成 |
| Step 35 | **单层规模支持名义价值**：`per_order_qty` 替换为 `per_order_amount` + `per_order_unit`（`OrderSizeUnit.BASE` / `QUOTE`），单一来源避免双字段真相；`quote` 在开仓时按信号收盘价折算数量（`Decimal` 除法），经 `SymbolInfo.format_qty` 按 `step_size` 向下取整并校验最小数量 / 最小名义价值，校验发生在创建仓位行之前；`amount=0` 仍表示空仓位。存量 payload 由 `006_convert_per_order_amount.py` 按 `base` 迁移 | 已完成 |
| Step 36 | **配置热新增 + 调参热更新**：`StrategyRuntime` 接受 `configs_provider` 并每 2 秒轮询 `strategy_configs`；新增策略按 data_source 挂入既有循环（WS `add_kline_stream` 断开重连后重订阅，Timer `add_timer_subscription` 动态加入调度），并注册到 `CommandRunner`；版本变化且身份字段不变时调用 `SignalGridStrategy.apply_config`（原地更新 config 对象、重建闸门/离场链、保留仓位与信号去重状态）；身份字段与 data_source 创建后不可变（API 拒绝）；停用仍要求重启（启用未运行配置走热新增）。单条配置失败只记录日志；`RuntimeRegistry.heartbeat` 加锁串行化临时文件写入 | 已完成 |
| Step 37 | **显式加仓模式（entry_mode）**：`SignalGridStrategy` 不按策略类型拆分（编排/账本/风控为两种口径共享，差异仅在间距闸门）；新增 `EntryMode`（`grid` / `trend`）与配置字段 `entry_mode`，由共享校验保证模式与间距字段一致（`grid` 模式网格必填、顺势为空；`trend` 模式反之），`_build_spacing_gate` 按模式装配；控制台新增"加仓模式"选择器并联动显示对应间距字段；存量 payload 由 `008_add_entry_mode.py` 回填 | 已完成 |
| Step 38 | **策略详情页（前端信息架构收敛）**：侧边栏从 5 项收敛为 总览 / 策略 / 行情；策略页为实例列表（合并配置与运行态摘要），点击进入 `/strategies/{strategy_key}` 详情；详情页集中展示配置启用/进程在线/决策运行状态，提供暂停/恢复与启用/停用，并以 配置 / 持仓 / 归档 / 订单 / 行情 五个 Tab 复用已有 API 的 `strategy_key` 过滤；配置编辑器与仓位/订单表格抽为共享组件，删除旧 Configs/Positions/Orders 页面 | 已完成 |
| Step 39 | **策略生命周期与停用编排**：`strategy_configs` 增加 `desired_running` / `lifecycle` / `disable_policy` / 时间戳与错误字段；停用改为异步流程（立即暂停 + 后台处置），支持 `close_all`（等待清零）/ `limit_exit`（挂单后守护）/ `keep`（冻结守护）/ `abandon`（本地归档不再管理）；`guard`/`disabling` 配置重启后以暂停态加载并继续跟踪出场与对账；暂停/恢复持久化 `desired_running`；新增 enable/disable API，PUT 仅修改参数；迁移脚本 `009_add_strategy_lifecycle.py` | 已完成 |
| Step 40 | **同账户 symbol+方向唯一策略 + 尘埃残量止损保护**：`StrategyRuntime` 启动装配（`_drop_conflicting_records`）与热新增（`_add_strategy`）按 `(symbol, position_side)` 去重，后到策略 ERROR 跳过；交易所净持仓不按 `strategy_key` 隔离，同方向并行会互相把成交对账成外部平仓。`PositionReconciler` 接收 `SymbolInfo` 与最新收盘价，部分外部扣减后残量低于 `min_qty` / `min_notional` 时整层归档，避免留下永远下不出去的止损；`check_close_position` 按仓位隔离下单异常并置 `acted`，强制出场默认走 `PlaceOrderBehavior.NORMAL`。回归：`tests/test_strategy_runtime.py` / `test_position_reconciler.py` / `test_stop_loss.py` | 已完成 |
| Step 41 | **严格顺势加仓**：删除 `TrendSpacingGate` 的"只有一层时第二层无条件"与"最外层两层回踩带"；无论层数，只允许相对最外层**已成交**层在盈利方向走出 `trend_spacing_rate` 后加仓，基准不再包含零数量未成交层。避免逆势 / 回踩加仓，以及在 `alpha_trend_inverse` 下放大逆势敞口。回归：`tests/test_entry_gate.py` / `test_signal_grid_strategy.py` / `test_signal_grid_signal_path.py` | 已完成 |
| Step 42 | **策略详情盈亏汇总**：详情页状态条下方新增四张盈亏卡片（已实现盈亏合计及活跃/归档拆分、平仓笔数、胜率、平均每笔盈亏），前端复用 `GET /api/positions?include_closed=true` 的账本派生数据聚合，不新增接口、不含浮动盈亏；`entry_discarded` 归档不计入平仓笔数与胜率 | 已完成 |
| Step 43 | **策略执行轮次（P4）**：新增 `strategy_rounds` 表与 `grid_positions.round_id`；`RoundManager` 每根完成 K 线刷新轮次已实现/浮动/累计盈亏与最大浮亏 R（含单层止损的已实现亏损），趋势模式可配置“累计盈亏 ≥ max(2R, 最小盈利)”目标；目标触发即锁存 `closing`、撤销未成交入场单、全部仓位走现有 force 限价路径，收尾期间入口闸门禁止开新仓；敞口清零后结束本轮并创建下一轮。手动全平 / 达到最大层数止损 / 外部对账清仓同样结束本轮，单层止盈止损全部保留。新增轮次 API 与策略详情“轮次”Tab。迁移脚本 `010_add_strategy_rounds.py`（设计见 `02-domain-model.md` 十三、`03-coding-design.md` 十一） | 已完成 |
| Step 44 | **多交易所账户（P5）**：新增 `exchange_accounts` 表与 `StrategyConfigPayload.account_id`；账户类型 `live` / `demo` / `paper`，密钥 Fernet 加密、只写不读、列表掩码；`ExchangeAccountRegistry` 按账户懒构建交易所，`StrategyRuntime` 按 `(account_id, symbol, position_side)` 隔离冲突；行情仍由共享公共行情提供。新增内部模拟盘 `PaperExchange`（K 线穿越限价成交、手续费/滑点、SQLite 持久化）。存量 `.env` 账户由迁移脚本 011 播种为 `default` 并绑定存量策略；模拟盘表由 012 创建。新增账户 API 与控制台“账户”页，策略创建时选择账户（创建后不可改）。密钥更新 v1 要求重启 `run.py` 生效 | 已完成 |
| Step 45 | **运行日志查看（P6）**：`log.py` 暴露 `active_log_dir()`（`init_logging` 实际落盘目录的唯一读取点）；新增 `api/log_service.py`（文件白名单、尾部/分页读取、日志条目按"格式头 + 堆栈续行"归并、级别/关键词过滤、长行截断）与 `GET /api/logs/files`、`GET /api/logs/entries` 两个只读接口；`run.py` 注入日志目录。前端新增“日志”页（文件切换、级别筛选、关键词、加载更早、自动跟随），不新增依赖。解决方案定位见第十九节 | 已完成 |

### 待办清单（Step 5）

按优先级：

1. ~~**网格策略关键分支缺测试**~~ —— **已全部覆盖**：
   `enable_max_order_stop_loss` + `paused_after_stop_loss` 见
   `tests/test_signal_grid_strategy.py`（达到上限全平并暂停 / 不暂停仍不开新仓）与
   `tests/test_stop_loss.py`（暂停后仍无条件跟踪出场单）；
   `per_order_amount == 0` 见 `tests/test_signal_grid_strategy.py`（零规模只登记空仓位不发单、
   账本有仓位行无订单行、间距闸门照常生效）；
   `grid_spacing_rate` 加仓间隔见闸门级 `tests/test_entry_gate.py`（正负间距语义、
   含等号边界、极值基准）与策略级 `tests/test_signal_grid_strategy.py`（间距内拦截 /
   间距外加仓 / 负间距顺势加仓端到端）；
   `profit_level` / `profit_and_loss_ratio` 分档边界由消费方锁定
   （`tests/test_exit_policy.py` 的 exactly_at 系列、`tests/test_signal_grid_rules.py` 空头分档）；
   `close_position` 手动全平见 `tests/test_signal_grid_signal_path.py`；
   `position_reverse` 随该字段删除作废（Step 13）。
2. ~~**信号层缺单元测试**~~ —— **已由 Step 13 完成**：`Signal.is_entry` / `is_exit` 与
   `AlphaTrendGridsSignal` 已随职责重构删除；替代覆盖见 `tests/test_market_signal.py`、
   `tests/test_entry_gate.py`、`tests/test_exit_policy.py`、`tests/test_alpha_trend_signal_unit.py`。
3. ~~**`AlphaTrendGridsSignal` 死代码**~~ —— **已由 Step 13 解决**：整个文件随类一并删除。
4. ~~**`.memory/03-coding-design.md` 内容与代码脱节**~~ —— **已由 Step 13 一并修正**：
   `records.py` 的 `IdRecord` / `OrderIntent`、`_migrate_legacy_schema`、
   `confirm_entry` / `confirm_exit`、`order_ids.intent` 失效引用已清除，并新增第三节
   「信号与规则层设计」覆盖 strategy 层（此前只覆盖 storage 层）。
5. **日志与配置模块无测试**（`log.init_logging` 的级别解析、`config` 的必填校验）。
6. ~~**顺势加仓**~~ —— **已由 Step 20 解决**：需要"价格顺趋势上涨/下跌到一定距离即加仓"时，
   用 `TrendSpacingGate`（`entry_mode=trend` 时替换 `GridSpacingGate`，见
   `02-domain-model.md` 八.3.2）；"逆势逐层减仓"由 `enable_signal_stop_loss=True`
   装配 `LayeredReducePolicy` 承担（Step 23 拆分后与 `enable_signal_take_profit`
   独立）。
   `Step 13` 已删除 `position_reverse` 这个反向开关，方向直接由 config 声明。

### 已修复缺陷（记录）

- `OrderRecorder.record` 的 `refresh_orders or len(latest_orders) != len(self.orders)`
  在赋值后比较，恒为 `False`，属无效逻辑；已移除，并要求有平仓时强制落盘。
- 落盘由 `open(..., "w")` 直接写入改为"临时文件 + `os.replace`"原子替换。
- **入场单部分成交时平仓触发会丢敞口**：原逻辑撤销剩余挂单后连同已成交部分一起丢弃。
  修复：查询回写成交量 → 撤剩余挂单 → 复查终态（撤单前可能又有成交）→
  **零成交才丢弃，已成交部分按实际成交量纳入平仓**。
- **出场单部分成交后重挂未扣除已成交量**：会挂出超量平仓单（如已平 30 仍重挂 100）。
  修复：重挂量 = `实际成交量 − 出场单已成交`；剩余 ≤ 0 视为平仓完成直接归档。
- 撤单与复查统一走 `_cancel_and_refresh`：先撤单再查询终态，避免"撤销前又成交一部分"的竞态。
- **出场单未成交导致敞口脱管**：原逻辑在挂出出场单后即把仓位归档（`active=0`），
  限价单未成交时仓位不再被跟踪，重启后 `load_positions` 也加载不到。
  修复：出场改为显式生命周期（`HOLDING → EXIT_PENDING → ARCHIVED`），
  只有出场单确认成交且可平量耗尽才归档；跟踪每根 K 线无条件执行
  （止损暂停后仍执行）；未成交保留原挂单，强制出场才撤单重挂（见第十节不变量 4）。
- **多仓位共用一张聚合出场单导致按仓位归因错误**：部分成交时每个仓位都用同一聚合成交量扣减。
  修复：改为每仓位一张独立出场单，成交可独立归因。
- **手动全平触发止损回调并暂停策略**（Step 13 修复）：原实现把
  `达到上限止损 or self.close_position` 合并成一个 `stop_loss_order_all`，
  于是用户主动的手动全平（`close_position = True`）也会调用 `on_stop_loss_order_all()`
  并在 `paused_after_stop_loss` 下把 `is_running` 置 `False` —— 手动动作被当成止损。
  修复：拆成两个独立触发源，`stop_loss_reached` 只管回调与暂停，
  `force_all`（`stop_loss_reached or close_position`）只管离场判定。离场行为不变。
- **入场单成交永不结算（Step 21 修复，实测事故）**：`_on_kline` 把"入场单结算"
  与"休息止盈单挂单"用同一守卫短路（`resting_take_profit is None → return`），
  未开启限价止盈的配置下入场单成交后 `position.quantity` 恒为 0、账本行停在
  `open`，止盈/止损/间距加仓全部失真，直至信号反转才可能被 `settle_pending_entries`
  顺带纠正；孤儿回收也因内存行仍是 `open` 而永不触发。实测：入场单 14:38 成交、
  进程存活且正常开第二仓，账本直至进程死亡仍为 `open`。
  修复：`PositionLifecycle.settle_entry_fills`（盘中只结算不撤单）+
  `_on_kline` 解耦守卫（见不变量 11 与 `03-coding-design.md` 三.12）。
  旧盘中路径在限价止盈开启时还会复用 `settle_pending_entries` 把刚挂的入场单
  一秒内撤掉（推翻追单成果）——撤单语义随本次拆分收敛到出场流程。
- **固定止损费率开仓后冻结（Step 22 修复，实测事故）**：开仓时把 `stop_loss_rate`
  一次性烘焙进 `trailing_stop_price`，`StopLossPolicy` 也只读该字段 —— 字段看着是
  活参数，实际是死快照：修改 config 的 `order_stop_loss_rate` 或库里的
  `stop_loss_rate` 对存量仓位永远无效。实测：用户把费率 0.05 改成 0.005 并重启，
  触发价仍停在开仓时的 0.0834（= 开仓价 × 0.95），0.5% 止损始终不触发。
  修复：固定止损按 `仓位均价 × (1 ∓ stop_loss_rate)` 实时判定（活参数，重启即生效）；
  跟踪止损独占 `trailing_stop_price` ratchet 字段（播种口径不变）；
  `_open_position` 不再为纯固定止损写快照（见 `02-domain-model.md` 八.5、
  `03-coding-design.md` 三.13）。
- **指标实现污染共享 klines DataFrame（Step 23 修复）**：`alpha_trend_indicator`
  docstring 声称"返回原 DataFrame 的副本"，实现却把指标列直接写进入参 ——
  `is_breakout` / `long_entry` / `short_exit` 等是 **bool 列**，策略共享的
  klines DataFrame 被加列后，`_update_klines` 的整行赋值
  （`df.loc[idx] = kline_dict`，只含 7 个 K 线字段）对这些列 NaN 补全，
  向 bool 列写 nan 触发 pandas FutureWarning
  （"Value 'nan' has dtype incompatible with bool"，pandas 3.0 起将直接报错）。
  修复：入参 `df.copy()`（与 docstring 对齐），Signal 契约补全
  "不得替换、清空或增删列"；回归测试
  `test_indicator_does_not_mutate_input_dataframe` 锁定。
- **外部平仓后策略按本地虚高数量平仓，陷入拒单死循环（Step 27 修复）**：
  本地派生量只认订单流水，用户在交易所手动平仓后本地不知道 —— 平仓单被
  交易所整单拒绝（对冲模式 -2022），`Task.safe_run` 吞异常、下一根 K 线原样
  重试，仓位永远平不掉、偏差永不收敛。修复：新增 `PositionReconciler`
  持仓对账（每根完成 K 线 + 启动时，交易所实际持仓为唯一收敛权威，
  设计见 `03-coding-design.md` 三.16、不变量见第十节 12）。
- **停机期间的反向离场信号丢失**：进程停机时没有内存状态记住信号，重启只从
  新 K 线开始决策，这次离场信号永久丢失。修复：每根完成 K 线落库水位
  `strategy_kline_state`；重启首根完成 K 线回放停机缺口，取最早一次会触发
  离场的反向信号，按该 K 线收盘价补挂普通限价单（只覆盖信号止盈 / 信号止损，
  设计见 `03-coding-design.md` 十）。
- **`Signal` 不是真 ABC**（Step 13 修复）：`@abstractmethod` 修饰 `run()` 但类未继承 `ABC`，
  抽象方法完全失效，任何子类都可实例化并返回 `None`。
- **`AlphaTrendSignal.first_run` 反推吞掉本次突破**（Step 13 修复）：反推取
  `df[_signal].dropna().iloc[-1]`，而那条记录**就是正在处理的当前 K 线**，
  于是 `current_signal` 被设成当前方向，随后的同向去重把本次突破吞掉 ——
  实测进程重启后首次求值恒为 `neutral`，必丢一个突破信号。
  修复：改用 `alpha_trend_indicator_v2` 的趋势累积计数口径，信号完全由 DataFrame
  决定，`first_run` 反推整体删除。
- **`evaluate()` 对空 DataFrame 抛 `IndexError`**（Step 13 修复）：
  `klines[_datetime].iloc[-1]` 在空表上越界。旧测试用 `try/except` + `assert ... in str(e)`
  把它盖住了。修复：入口加 `if klines.empty: return MarketSignal()`，
  并新增 `ErrorCode.MARKET_DATA_UNAVAILABLE` 供 `EntryContext.require_close()` 使用。
- **`max_order=1` 且开启上限止损时策略空转**：原判定式 `max_order - count <= 1`
  在空仓（count=0）时也为真，入场闸门永不开第一单；且若只放开空仓档，
  持有唯一仓位时 `1 - 1 <= 1` 仍触发强平，会变成"开了就平"的抖动。
  修复：`stop_loss_triggered` 在 `max_order <= 1` 时恒为 `False`——容量为 1
  不存在"最后一格"状态，上限止损整体不适用，单仓位保护由
  `enable_order_stop_loss`（价格维度止损）承担；策略构造时对该组合记录 warning
  （见 `02-domain-model.md` 第三节）。

## 八、测试策略

- 内存实现优先：`tests/fakes.py` 提供 `FakeCcxtExchange`（显式继承 `CcxtExchange` Protocol，pyright 校验 Fake 侧签名）/ `FakeTradingPort` / `FakeMarketDataPort`（显式继承端口 ABC）/ `FakeSignal` / `RecordingGate`，以及 `make_position_row` / `make_order_record` / `make_market_signal` 等构造工厂，默认测试不触网（集成测试标记 `@pytest.mark.integration`）。
- 端口契约测试通过假端口验证业务行为，适配器测试通过假 ccxt 验证翻译规则；ccxt 实例构造契约（凭据/demo 只进私有实例、构造即预载市场）经 builder 函数的 `raw_factory` 打桩锁定；`fetch_ohlcv` 的 limit 必须关键字传参的回归锁，落在 `BinanceExchange` 对 `FakeCcxtExchange` 的调用断言上；`CcxtExchange` 接缝由真实 ccxt 实例一致性测试（`isinstance`，构造不触网）再锁一道。
- 信号与规则层分层测试（Step 13）：值对象（`test_market_signal.py`）→ 闸门（`test_entry_gate.py`）
  → 离场策略与止盈/止损分档（`test_exit_policy.py`）→ 信号实现（`test_alpha_trend_signal_unit.py`）
  → 仓位对象与还原（`test_grid_position.py`）→ 编排（`test_signal_grid_strategy.py`）
  → 装配契约（`test_signal_grid_rules.py`），底层先测。
- sqlite 日志测试统一使用 `:memory:` 数据库（StaticPool 共享单连接），不落盘、不共享状态。
- 库结构由 `tests/test_storage_schema.py` 以冻结的旧版 DDL 快照做等价性校验：metadata 建出的库与历史契约（列/约束/默认值/索引）不一致即失败。
- **集成层（Step 14）**：真实装配链（策略 + Gateway + `JournaledTradingPort` + `OrderReconciler`）
  对接**真实 sqlite 文件账本**（tmp_path，WAL 生效）与**状态化交易所** `tests/fake_exchange.py`
  （订单簿 + 成交脚本 + one-shot 故障注入 `lose_response_next` / `drop_request_next` + 可选 JSON 持久化），
  由 `tests/integration_harness.py` 装配（`KlineDriver` 走 `run()` 公开入口；`restart` 走真实重启路径
  = 构造函数内对账 + `load_positions`；`assert_ledger_matches_exchange` 做账本 ⇄ 交易所双向对账）。
  三个观察维度对应三个文件：行为端到端与账本不变量（`test_signal_grid_integration.py`）、
  进程内恢复（`test_signal_grid_recovery.py`，崩溃点逐个注入）、SIGKILL 子进程档
  （`test_crash_subprocess.py`，标 `@pytest.mark.integration` 默认排除，`uv run pytest -m integration` 运行）。
  对账断言的"已观察"语义：策略对成交是惰性感知（只在离场决策/盘中路径/出场跟踪时 query），
  账本保存最近一次查询时的事实 —— 委托事实（side/quantity/price）始终比对，
  执行事实（status/filled/avg_price）仅在该单已被策略查询过时比对（簿条目 `observed` 标记）。

## 九、事件循环与任务

- `Task` 必须提供 `name`（用于日志定位），并统一经 `Task.safe_run` 调度：
  任务异常在此被捕获并记录，不会中断事件循环，也不会被线程池静默吞掉。
- **事件载荷统一为 `Kline` 领域对象**（Step 15）：`Task.run(kline: Kline)` /
  `DataEventLoop.loop(kline: Kline)`。ws 原始字符串只在 `BinanceDataEventLoop.on_message`
  解析一次，N 个任务不再各自重复 `json.loads`。
- 解析是纯函数（`parse_kline_message`，定义于 `data_event_loop.py`，属传输细节），
  无法解析时返回 `None` 并记 debug 日志，不允许向上抛异常。
- `StrategyTask` 按 `symbol + timeframe` 过滤 K 线，非本任务的直接忽略。

### 定时拉取型事件循环（`TimerDataEventLoop`，Step 15）

与 WebSocket 推送并列的第二种数据源模式：不建 ws 连接，由本地时钟按 timeframe 节奏
经 `MarketDataPort.fetch_ohlcv` 拉取 K 线驱动策略：

| 调度点 | 时机 | 拉取 | 触发 |
| --- | --- | --- | --- |
| 周期完成 | 每个 timeframe 边界 + `fetch_delay` | `limit=2` 取最后一根 `finished=True`（即"最后一根已完成K线"） | `on_kline_finished` |
| 周期中点 | timeframe 的 1/2 处 | `limit=1` 取当前进行中 K 线 | `on_kline` |

- 两者都经 `strategy.run(kline)` 分发，保留 DataFrame 维护、历史初始化与回调互斥语义。
- 错过的调度点自然跳过（只调度未来事件）；多 timeframe 合并调度取最早到期事件，
  **并列同刻的事件一齐分发**（如 1m 与 5m 边界重合）。
- 拉取失败或尚无已完成K线（本地时钟落后）→ 记日志、本周期不分发，**不等待重试**，
  由下一个边界自然补上；**同一根K线（按 symbol+timeframe+时间戳）不重复分发**
  ——时钟漂移时防止重复触发 `on_kline_finished`。
- **陈旧K线拒绝分发**：落后预期边界超过一个周期 → 判定数据源异常，记 error 并拒绝，
  不写入去重记录（恢复后正常K线仍可分发）；落后 ≤1 个周期或超前 → 记"时钟漂移"
  警告后照常分发。中点拉到已收盘K线同样拒绝并记录实际时间戳。实例：Step 17 之前
  适配器把 `limit` 位置传参进 ccxt `fetch_ohlcv` 的 `since` 槽（`startTime≈1970`），
  恒拉数据集最老 500 根K线（2020 年），该规则在首个边界就拒绝了它们。
- `on_kline` 节奏与 WS 模式不同：定时模式每周期一次（中点），WS 模式随推送多次。
- 统一入口 `run.py` 按每个策略配置的 `data_source` 装配事件循环：`ws` 配置进入
  `BinanceDataEventLoop`，`timer` 配置进入 `TimerDataEventLoop`，两者可同时运行
  （各自在守护线程中阻塞调度）；凭据装配共享 `bootstrap.py`。

## 十、持仓记账不变量

逻辑仓位（`GridPosition`）只存策略参数与运行时状态；**价格、数量、相位全部由 `orders` 派生**
（定义见 `.memory/02-domain-model.md` 第七节）。

1. **数量 = 基准 + 入场成交 − 出场成交**：`quantity = opening_quantity + entry_filled − exit_filled`。
   平仓可用量只能取派生后的 `quantity`；任何"按委托量平仓"的写法都会在部分成交场景下超卖。
2. **入场/出场按 `position_side` 归类**：`long` → buy=入场、sell=出场；`short` 反之。
   `main_order_side` 只表示网格主攻方向，**不参与**归类。
3. **`OrderStatus.CLOSED` 等价于完全成交**：ccxt 把部分成交映射为 `open`，
   因此适配器在 `closed` 且无 `filled` 字段时按委托量补齐成交量。
4. **未成交的订单不产生平仓单**：成交量 > 0 才会进入平仓队列。
5. **出场是有生命周期的（挂单 ≠ 了结）**：
   - "未成交出场单" = 存在 `status ∈ {OPEN, 空}` 的出场行；其挂单价与数量由此行派生；
   - 仓位只有在**出场全部成交且 `quantity` 归零**时才归档（`active=0`）；
   - 每仓位可有**多条**入场/出场订单，成交按订单行独立归因；
   - 出场单跟踪每根完成 K 线**无条件**执行：不被开仓短路、止损暂停（`is_running=False`）后仍执行。
   - 未成交且价格回落 → **保留原挂单**；出场单作废（canceled/rejected/expired / query 不到）
     → 结算已成交后退回持仓，等待重挂；查询异常 → 下一根重试，绝不重复下单。
   - **强制出场**（单笔止损 / 达到上限全平 / 手动 `close_position`）可覆盖休息中的挂单：
     先撤单、结算已成交部分，再按剩余重挂。
   - **强制出场默认使用常规限价**（`PlaceOrderBehavior.NORMAL`），不沿用 post-only 追单：
     止损是风控动作，优先保证可成交，避免 GTX 挂不上或挂在不利方向等待成交。
   - **离场执行按仓位隔离异常**（Step 40）：单仓位下单失败只记录 ERROR 并置
     `outcome.acted=True`，不得中断同根 K 线其余仓位的止损/离场决策，也不得在止损
     失败后继续开新仓；强制离场可平量为 0 时必须 ERROR（不得静默返回）。
6. **相位（派生，不落库）**：`active=0 → closed`；`quantity<=0 → opening`（虚拟空仓位）；
   `quantity>0 且 has_pending_exit → closing`；否则 `holding`。出场单被撤后退回 `holding`。
7. **孤儿回收**（每根完成 K 线执行）：
   - 孤儿条件 = `active=1` 且 `quantity<=0` 且无任何存活订单（无 `OPEN`、无 `status` 为空的行）；
   - **超时回收**：必须同时满足孤儿条件**且**仓位存在时长超过 `max(10 分钟, 策略 K 线周期时长)`
     才回收 —— opening 空仓位先保留作网格价格参考，超时后再清（回收即置 `active=0`）。
8. **信号只输出行情状态，不得携带持仓语义**（Step 13）：
   `Signal.evaluate` 只返回 `MarketSignal(direction, datetime)`，不含 `side`。
   方向消费方是 `EntryGate` / `ExitPolicy`，**策略内不得出现方向比较**。
9. **已有未成交出场单时，只有 `force=True` 的离场决策可覆盖**（Step 13）：
   `force=True` 仅由 `ForceExitPolicy`（仓位外部强制）与 `StopLossPolicy`（仓位自身止损）产出；
   止盈类策略恒为 `force=False`，保留原挂单不重复下单。
   `ExitPolicyChain` 的合并规则（`should_exit = any`、`force = any`）**与顺序无关**。
10. **`PositionLimit` 是仓位数量上限与"达到上限止损"的唯一权威来源**（Step 13）：
    开仓闸门与离场强制判定必须读同一对象，杜绝两处各写一遍导致的漂移。
11. **入场单成交由盘中路径每 tick 无条件结算**（Step 21）：
    每根盘中 tick 对 `pending_entry_orders` 逐笔查询交易所并回写事实
    （`settle_entry_fills`，只 settle 不撤单）；"撤销未成交入场单"
    （防继续建仓）只属于出场流程（`settle_pending_entries`，由
    `check_close_position` 触发）。盘中路径不得因 `RestingTakeProfitPolicy`
    未装配而跳过结算 —— 入场单结算是记账职责，与限价止盈开关无关。
12. **持仓对账以交易所实际持仓为唯一收敛权威**（Step 27）：
    每根完成 K 线（含启动后首根前）经 `AccountPort.positions` 查询该 symbol
    `position_side` 方向的实际持仓量，与本地派生总量比对：
    - **本地多出（外部手动平仓）**：缺口按 LIFO（最外层优先，盈利方向极值
      层先分摊）分摊 —— 被全吃的仓位**先撤挂单结算事实
      再内部归档**（绝不下对冲单）；部分被吃的仓位记录外部扣减量，
      平仓/休息止盈下单量一律 clamp 为 `quantity - 扣减量`；
    - **交易所多于本地**（手动加仓 / 来源不明仓位）：仅告警，**不自动收编**；
    - **数量一致**：无动作；
    - 对账结果**不回写账本数字**：`orders` 行只保存订单事实，外部平仓的
      成交价本地拿不到，不伪装记账；归档仓位在账本中保留原始订单行 + 日志留痕；
    - 查询异常跳过本轮、撤单异常单仓容忍，均下一根重试，绝不中断主循环；
    - **告警按差额变化去重**：偏差告警只在差额相对上次告警值发生变化时重复
      （首轮必告警），差额归零给一条收敛 info —— 反向偏差"不自动改动"会长期
      存在，不去重则每根 K 线刷屏；去重状态为实例内存态，重启后重新告警一次
      （与"启动时提醒一次"的运维预期一致）。
13. **轮次是账本一等公民**（Step 43）：每个 `strategy_key` 同时最多一个未结束轮次；
    新仓位建仓时写入当前 `round_id`；轮次账务只统计同一 `round_id` 的仓位（含已归档），
    **不能只统计 `self.positions`**（已归档层的已实现盈亏会丢失）。
14. **轮次盈亏包含已实现 + 浮动，R 只增不减**：
    `round_total = round_realized + round_unrealized`，
    `R = max(0, -min(round_total))`；单层止损产生的已实现亏损通过 `round_realized`
    计入 R。目标 `max(ratio × R, min_profit)` 只在 `running` 状态触发。
15. **目标触发即锁存 `closing`，收尾期间禁止开新仓**：`closing` 轮次由
    `RoundExitPolicy` 对全部有敞口仓位产出 `force=True`，沿用现有 force 限价路径；
    即使价格回落、目标不再满足，也不回到 `running`。
16. **轮次只在敞口清零后结束**：所有仓位 `quantity <= 0` 且无存活订单；
    剩余零敞口空仓位立即按 `orphan_reaped` 归档（不等待孤儿超时），随后结束本轮并创建下一轮
    （`abandoned` 除外）。手动全平 / 达到最大层数止损 / 外部对账导致清仓同样结束本轮。

## 十一、订单最终一致性（预写 + 对账）

背景：`place_order` 是"多步、可中断"的动作，任何一步崩溃都可能留下"交易所已有单、本地不知道"的幽灵订单。用"预写 + 启动对账"兜住。**原 `order_ids`（WAL）表已删除**，其职责由 `orders` 行承担（`status` 为空 = 结果未确认）。

### 流程（见 storage/order_journal.py）

1. **预写**：向交易所发送前先把仓位行（首单时**同事务**创建）与订单行写入库，订单行 `status` 置空；
2. **发送**：用本地生成的 `order_id` 调交易所（追单每次递进复用同一 id，除非已确认订单存在）；
3. **回写**：
   - 结果明确（挂上 / 拒绝 / 取消 / 过期，订单确曾存在）→ 回写该行 `status/filled_qty/avg_price`；
   - 结果未知（网络超时、响应丢失、进程崩溃）→ **保持 `status` 为空**，交给对账；
   - GTX 被拒（-5022）等"交易所从未存在的订单" → **删除预写行**，且该 `order_id` **仍可复用**；
   - **id 复用规则**：只要确认订单从未在交易所存在，就复用同一个 `order_id` 重试（同一 id 不会堆出多行）；
     一旦订单存在（被接受 / 有成交），该 id **作废**，后续下单必须换新 id。

### 状态语义（不变量）

- **`status` 为空 ⇔ 该订单结果未确认**（不是"没发过请求"）；`status IS NULL` 就是待对账清单。
- **仓位与首单必须同事务**：避免"有仓位无订单"或"有订单无仓位"的孤儿。
- **策略参数先于下单写入**：策略参数存于 `grid_positions`，交易所只提供客观事实；
  对账只需 `symbol + grid_position_id`（均在订单行上），不再需要意图快照。

### 对账（storage 之外，execution/order_reconciler.py）

- 触发时机：策略启动加载仓位前（`force` 加载）；
- 规则：对每条 `status IS NULL`：
  - 距创建时间过近（< 最小年龄）→ 跳过，留给下一次；
  - query 到有效订单（open / closed / 有任何成交）→ 用交易所事实回写该行；
  - query 不到 → 删除该行（交易所从未存在）。
- 对账查询异常单条容忍，不中断整个对账。

### 归谁调

- 记账包装 `JournaledTradingPort` 实现 `TradingPort`：`place` 内完成 预写 / 回写；`query` / `cancel` 透传并把观察到的终态（成交/撤单/过期）回写账本，避免追单器的中间订单在库里停留在 `open`。策略与追单器只依赖端口，不感知日志存在。
- 策略加载：`strategy_key` → `OrderJournal.load_active_positions`（含关联订单聚合）。

## 十二、只读 Web 控制台（P0）

**部署形态**：`run.py` 是唯一进程入口，同时承载控制台 API 与策略运行时。
API 路由用 `OrderJournalReader` 打开账本，只发 SELECT、不建表、不写、不调交易所；
同进程内的策略运行时是账本唯一写者。`StrategyRuntime` 按启用的配置分别装配
WS / Timer 事件循环（守护线程），没有启用配置或装配失败时只记录日志，控制台仍可用。
单进程形态的明确代价：进程重启（含 API 变更部署）会同时中断交易；WAL 仍用于
同进程内读写隔离与外部只读工具。

**端点（全部 `GET`，`/api` 前缀）**：

| 端点 | 返回 |
| --- | --- |
| `/api/health` | 服务时间 + 账本路径 + 结构校验状态（免鉴权；携带有效 Key 时 `authenticated=true`） |
| `/api/overview` | 按账户分区的策略数、仓位/订单计数、已实现盈亏、未确认订单告警（含未归属分区） |
| `/api/strategies` | 按 `strategy_key` 聚合的策略摘要 |
| `/api/positions?strategy_key=&include_closed=` | 逻辑仓位派生视图（数量/均价/phase/止损止盈线/待成交出场单） |
| `/api/positions/archived?strategy_key=&limit=&offset=` | 归档仓位分页（`active=0`，按 `updated_at` 倒序；返回 `items/total/limit/offset`） |
| `/api/positions/{id}` | 仓位详情 + 全部订单 |
| `/api/orders?strategy_key=&status=&limit=&offset=` | 订单分页（`status=unconfirmed` 映射 `status IS NULL`） |
| `/api/strategies/{strategy_key}/rounds?limit=&offset=` | 策略执行轮次分页（`seq` 倒序，当前轮在最前） |
| `/api/rounds/{round_id}` | 单个轮次视图（盈亏 / 最大浮亏 R / 目标 / 进度 / 结束原因） |
| `/api/exchange-accounts` | 交易所账户列表（只返回元数据与 API Key 掩码） |
| `/api/exchange-accounts/{id}` | 单个账户元数据 |
| `POST /api/exchange-accounts` | 新建账户（密钥只写不读） |
| `PUT /api/exchange-accounts/{id}` | 更新名称 / 密钥 / 模拟盘参数 / 启用状态；密钥留空表示不改 |
| `POST /api/exchange-accounts/{id}/test` | 连接测试并回写 `status` |

**总览账户口径（Step 42）**：`/api/overview` 不再返回跨账户合计，
响应结构为 `accounts: [AccountOverviewView]` + `unassigned`：

- 账户归属以 `strategy_configs.payload.account_id` 为准（配置不可变），
  运行态心跳只作兜底；离线 / 暂停 / 已停用策略仍能正确归属；
- 账户名称、类型与启用状态取自 `exchange_accounts`，分区顺序为
  `live → demo → paper → 未知类型`，同类型按账户名称排序；
- 没有策略摘要的账户不生成分区；
- 配置已删除但账本仍有历史策略时，`account_id` 为空，进入独立的
  `unassigned` 分区，不混入任何真实账户；
- 告警按 `strategy_key` 归属到对应分区；无法归属的告警进入 `unassigned`。

**边界约束**：

- 派生逻辑只有一份：API 复用 `GridPosition` 的计算属性，不在 service 里重写数量/均价/盈亏公式；
- 响应模型定义在 `api/schemas.py`，`extra="forbid"`，与存储记录解耦；
- 账本端点全部只读（GET）；P1 的写面仅限 `commands` 提交（见第十三节），API 仍不写仓位 / 订单；
- 前端 `web/` 使用 HashRouter，`npm run build` 产物可挂到 API 根路径，避免 SPA history fallback；
- 默认只监听 `127.0.0.1`；API 鉴权与跨域约定见第十六节（除 `/api/health` 外的所有 `/api` 请求强制 `Authorization: Bearer`）。

## 十三、P1 控制面（命令表 + 策略内执行）

**边界**：控制台路由只写 `commands` / `strategy_configs` / `position_acks`，
绝不写 `grid_positions` / `orders`、不调交易所；所有控制动作由同进程内的
`CommandRunner` 认领执行，账本唯一写者仍是策略运行时（进程合并，职责不合并）。

```
web ──POST /api/.../commands──▶ commands(pending) ──认领──▶ CommandRunner
                                                              │
                                                              ▼
                                              ControllableStrategy（持 _callback_lock）
                                                              │
                                                              ▼
                                           既有 Gateway / PositionLifecycle / 交易所
```

**命令动作与语义**：

| action | 执行 | 说明 |
| --- | --- | --- |
| `pause` | `is_running=False` | 停止新的入场/离场决策；在途出场单仍每根跟踪、持仓对账仍执行 |
| `resume` | `is_running=True` | 恢复决策；止损暂停后也可手动恢复 |
| `close_all` | `close_position=True` | 一次性边沿标志，下一根完成 K 线消费；`is_running=False` 时也执行（kill switch 依赖） |
| `cancel_entries` | 持锁逐仓位 `settle_pending_entries` | 只撤未成交入场单，不碰出场单；归零仓位按 `ENTRY_DISCARDED` 归档 |
| `kill_switch` | 对全部可控策略 `request_close_all` + `pause` | 先置全平标志再暂停，下一根仍会执行全平 |

**状态机**：`pending → running → succeeded | failed`。认领用条件 UPDATE（`WHERE status='pending'`）
保证多进程/多线程只有一个执行者；执行异常由 runner 记录并标记 `failed`，不中断轮询线程。

**审计**：`commands` 行即审计记录（requested_by / requested_at / started_at / finished_at / result）；
`idempotency_key` 唯一索引用于前端防重复提交。

**运行态心跳（非账本）**：策略列表从账本派生，而"刚启动、尚未产生订单"的策略在账本中不存在。
`CommandRunner` 每轮把 `ControllableStrategy.runtime_info()` 原子写入 `.data/runtime.json`
（`RuntimeRegistry`，临时文件 + `os.replace`）；API 读取后与账本摘要按 `strategy_key` 合并：
心跳 ≤15s 视为在线并回报 `is_running`，过期/缺失视为离线（`alive=False`、`running=None`）。
进程正常退出时删除心跳；文件损坏只记录 warning，不影响账本与命令执行。
前端根据 `alive` 禁用控制按钮，避免对离线策略提交注定失败的命令。

**对账运行态（资金安全）**：`PositionReconciler` 每次成功查询交易所持仓后，把
`exchange_qty` / `local_qty` / `gap`（本地减交易所）与查询时间写入心跳快照；
`PositionLifecycle` 统计每个出场单的连续查询失败次数。心跳随 `StrategyRuntime` 上报，
API 在 `/api/overview` 对 `gap < 0`（交易所多于本地，来源不明）与连续失败 ≥3 次
生成 critical / warning 告警，并在策略摘要中返回 `reconcile` 视图。
**只暴露事实，不自动收编外部仓位、不自动平仓**：处置必须由人工确认，避免策略
把来源不明的仓位误当成自己的网格层。本地为零、交易所非零同样会查询并暴露，
"无本地仓位就跳过"会掩盖外部单独开仓。

**人工仓位声明（`position_acks`）**：操作者可在总览页把"交易所多于本地"的差额声明为人工仓位。
声明只影响告警抑制，不改变账本与交易：API 写入 `position_acks`（软撤销、保留历史），
策略运行时不读取该表。概览按当前差额与声明数量判定——覆盖则静默；仍有未解释差额继续
critical 告警；声明大于当前差额或差额已消失时 warning `position_ack_stale`。
新建声明自动替换同策略的旧声明（旧行置 revoked），撤销幂等，不提供物理删除。

**迁移**：`scripts/migrations/002_add_commands.py` 幂等建表；`CommandStore` 打开缺表库时响亮报错并指向该脚本，
不在业务代码里自动迁移。

## 十四、P2 行情与指标

**数据源**：控制台不持有交易/账户能力，只通过 `BinanceMarketData`（`MarketDataPort`）读取公共行情。
`create_public_market_data()` 零凭据构造；`MarketDataProvider` 在首次请求时才 `load_markets`，失败返回 503，
控制台其它页面不受影响。行情请求不写账本、不下单。

**端点**：

| 端点 | 返回 |
| --- | --- |
| `GET /api/market/chart?symbol=&timeframe=&limit=` | 公共 OHLCV + AlphaTrend 点（`alpha_value` / `trend` / `is_breakout`）+ 当前趋势方向 + 最近突破时间 |

指标复用策略层 `alpha_trend_indicator`（ATR 1.0 / period 8，与 `AlphaTrendSignal` 默认参数一致），
API 不复制公式；`limit` 20–1000，默认 300。非法交易对 / 周期 422，无行情或上游失败 502/503。

**前端**：`web/` 新增"行情"页（04）：lightweight-charts v5 蜡烛图 + AlphaTrend 线，叠加
账本中的活跃仓位入场/止损/止盈价格线与订单 IN/OUT 标记（按 K 线周期归并，WAL 未确认用琥珀色）；
价格轴精度按最新价动态选择，避免小币种被截断成两位小数。

**IN/OUT 标记口径（Step 44）**：IN 按委托创建时间归并到决策 K 线；OUT 只对
**已成交**的出场单绘制（`status=closed` 且 `filled_qty>0`），位置取"挂单之后、
结算之前第一根触及限价的 K 线"（SELL 看 `high >= 委托价`，BUY 看 `low <= 委托价`），
数据窗口不足时退回结算时间所在 K 线。限价止盈在入场时即挂出，但未成交前不会
产生 OUT，避免与 IN 重叠在同一根 K 线。

## 十五、P3 策略配置管理

**边界**：策略参数从 `template/*.py` 迁移到 sqlite `strategy_configs`；控制台路由只写该表，
不写 `grid_positions` / `orders`、不调交易所。同进程内的策略运行时仍是账本唯一写者。

**生效模型（Step 36）**：统一入口启动时读取一次配置并装配；传入 `configs_provider` 后，
`StrategyRuntime` 每 2 秒轮询 `strategy_configs`：

- **热新增**：新增启用配置按 `data_source` 构造 `StrategyTask`，挂到既有循环
  （WS 新流通过断开重连重新订阅，Timer 动态加入订阅），并注册到 `CommandRunner`；
- **调参热更新**：现有配置 `version` 变化且身份字段不变时，调用
  `SignalGridStrategy.apply_config` 更新参数并重建闸门 / 离场策略链，
  保留仓位、订单与信号去重状态；
- **不可变与重启**：`symbol` / `timeframe` / `position_side` / `master_side` /
  `data_source` 创建后不可修改（API 409，前端编辑态禁用）；停用 / 启用走生命周期
  流程（运行时异步推进），不再要求重启；启用未运行配置走热新增；
- **配置删除**：仅 `lifecycle=disabled`（已停用且无待守护仓位）的配置允许删除。
  删除只移除 `strategy_configs` 行，订单 / 仓位 / 轮次等账本行全部保留；运行时
  发现配置消失后，从事件循环摘除任务、注销命令并刷新心跳，后续可用同一
  `strategy_key` 重建；
- **仓位归属护栏（Step 40）**：同一账户、同一 `symbol + position_side` 只允许一个
  策略运行。`StrategyRuntime` 在启动装配与热新增时按冲突键去重，后到者记录 ERROR
  并跳过，冲突解除后下一轮自动重试。交易所净持仓不按 `strategy_key` 隔离，
  多策略同方向并行会让 `PositionReconciler` 把对方成交误判为外部平仓，
  并把本地仓位扣成不可下单的尘埃残量。护栏只拦截 ACTIVE 策略：
  `disabling` / `guard` 必须加载（ABANDON 处置、出场单跟踪），不占冲突键；
  暂停且已无持仓的策略不占用交易所仓位，暂停但仍有持仓的仍视为占用；
  热恢复（`desired_running=True`）前同样复查占用，避免绕过护栏。
- 单条配置解析或装配失败只记录日志，不影响其它策略与后续轮询。

**端点**：

| 方法 | 端点 | 语义 |
| --- | --- | --- |
| `GET /api/configs` | 配置列表 | 按 `strategy_key` 排序 |
| `GET /api/configs/defaults` | 表单默认值 | 新建配置预填 |
| `GET /api/configs/{key}` | 单条配置 | 不存在 404 |
| `POST /api/configs` | 新建配置 | 键冲突 409，版本从 1 开始 |
| `PUT /api/configs/{key}` | 覆盖更新 | `expected_version` 乐观锁；陈旧版本 409 |
| `DELETE /api/configs/{key}` | 删除配置行 | 仅 `lifecycle=disabled`；`expected_version` 乐观锁；非 disabled 409 |

`strategy_key` 不可变；删除是移除配置行的唯一入口，且必须先完成停用流程，
避免运行中的策略失去配置后继续交易。账本历史不随配置删除。

**护栏**：`symbol` / `timeframe` / `data_source` / `position_side` / `master_side`
**创建后不可修改**（409，需新建配置）；停用允许存在活跃仓位（按处置策略执行），
仅有待守护仓位的 `guard` / 进行中的 `disabling` 不允许删除；
其余参数允许修改，保存后自动热更新。

**加载器**：`strategy/config_loader.py::build_strategy_tasks` 过滤 `enabled=1` 且
`data_source` 匹配的行，经 `StrategyConfigPayload.to_strategy_config()` 物化信号实例；
空集合启动即报错，避免静默空跑的进程。

**迁移与种子**：`scripts/migrations/003_add_strategy_configs.py` 幂等建表；
`004_seed_template_configs.py` 从模板配置构造函数播种（`INSERT OR IGNORE`，不覆盖已编辑行）。
`ConfigStore` 打开缺表库时响亮报错并指向 003，不在业务代码里自动迁移。

## 十六、远程部署、API Key 与多后端访问

**部署形态**：后端部署到服务器（监听 `0.0.0.0`），本地保留前端 Vite 开发服务器，
通过浏览器跨域访问远程 API；服务器的 `web/dist` 仍可由同一进程托管为同源控制台。

**鉴权（强制）**：

- 除 `/api/health` 外，所有 `/api/*` 请求必须携带
  `Authorization: Bearer <SMART_TRADER_API_TOKEN>`，比较使用 `secrets.compare_digest`。
- `/api/health` 免鉴权，作为监控 / 探活端点：缺失或错误的 Key 不会返回 401；
  响应中的 `authenticated` 表示请求携带的 Key 是否有效（未携带即 `false`）。
  响应只含服务时间与账本路径，不含凭据。前端以该字段显示 `API UNAUTHORIZED`
  并在“测试连接”时校验待测 Key。
- `SMART_TRADER_API_TOKEN` 是必填项：`run.py` 读取到空值时拒绝启动，
  `create_app()` 收到空 token 同样抛 `ValueError`，避免服务以无鉴权状态运行。
- 前端静态资源（`web/dist`）不鉴权，其中不包含任何秘密；生产构建禁止注入真实 Key。

**CORS**：

- 通过 `SMART_TRADER_CORS_ORIGINS`（逗号分隔）配置允许的浏览器来源，
  默认 `http://localhost:5173,http://127.0.0.1:5173`；
- 仅允许 `Authorization` / `Content-Type` / `Accept` 请求头与 GET/POST/PUT/OPTIONS 方法，
  不启用 cookie credentials；预检请求由 CORS 中间件直接响应，不进入鉴权依赖。

**前端多后端**：

- `web/src/api/backends.ts` 维护 `BackendProfile { id, name, baseUrl, apiKey }` 列表，
  持久化在 `localStorage`（`smart-trader.backends.v1` / `smart-trader.active-backend.v1`）；
- 首次打开以环境变量播种“本地”条目：`baseUrl` 为空表示同源（开发态走 Vite `/api` 代理），
  `apiKey` 取 `VITE_API_TOKEN`；此后可在界面修改并保存，本地条目不可删除；
- 请求层在每次请求时读取当前激活 profile；切换后端后取消并清空 React Query 缓存，
  重新拉取全部页面数据；401 明确提示检查 API Key；
- 管理弹窗支持新增 / 编辑 / 删除 / 测试连接（`GET /api/health` 携带待测 Key，
  以响应 `authenticated` 判定 Key 是否有效）。

**安全边界**：浏览器中的 Key（环境变量注入或 localStorage）对使用者始终可见，
其作用是阻止公网任意访问；公网部署必须经 HTTPS 反向代理，避免 Key 明文传输。

## 十七、策略执行轮次（P4）

**职责边界**：轮次是策略之上的账务与目标单元，位于 `strategy/round_manager.py`，
不参与行情判定；`SignalGridStrategy` 只负责在固定时机调用它并把状态接到入口闸门 /
离场策略链。轮次数据是账本事实（`strategy_rounds` 表），不是心跳内存态。

**模块协作**：

| 组件 | 职责 |
| --- | --- |
| `RoundManager` | 加载/创建当前轮次；每根完成 K 线 `observe(close)` 刷新已实现/浮动/累计盈亏与 R；判定目标；`request_close(reason)`；`complete_close()`；归档仓位时累加已实现盈亏；启动时收编存量仓位 |
| `RoundExitPolicy` | 轮次处于 `closing` 时，对全部有敞口/存活订单的仓位产出 `force=True`，复用现有 force 限价路径 |
| `RoundStateGate` | 轮次 `closing` 时拦截入场闸门链，收尾期间禁止开新仓 |
| `SignalGridStrategy` | 建仓写 `round_id`；手动全平 / 上限止损 / 外部对账清仓时 `request_close`；无敞口时 `complete_close` 并创建下一轮；归档统一走 `_archive` 通知 `RoundManager` |

**每根完成 K 线的顺序**（在既有流程中插入两处）：

1. 停机补偿 → 跟踪止损 → 跟踪出场单 → 持仓对账；
2. **`RoundManager.observe(close)`**：刷新本轮账务与 R；`running` 且达标时锁存 `closing(goal_reached)`；
3. `check_close_position()`：`RoundExitPolicy` 驱动全部仓位 force 离场；手动全平 / 上限止损在同一处
   `request_close`；
4. 平仓优先于开仓：`closing` 轮次由 `RoundStateGate` 拦截开仓；
5. 收集归档并写入账本；
6. **无敞口时 `complete_close()`**：结束本轮、立即创建下一轮（`abandoned` 除外）。

**为什么由 `RoundManager` 维护已归档仓位的已实现盈亏**：轮次账务必须跨越仓位归档
（单层止损离场后仓位会从 `self.positions` 移出）。管理器在归档时把仓位已实现盈亏累加到
内存累加器；重启时从 `strategy_rounds` + 该轮全部仓位（含归档）重新汇总，
`realized_baseline` 保证收编存量仓位的升级前盈亏不被重复计入。

**为什么收尾必须锁存**："全部平仓"在本系统是挂出场限价单并逐根跟踪成交，不是原子动作。
若价格回落就撤销目标，会出现反复触发、反复挂/撤单的抖动；锁存 `closing` 后只前进不后退，
直到敞口清零。

**为什么轮次目标只在 trend 模式启用**：当前 R 口径依赖趋势模式"不断加层、浮亏是试错成本、
浮盈集中在趋势段"的特征；网格模式的利润/回撤口径不同，后续单独设计。轮次本身对所有模式
都记录（作为统计单元），只是 `enable_round_take_profit` 仅允许 trend 模式开启。

**前端**：策略详情新增“轮次”Tab。当前轮次卡片展示状态、累计/已实现/浮动盈亏、R、目标与
进度条；历史表格展示每个轮次的结束原因与最终盈亏。数据来自 `GET /api/strategies/{key}/rounds`，
10 秒刷新；策略进程离线时展示最后一次落库快照。

## 十八、多交易所账户（P5）

**目标**：账户从进程级 `.env` 提升为一等实体。策略通过 `account_id` 选择账户；
同一账户内 `(symbol, position_side)` 仍互斥，不同账户可并行同一交易对同一方向。

**模块协作**：

| 组件 | 职责 |
| --- | --- |
| `ExchangeAccountStore` | `exchange_accounts` CRUD；写入时用 `SecretCipher` 加密 Key/Secret；读取返回元数据与 `api_key_hint`；`credentials()` 仅供运行期构建客户端 |
| `ExchangeAccountRegistry` | 按 `account_id` 懒构建并缓存 `Exchange`：`live` / `demo` 走 `create_binance_exchange`，`paper` 走 `PaperExchange`；向 paper 实例分发完成 K 线 |
| `PaperExchange` | 实现 `TradingPort` + `AccountPort`；K 线穿越限价成交、手续费/滑点、平均成本持仓、SQLite 持久化；不触达真实交易所 |
| `StrategyRuntime` | 按 `payload.account_id` 解析账户；冲突键包含账户；Timer 循环使用共享公共行情；把账户注册表注册为 K 线观察者 |
| `ConfigStore` / API | 创建/更新策略时校验账户存在且启用；`account_id` 是身份字段，创建后不可改；账户被引用时禁止停用 |

**行情与账户解耦**：`MarketDataProvider` 提供无凭据公共行情，所有策略与 Timer 循环共享；
账户只负责交易与账户查询。这样多账户不会重复建立行情连接。

**paper 撮合顺序**：`DataEventLoop.loop` 在提交策略任务前通知 K 线观察者；paper 实例
用完成 K 线的 `high/low` 判断限价单是否成交，写入 `paper_orders` / `paper_positions` /
`paper_account_state`；随后策略查询订单时看到最新事实。只处理 `finished=True`，并按
`(symbol, timeframe, timestamp)` 去重。

**密钥边界**：

- 前端只写不读；所有 GET 只返回 `api_key_hint`；
- `SMART_TRADER_SECRET_KEY` 必填（paper 账户除外）；缺失时 live/demo 账户构建失败并记录明确日志；
- 日志与异常消息禁止包含 Key/Secret；`bootstrap.py` 原有的前 5 位日志已删除；
- 密钥更新 v1 不热切换：保存后需重启 `run.py`，运行中的策略继续使用旧客户端。

**迁移**：

- `011_add_exchange_accounts.py`：建表；从 `.env` 的 `BINANCE_*_MAIN` 播种 `id=default`
  账户（加密存储）；为所有存量 `strategy_configs.payload` 补 `account_id=default`。幂等。
- `012_add_paper_tables.py`：建模拟盘状态/订单/持仓表。幂等。
- 新建库由 `schema.metadata.create_all` 直接创建，无需迁移。

## 十九、运行日志查看（P6）

**目标**：不登录服务器即可在控制台查看最近一到两天的运行日志，用于远程判断线上问题。

**数据来源**：`init_logging()` 的 `RotatingFileHandler` 单文件 `smart_trader.log`，
按 10MB × 5 备份轮转；日志目录由 `LOG_DIR` 决定（默认 `.data/logs`，Docker 已挂载）。
`log.active_log_dir()` 返回实际落盘目录，`run.py` 注入 API，避免默认值出现两份真相。
P6 **不修改轮转策略**：页面展示每个文件的时间范围，覆盖不足时再单独评估按天轮转。

**API 契约**：

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/logs/files` | 日志文件列表（当前文件 + 轮转备份），含大小、修改时间 |
| GET | `/api/logs/entries` | 日志条目读取：`file`、`limit`、`before_line`、`levels`、`keyword` |

**边界约束**：

- 只读：不写日志、不删文件、不调用交易所与数据库；
- 文件名只允许 `smart_trader.log` 与 `smart_trader.log.N`（`N` 为整数），拒绝路径分隔符、
  `..`、绝对路径与其它文件；响应只暴露文件名，不暴露绝对路径；
- 按**条目**返回而非裸行：格式头行开启新条目，后续不匹配的行（异常堆栈）并入上一条，
  保证按 `ERROR` 过滤时堆栈不丢失；
- 单文件受轮转上限约束（≤10MB），流式扫描 + 固定窗口，不把整文件读入内存；
  单条超长日志截断并标记；`limit` 上限 2000；
- 读取期间文件轮转/消失返回 409，由前端刷新文件列表；目录不存在返回空列表；
- 沿用全局 Bearer 鉴权；日志可能包含订单号与策略键，接口不得暴露给未认证调用方。

**限制**：API 进程本身未启动（启动即崩溃）时页面不可用，此时仍需 `docker logs`；
本功能覆盖"服务在运行但行为异常"的场景。

**前端**：侧边栏第 05 项“日志”；页面提供文件切换、级别筛选、关键词、加载更早、
自动跟随（3 秒轮询，用户上滚时暂停）、自动换行；错误/空状态复用现有组件。
