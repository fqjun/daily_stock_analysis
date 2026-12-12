import logging
import sys
from types import SimpleNamespace

import pandas as pd
import pytest
import requests

from data_provider.akshare_fetcher import (
    AkshareFetcher,
    SINA_REALTIME_ENDPOINT,
    TENCENT_REALTIME_ENDPOINT,
)


class _DummyCircuitBreaker:
    def __init__(self):
        self.failures = []
        self.successes = []

    def is_available(self, source: str) -> bool:
        return True

    def record_success(self, source: str) -> None:
        self.successes.append(source)

    def record_failure(self, source: str, error=None) -> None:
        self.failures.append((source, error))


class _DummyResponse:
    def __init__(self, status_code: int, text: str):
        self.status_code = status_code
        self.text = text
        self.encoding = None


def _make_sina_payload() -> str:
    fields = [
        "大秦铁路", "5.100", "5.000", "5.190", "5.200", "5.050", "5.180", "5.190",
        "123456", "789012"
    ]
    fields.extend(["0"] * 20)
    fields.extend(["2026-03-08", "15:00:00"])
    return f'var hq_str_sh601006="{",".join(fields)}";'


def _make_tencent_payload(
    *,
    code: str = "601006",
    timestamp: str = "",
    price: str = "5.19",
    volume: str = "1234",
    amount_triplet: str = "",
    amount_wan: str = "640.45",
    turnover_rate: str = "0.69",
    circ_mv_yi: str = "0.93",
    total_mv_yi: str = "1.20",
) -> str:
    fields = ["0"] * 50
    fields[1] = "大秦铁路"
    fields[2] = code
    fields[3] = price
    fields[4] = "5.00"
    fields[5] = "5.10"
    fields[6] = volume
    fields[30] = timestamp
    fields[31] = "0.19"
    fields[32] = "3.80"
    fields[33] = "5.20"
    fields[34] = "5.05"
    if amount_triplet:
        fields[35] = amount_triplet
    fields[37] = amount_wan
    fields[38] = turnover_rate
    fields[39] = "12.3"
    fields[43] = "2.00"
    fields[44] = circ_mv_yi
    fields[45] = total_mv_yi
    fields[46] = "1.20"
    fields[49] = "0.63"
    return f'v_sh{code}="{"~".join(fields)}";'


@pytest.fixture
def akshare_fetcher(monkeypatch):
    fetcher = AkshareFetcher()
    monkeypatch.setattr(fetcher, "_enforce_rate_limit", lambda: None)
    return fetcher


def test_sina_realtime_success_logs_endpoint(caplog, monkeypatch, akshare_fetcher):
    breaker = _DummyCircuitBreaker()
    monkeypatch.setattr("data_provider.akshare_fetcher.get_realtime_circuit_breaker", lambda: breaker)
    monkeypatch.setattr(
        "data_provider.akshare_fetcher.requests.get",
        lambda *args, **kwargs: _DummyResponse(200, _make_sina_payload()),
    )

    with caplog.at_level(logging.INFO):
        quote = akshare_fetcher._get_stock_realtime_quote_sina("601006")

    assert quote is not None
    assert quote.name == "大秦铁路"
    assert quote.price == 5.19
    assert breaker.successes == ["akshare_sina"]
    assert f"endpoint={SINA_REALTIME_ENDPOINT}" in caplog.text
    assert "[Realtime-Sina] 601006 大秦铁路:" in caplog.text


def test_sina_realtime_remote_disconnect_logs_category(caplog, monkeypatch, akshare_fetcher):
    breaker = _DummyCircuitBreaker()
    monkeypatch.setattr("data_provider.akshare_fetcher.get_realtime_circuit_breaker", lambda: breaker)

    def _raise_disconnect(*args, **kwargs):
        raise requests.exceptions.ConnectionError("Remote end closed connection without response")

    monkeypatch.setattr("data_provider.akshare_fetcher.requests.get", _raise_disconnect)

    with caplog.at_level(logging.INFO):
        quote = akshare_fetcher._get_stock_realtime_quote_sina("601006")

    assert quote is None
    assert breaker.failures
    source_key, message = breaker.failures[0]
    assert source_key == "akshare_sina"
    assert "category=remote_disconnect" in message
    assert f"endpoint={SINA_REALTIME_ENDPOINT}" in caplog.text
    assert "Sina realtime quote request failed:" in caplog.text


def test_tencent_realtime_http_status_logs_endpoint(caplog, monkeypatch, akshare_fetcher):
    breaker = _DummyCircuitBreaker()
    monkeypatch.setattr("data_provider.akshare_fetcher.get_realtime_circuit_breaker", lambda: breaker)
    monkeypatch.setattr(
        "data_provider.akshare_fetcher.requests.get",
        lambda *args, **kwargs: _DummyResponse(503, "service unavailable"),
    )

    with caplog.at_level(logging.INFO):
        quote = akshare_fetcher._get_stock_realtime_quote_tencent("601006")

    assert quote is None
    assert breaker.failures
    source_key, message = breaker.failures[0]
    assert source_key == "akshare_tencent"
    assert "category=http_status" in message
    assert "detail=HTTP 503" in message
    assert f"endpoint={TENCENT_REALTIME_ENDPOINT}" in caplog.text


def test_tencent_realtime_success_logs_endpoint(caplog, monkeypatch, akshare_fetcher):
    breaker = _DummyCircuitBreaker()
    monkeypatch.setattr("data_provider.akshare_fetcher.get_realtime_circuit_breaker", lambda: breaker)
    monkeypatch.setattr(
        "data_provider.akshare_fetcher.requests.get",
        lambda *args, **kwargs: _DummyResponse(200, _make_tencent_payload()),
    )

    with caplog.at_level(logging.INFO):
        quote = akshare_fetcher._get_stock_realtime_quote_tencent("601006")

    assert quote is not None
    assert quote.name == "大秦铁路"
    assert quote.price == 5.19
    assert quote.volume == 123400
    assert quote.amount == 6404500
    assert breaker.successes == ["akshare_tencent"]
    assert f"endpoint={TENCENT_REALTIME_ENDPOINT}" in caplog.text
    assert "[Realtime-Tencent] 601006 大秦铁路:" in caplog.text


def test_tencent_realtime_volume_keeps_share_unit_when_turnover_matches(monkeypatch, akshare_fetcher):
    breaker = _DummyCircuitBreaker()
    monkeypatch.setattr("data_provider.akshare_fetcher.get_realtime_circuit_breaker", lambda: breaker)
    monkeypatch.setattr(
        "data_provider.akshare_fetcher.requests.get",
        lambda *args, **kwargs: _DummyResponse(
            200,
            _make_tencent_payload(
                code="688691",
                timestamp="20261204150000",
                price="122.70",
                volume="10931723",
                amount_triplet="122.70/10931723/1327404280",
                amount_wan="168369.8131",
                turnover_rate="14.98",
                circ_mv_yi="89.53",
                total_mv_yi="147.24",
            ),
        ),
    )

    quote = akshare_fetcher._get_stock_realtime_quote_tencent("688691")

    assert quote is not None
    assert quote.volume == 10931723
    assert quote.amount == 1327404280
    assert quote.as_of == "2026-12-04T15:00:00+08:00"
    assert quote.trade_date == "2026-12-04"


def test_tencent_realtime_volume_falls_back_to_legacy_hand_unit_when_not_cross_checkable(
    monkeypatch, akshare_fetcher
):
    breaker = _DummyCircuitBreaker()
    monkeypatch.setattr("data_provider.akshare_fetcher.get_realtime_circuit_breaker", lambda: breaker)
    monkeypatch.setattr(
        "data_provider.akshare_fetcher.requests.get",
        lambda *args, **kwargs: _DummyResponse(
            200,
            _make_tencent_payload(
                volume="1234",
                turnover_rate="",
                circ_mv_yi="",
            ),
        ),
    )

    quote = akshare_fetcher._get_stock_realtime_quote_tencent("601006")

    assert quote is not None
    assert quote.volume == 123400


def test_tencent_quote_with_wrong_security_is_rejected(monkeypatch, akshare_fetcher):
    breaker = _DummyCircuitBreaker()
    monkeypatch.setattr("data_provider.akshare_fetcher.get_realtime_circuit_breaker", lambda: breaker)
    monkeypatch.setattr("data_provider.akshare_fetcher.requests.get",
                        lambda *args, **kwargs: _DummyResponse(200, _make_tencent_payload(code="601006")))
    assert akshare_fetcher._get_stock_realtime_quote_tencent("688691") is None
    assert not breaker.successes


def test_hot_stocks_uses_eastmoney_hot_ranking_when_available(monkeypatch, akshare_fetcher):
    fake_akshare = SimpleNamespace()
    monkeypatch.setitem(sys.modules, "akshare", fake_akshare)
    monkeypatch.setattr(
        akshare_fetcher,
        "_get_eastmoney_hot_stocks",
        lambda _ak, n: [
            {
                "rank": 1,
                "code": "SZ000066",
                "name": "中国长城",
                "price": 21.8,
                "change_pct": 9.99,
                "source": "东方财富人气榜",
            }
        ],
    )

    result = akshare_fetcher.get_hot_stocks(5)

    assert result[0]["source"] == "东方财富人气榜"
    assert result[0]["name"] == "中国长城"


def test_hot_stocks_falls_back_to_xueqiu_when_primary_sources_empty(monkeypatch, akshare_fetcher):
    call_order = []

    def _eastmoney(_ak, _n):
        call_order.append("eastmoney_hot")
        return None

    def _up(_ak, _n):
        call_order.append("eastmoney_hot_up")
        return []

    def _xueqiu(_ak, _n):
        call_order.append("xueqiu")
        return [
            {
                "rank": 1,
                "code": "SH600004",
                "name": "华夏银行",
                "price": 7.21,
                "change_pct": None,
                "source": "雪球关注榜",
            }
        ]

    monkeypatch.setattr(akshare_fetcher, "_get_eastmoney_hot_stocks", _eastmoney)
    monkeypatch.setattr(akshare_fetcher, "_get_eastmoney_hot_up_stocks", _up)
    monkeypatch.setattr(akshare_fetcher, "_get_xueqiu_hot_stocks", _xueqiu)

    result = akshare_fetcher.get_hot_stocks(5)

    assert call_order == ["eastmoney_hot", "eastmoney_hot_up", "xueqiu"]
    assert result == [
        {
            "rank": 1,
            "code": "SH600004",
            "name": "华夏银行",
            "price": 7.21,
            "change_pct": None,
            "source": "雪球关注榜",
        }
    ]


def test_limit_up_pool_zero_pads_first_seal_times_before_sorting(monkeypatch, akshare_fetcher):
    df = pd.DataFrame(
        [
            {
                "代码": "000002",
                "名称": "午后股",
                "涨跌幅": 10.0,
                "最新价": 12.3,
                "成交额": 1,
                "换手率": 2,
                "封板资金": 3,
                "首次封板时间": 141354,
                "最后封板时间": 141500,
                "炸板次数": 0,
                "涨停统计": "1/1",
                "连板数": 1,
                "所属行业": "地产",
            },
            {
                "代码": "000001",
                "名称": "竞价股",
                "涨跌幅": 10.0,
                "最新价": 10.0,
                "成交额": 1,
                "换手率": 2,
                "封板资金": 3,
                "首次封板时间": 92500,
                "最后封板时间": 93000,
                "炸板次数": 0,
                "涨停统计": "1/1",
                "连板数": 1,
                "所属行业": "计算机",
            },
            {
                "代码": "000003",
                "名称": "早盘股",
                "涨跌幅": 10.0,
                "最新价": 11.0,
                "成交额": 1,
                "换手率": 2,
                "封板资金": 3,
                "首次封板时间": 101500,
                "最后封板时间": 102000,
                "炸板次数": 0,
                "涨停统计": "1/1",
                "连板数": 1,
                "所属行业": "电子",
            },
        ]
    )
    fake_akshare = SimpleNamespace(stock_zt_pool_em=lambda date: df)
    monkeypatch.setitem(sys.modules, "akshare", fake_akshare)

    result = akshare_fetcher.get_limit_up_pool(date="20260511", n=3)

    assert [row["code"] for row in result] == ["000001", "000003", "000002"]
    assert result[0]["first_limit_time"] == "092500"
    assert result[0]["last_limit_time"] == "093000"


def test_named_tencent_quote_refuses_unmanaged_legacy_transport(monkeypatch):
    from unittest.mock import Mock

    from data_provider.base import DataFetcherManager
    from data_provider.request_budget import ProviderRequestStopped

    fetcher = object.__new__(AkshareFetcher)
    pacing = Mock()
    monkeypatch.setattr(fetcher, "_enforce_rate_limit", pacing)
    breaker = _DummyCircuitBreaker()
    monkeypatch.setattr("data_provider.akshare_fetcher.get_realtime_circuit_breaker", lambda: breaker)
    monkeypatch.setattr("data_provider.akshare_fetcher.shared_cache_for", lambda name: None)
    monkeypatch.setattr("data_provider.request_budget.getenv",
                        lambda key: "test-operation" if key == "STOCK_DATA_SHARED_OPERATION_ID" else None)
    transport = Mock(return_value=_DummyResponse(200, _make_tencent_payload()))
    monkeypatch.setattr("data_provider.akshare_fetcher.requests.get", transport)

    with pytest.raises(ProviderRequestStopped, match="tencent_quote_protection_not_enabled") as stopped:
        fetcher.get_realtime_quote("601006", source="tencent")
    assert (stopped.value.status, stopped.value.request_count) == ("unsupported", 0)
    assert breaker.successes == breaker.failures == []
    transport.assert_not_called()
    pacing.assert_not_called()

    config = SimpleNamespace(enable_realtime_quote=True, realtime_source_priority="akshare_qq,tencent")
    monkeypatch.setattr("src.config.get_config", lambda: config)
    trace = Mock()
    monkeypatch.setattr("data_provider.base.record_provider_run", trace)
    assert DataFetcherManager(fetchers=[fetcher]).get_realtime_quote("601006") is None
    trace.assert_called_once()
    assert trace.call_args.kwargs["success"] is False
    assert trace.call_args.kwargs["error_message"] == "unsupported: tencent_quote_protection_not_enabled"
    transport.assert_not_called()
    pacing.assert_not_called()


def test_unnamed_tencent_quote_retains_legacy_transport(monkeypatch):
    from unittest.mock import Mock

    fetcher = object.__new__(AkshareFetcher)
    monkeypatch.setattr(fetcher, "_enforce_rate_limit", lambda: None)
    monkeypatch.setattr("data_provider.akshare_fetcher.get_realtime_circuit_breaker", _DummyCircuitBreaker)
    monkeypatch.setattr("data_provider.akshare_fetcher.shared_cache_for", lambda name: None)
    monkeypatch.setattr("data_provider.request_budget.getenv", lambda key: None)
    transport = Mock(return_value=_DummyResponse(200, _make_tencent_payload(timestamp="20261204150000")))
    monkeypatch.setattr("data_provider.akshare_fetcher.requests.get", transport)

    quote = fetcher.get_realtime_quote("601006", source="tencent")
    transport.assert_called_once()
    assert transport.call_args.args[0] == f"http://{TENCENT_REALTIME_ENDPOINT}=sh601006"
    assert (quote.source.value, quote.price, quote.as_of) == ("tencent", 5.19, "2026-12-04T15:00:00+08:00")


def test_named_tencent_quote_uses_guarded_operation_and_reuses_warm_cache(monkeypatch, tmp_path):
    from datetime import datetime
    from unittest.mock import Mock

    from stock_data_shared import SharedCache
    from stock_data_shared import protection, tencent_quote

    fetcher = object.__new__(AkshareFetcher)
    monkeypatch.setattr(fetcher, "_enforce_rate_limit", lambda: None)
    monkeypatch.setattr("data_provider.akshare_fetcher.get_realtime_circuit_breaker", _DummyCircuitBreaker)
    monkeypatch.setattr("data_provider.akshare_fetcher.workspace_module", lambda _: tencent_quote)
    store = SharedCache(tmp_path / "quotes.sqlite")
    entitlement = "offline-tencent"
    observed = datetime.fromisoformat("2026-12-04T16:00:00+08:00")
    monkeypatch.setattr(tencent_quote, "_now", lambda: observed)
    monkeypatch.setattr(tencent_quote, "REQUEST_INTERVAL", 0)
    monkeypatch.setattr("data_provider.akshare_fetcher.shared_cache_for", lambda _: (store, entitlement))
    payload = _make_tencent_payload(timestamp="20261204150000").removesuffix('";') + '~~~";'
    transport = Mock(return_value=SimpleNamespace(status_code=200, headers={}, content=payload.encode("gb18030")))
    monkeypatch.setattr(tencent_quote.requests, "get", transport)

    with protection.shared_operation(store, entitlement, 1, 5) as operation:
        monkeypatch.setattr("data_provider.request_budget.getenv", lambda key: operation.operation_id)
        monkeypatch.setattr(protection, "_operation_binding", lambda: (operation.operation_id, entitlement))
        cold = fetcher.get_realtime_quote("601006", source="tencent")
        hot = fetcher.get_realtime_quote("601006", source="tencent")
        assert cold.provenance["request_count"] == 1 and cold.provenance["cache_hit"] is False
        assert hot.provenance["request_count"] == 0 and hot.provenance["cache_hit"] is True
        assert hot.source is cold.source and hot.price == cold.price == 5.19
        with pytest.raises(protection.ProtectionError, match="shared_operation_budget_exhausted"):
            fetcher.get_realtime_quote("600519", source="tencent")
        assert operation.counts() == {"http": 1, "sdk_query": 0, "tcp_session": 0}
    transport.assert_called_once()
    assert transport.call_args.args[0] == f"https://{TENCENT_REALTIME_ENDPOINT}=sh601006"
