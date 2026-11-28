"""启动装配: 统一入口 run.py 使用的公共行情构建

账户凭据已迁移到数据库（`exchange_accounts` 表），不再从 `.env` 读取;
本模块只保留零凭据的公共行情入口。
"""

from smart_trader import log
from smart_trader.exchange.binance import binance_exchange
from smart_trader.exchange.ports import MarketDataPort

logger = log.getLogger(__name__)


def create_public_market_data() -> MarketDataPort:
    """只读行情（控制台与策略共享）: 零凭据, 不触达交易/账户"""
    return binance_exchange.create_public_market_data()
