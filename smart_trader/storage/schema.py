"""存储层表结构（SQLAlchemy Core Table 元数据）

schema 的**唯一来源**: 列定义、约束、索引都只在这里出现一次;

- 建库走 `metadata.create_all()`;
- `order_journal.py` 的所有语句都引用这里的 table 对象;
- 列类型刻意与 DDL 对齐（TEXT / INTEGER / REAL）,
  `tests/test_storage_schema.py` 用冻结的 DDL 快照做等价性校验。

有意变更库结构时: 先改本文件 → 同步更新等价性测试的冻结快照。
"""

from sqlalchemy import (
    REAL,
    Column,
    Index,
    Integer,
    MetaData,
    PrimaryKeyConstraint,
    Table,
    Text,
    text,
)

metadata = MetaData()

# ---- grid_positions: 逻辑仓位（GridPosition）的策略参数与运行时状态 ----
# 价格 / 数量 / 相位由 orders 派生, 不落库; 唯一物化的状态标记是 active。

grid_positions = Table(
    "grid_positions",
    metadata,
    Column("id", Text, primary_key=True),
    Column("strategy_key", Text, nullable=False),
    Column("symbol", Text, nullable=False),
    Column("position_side", Text, nullable=False),
    Column("main_order_side", Text, nullable=False),
    Column[float]("opening_quantity", REAL, nullable=False, server_default=text("0")),
    Column[float]("opening_price", REAL, nullable=False, server_default=text("0")),
    Column[float]("fixed_take_profit_rate", REAL, nullable=False),
    Column[float]("signal_min_take_profit_rate", REAL, nullable=False),
    Column("enable_stop_loss", Integer, nullable=False, server_default=text("0")),
    Column[float]("stop_loss_rate", REAL, nullable=False, server_default=text("0")),
    Column("enable_trailing_stop", Integer, nullable=False, server_default=text("0")),
    Column[float]("trailing_stop_rate", REAL, nullable=False, server_default=text("0")),
    Column[float](
        "trailing_stop_activation_rate", REAL, nullable=False, server_default=text("0")
    ),
    Column[float]("trailing_stop_price", REAL),
    Column("active", Integer, nullable=False, server_default=text("1")),
    Column("created_at", Text, nullable=False),
    Column("updated_at", Text, nullable=False),
    # 审计列必须排在表尾: 存量库迁移用 ALTER TABLE ADD COLUMN(只能追加),
    # 建列位置与冻结契约一致才能通过结构等价测试
    Column("closed_reason", Text),
    # 归属执行轮次; 存量行为 NULL, 由策略启动时收编
    Column("round_id", Text),
)
Index(
    "idx_grid_positions_strategy",
    grid_positions.c.strategy_key,
    grid_positions.c.active,
)
Index("idx_grid_positions_round", grid_positions.c.round_id)

# ---- orders: 订单流水（先落行、再发交易所） ----
# `status` 为空 = 结果未确认, 承担 WAL 标记与对账线索。

orders = Table(
    "orders",
    metadata,
    Column("order_id", Text, primary_key=True),
    Column("grid_position_id", Text, nullable=False),
    Column("strategy_key", Text, nullable=False),
    Column("symbol", Text, nullable=False),
    Column("side", Text, nullable=False),
    Column("type", Text, nullable=False),
    Column[float]("price", REAL),
    Column[float]("quantity", REAL, nullable=False, server_default=text("0")),
    Column[float]("filled_qty", REAL, nullable=False, server_default=text("0")),
    Column[float]("avg_price", REAL),
    Column("status", Text),
    Column("created_at", Text, nullable=False),
    Column("updated_at", Text, nullable=False),
)
Index("idx_orders_position", orders.c.grid_position_id)
Index("idx_orders_pending", orders.c.strategy_key, orders.c.status)

# ---- commands: 控制面输入队列 + 审计日志 ----
# 只由 CommandStore 写; strategy_key 为空表示全局命令（仅 kill_switch）。

commands = Table(
    "commands",
    metadata,
    Column("id", Text, primary_key=True),
    Column("strategy_key", Text),
    Column("action", Text, nullable=False),
    Column("status", Text, nullable=False),
    Column("params", Text, nullable=False, server_default=text("'{}'")),
    Column("result", Text),
    Column("requested_by", Text, nullable=False, server_default=text("'web'")),
    Column("idempotency_key", Text, unique=True),
    Column("requested_at", Text, nullable=False),
    Column("started_at", Text),
    Column("finished_at", Text),
    Column("updated_at", Text, nullable=False),
)
Index("idx_commands_status", commands.c.status, commands.c.requested_at)
Index("idx_commands_strategy", commands.c.strategy_key, commands.c.requested_at)

# ---- strategy_configs: P3 策略实例参数 ----
# payload 是 StrategyConfigPayload 的 JSON 文本; 存储层不 import 策略层。
# 无删除语义: enabled=0 即停用, 保留行以维持策略键与历史账本的关联。

strategy_configs = Table(
    "strategy_configs",
    metadata,
    Column("strategy_key", Text, primary_key=True),
    Column("payload", Text, nullable=False),
    Column("version", Integer, nullable=False),
    Column("enabled", Integer, nullable=False, server_default=text("1")),
    Column("updated_by", Text, nullable=False, server_default=text("'web'")),
    Column("created_at", Text, nullable=False),
    Column("updated_at", Text, nullable=False),
    # 生命周期: 新列必须追加在末尾, 与编号迁移脚本的 ALTER TABLE 顺序一致
    Column("desired_running", Integer, nullable=False, server_default=text("1")),
    Column("lifecycle", Text, nullable=False, server_default=text("'active'")),
    Column("disable_policy", Text),
    Column("disable_requested_at", Text),
    Column("disable_completed_at", Text),
    Column("disable_error", Text),
)

# ---- position_acks: 人工外部仓位声明（对账告警抑制, 不参与交易） ----
# 一行表示"某策略某方向的交易所持仓中, 有 external_qty 是人工仓位"。
# 只由 API 的 PositionAckStore 写; 策略进程不读取, 不改变本地账本。
# 无删除: status=revoked 保留历史, 同一策略同时最多一条 active。

position_acks = Table(
    "position_acks",
    metadata,
    Column("id", Text, primary_key=True),
    Column("strategy_key", Text, nullable=False),
    Column("symbol", Text, nullable=False),
    Column("position_side", Text, nullable=False),
    Column[float]("external_qty", REAL, nullable=False),
    Column("note", Text, nullable=False, server_default=text("''")),
    Column("status", Text, nullable=False),
    Column("acknowledged_by", Text, nullable=False, server_default=text("'web'")),
    Column("acknowledged_at", Text, nullable=False),
    Column("revoked_at", Text),
    Column("revoked_by", Text),
    Column("updated_at", Text, nullable=False),
)
Index(
    "idx_position_acks_active",
    position_acks.c.strategy_key,
    position_acks.c.status,
)

# ---- strategy_kline_state: 每策略最后处理的完成K线水位 ----
# 停机期间可能错过反向离场信号; 重启时用它确定回放起点（毫秒时间戳）。
# 只由策略进程在每根完成K线处理后写入, 控制台只读。

strategy_kline_state = Table(
    "strategy_kline_state",
    metadata,
    Column("strategy_key", Text, primary_key=True),
    Column("last_finished_kline_ms", Integer, nullable=False),
    Column("updated_at", Text, nullable=False),
)

# ---- strategy_rounds: 策略执行轮次 ----
# 一行 = 一个轮次; 价格/数量仍由 orders 派生, 本表只保存轮次账务与状态。

strategy_rounds = Table(
    "strategy_rounds",
    metadata,
    Column("id", Text, primary_key=True),
    Column("strategy_key", Text, nullable=False),
    Column("seq", Integer, nullable=False),
    Column("status", Text, nullable=False),
    Column("close_reason", Text),
    Column[float]("realized_baseline", REAL, nullable=False, server_default=text("0")),
    Column[float]("max_loss", REAL, nullable=False, server_default=text("0")),
    Column[float]("realized_pnl", REAL, nullable=False, server_default=text("0")),
    Column[float]("unrealized_pnl", REAL, nullable=False, server_default=text("0")),
    Column[float]("total_pnl", REAL, nullable=False, server_default=text("0")),
    Column[float]("target_amount", REAL, nullable=False, server_default=text("0")),
    Column("started_at", Text, nullable=False),
    Column("triggered_at", Text),
    Column("closed_at", Text),
    Column("updated_at", Text, nullable=False),
)
Index(
    "idx_strategy_rounds_current",
    strategy_rounds.c.strategy_key,
    strategy_rounds.c.status,
)
Index(
    "idx_strategy_rounds_seq",
    strategy_rounds.c.strategy_key,
    strategy_rounds.c.seq,
)

# ---- exchange_accounts: 交易所账户 ----
# 密钥只存 Fernet 密文; api_key_hint 用于列表展示, 不得存明文。

exchange_accounts = Table(
    "exchange_accounts",
    metadata,
    Column("id", Text, primary_key=True),
    Column("name", Text, nullable=False, unique=True),
    Column("exchange", Text, nullable=False),
    Column("account_type", Text, nullable=False),
    Column("api_key_encrypted", Text),
    Column("api_secret_encrypted", Text),
    Column("api_key_hint", Text, nullable=False, server_default=text("''")),
    Column("enabled", Integer, nullable=False, server_default=text("1")),
    Column("status", Text, nullable=False, server_default=text("'unvalidated'")),
    Column("last_validated_at", Text),
    Column("validation_error", Text),
    Column[float](
        "paper_initial_balance", REAL, nullable=False, server_default=text("10000")
    ),
    Column[float](
        "paper_fee_rate", REAL, nullable=False, server_default=text("0.0005")
    ),
    Column[float](
        "paper_slippage_rate", REAL, nullable=False, server_default=text("0")
    ),
    Column("version", Integer, nullable=False, server_default=text("1")),
    Column("created_by", Text, nullable=False, server_default=text("'web'")),
    Column("updated_by", Text, nullable=False, server_default=text("'web'")),
    Column("created_at", Text, nullable=False),
    Column("updated_at", Text, nullable=False),
)

# ---- paper_*: 内部模拟盘状态（与策略 orders / grid_positions 分离） ----

paper_account_state = Table(
    "paper_account_state",
    metadata,
    Column("account_id", Text, primary_key=True),
    Column[float]("initial_balance", REAL, nullable=False),
    Column[float]("cash_balance", REAL, nullable=False),
    Column[float]("realized_pnl", REAL, nullable=False, server_default=text("0")),
    Column[float]("fees_paid", REAL, nullable=False, server_default=text("0")),
    Column("updated_at", Text, nullable=False),
)

paper_orders = Table(
    "paper_orders",
    metadata,
    Column("account_id", Text, nullable=False),
    Column("custom_id", Text, nullable=False),
    Column("symbol", Text, nullable=False),
    Column("side", Text, nullable=False),
    Column[float]("quantity", REAL, nullable=False),
    Column[float]("price", REAL),
    Column[float]("filled_qty", REAL, nullable=False, server_default=text("0")),
    Column[float]("avg_price", REAL),
    Column("status", Text, nullable=False),
    Column("created_at", Text, nullable=False),
    Column("updated_at", Text, nullable=False),
    PrimaryKeyConstraint("account_id", "custom_id"),
)
Index(
    "idx_paper_orders_symbol",
    paper_orders.c.account_id,
    paper_orders.c.symbol,
    paper_orders.c.status,
)

paper_positions = Table(
    "paper_positions",
    metadata,
    Column("account_id", Text, nullable=False),
    Column("symbol", Text, nullable=False),
    Column("position_side", Text, nullable=False),
    Column[float]("quantity", REAL, nullable=False),
    Column[float]("avg_price", REAL, nullable=False, server_default=text("0")),
    Column[float]("realized_pnl", REAL, nullable=False, server_default=text("0")),
    Column("updated_at", Text, nullable=False),
    PrimaryKeyConstraint("account_id", "symbol"),
)
