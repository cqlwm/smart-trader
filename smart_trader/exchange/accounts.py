"""交易所账户领域对象（不持有任何密钥明文/密文）"""

from pydantic import BaseModel, ConfigDict

from smart_trader.model import (
    ExchangeAccountStatus,
    ExchangeAccountType,
    ExchangeName,
)
from smart_trader.storage.records import ExchangeAccountRow


class ExchangeAccount(BaseModel):
    """账户元数据: 供 API 视图与运行时选择使用

    密钥不在此对象中; 运行期需要明文时通过
    `ExchangeAccountStore.credentials(account_id)` 解密。
    """

    model_config = ConfigDict(extra="forbid")

    id: str
    name: str
    exchange: ExchangeName
    account_type: ExchangeAccountType
    api_key_hint: str
    enabled: bool
    status: ExchangeAccountStatus
    last_validated_at: str | None
    validation_error: str | None
    paper_initial_balance: float
    paper_fee_rate: float
    paper_slippage_rate: float
    version: int
    created_at: str
    updated_at: str

    @property
    def is_paper(self) -> bool:
        return self.account_type is ExchangeAccountType.PAPER

    @property
    def requires_credentials(self) -> bool:
        return not self.is_paper

    @classmethod
    def from_row(cls, row: ExchangeAccountRow) -> "ExchangeAccount":
        return cls(
            id=row.id,
            name=row.name,
            exchange=row.exchange,
            account_type=row.account_type,
            api_key_hint=row.api_key_hint,
            enabled=row.enabled,
            status=row.status,
            last_validated_at=row.last_validated_at,
            validation_error=row.validation_error,
            paper_initial_balance=row.paper_initial_balance,
            paper_fee_rate=row.paper_fee_rate,
            paper_slippage_rate=row.paper_slippage_rate,
            version=row.version,
            created_at=row.created_at,
            updated_at=row.updated_at,
        )
