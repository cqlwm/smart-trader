"""bootstrap 公共行情装配测试(构造器打桩, 不触网)"""

from typing import Any, cast

import pytest

import bootstrap


def test_create_public_market_data_delegates(monkeypatch: pytest.MonkeyPatch):
    """bootstrap 只负责委托零凭据公共行情构造器"""
    sentinel: Any = object()
    calls: list[bool] = []

    def fake_factory() -> Any:
        calls.append(True)
        return sentinel

    monkeypatch.setattr(
        bootstrap.binance_exchange, "create_public_market_data", fake_factory
    )

    result = bootstrap.create_public_market_data()

    assert result is sentinel
    assert calls == [True]
    assert cast(object, result) is sentinel
