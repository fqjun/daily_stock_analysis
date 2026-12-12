"""Replay official responses through the DSA tool selected by the agent."""

import json

import pytest
import requests

from data_provider.base import DataFetcherManager
from data_provider.shared_workspace import workspace_root
from src.agent.data_evidence import collect_market_data_evidence
from src.agent.tools import data_tools


_DAY = "2026-12-03"
_FIXTURES = workspace_root() / "market-indicators" / "fixtures"


def _response(body=b"", status=200):
    response = requests.Response()
    response.status_code = status
    response._content = body
    response._content_consumed = True
    return response


@pytest.fixture
def upstream(monkeypatch, tmp_path):
    manager = DataFetcherManager()
    monkeypatch.setattr(data_tools, "_get_fetcher_manager", lambda: manager)
    monkeypatch.setattr(manager, "_run_with_retry", lambda *args: pytest.fail("unexpected legacy fallback"))
    monkeypatch.setenv("STOCK_DATA_SHARED_CAPABILITIES", "sse_margin,szse_margin")
    monkeypatch.setenv("STOCK_DATA_SHARED_DB", str(tmp_path / "shared.sqlite"))
    monkeypatch.setenv("STOCK_DATA_SHARED_ENTITLEMENT", "public_research_fixture")

    def setup(*responses):
        calls = []
        replies = iter(responses)

        def send(url, **kwargs):
            calls.append((url, kwargs))
            assert kwargs["verify"] and not kwargs["allow_redirects"]
            return next(replies)

        monkeypatch.setattr(requests, "get", send)
        return calls

    return setup


def test_shanghai_preserves_null_vs_zero_and_dated_evidence(upstream):
    sample = (_FIXTURES / f"sse-margin-600519-{_DAY}.json").read_bytes()
    with_zero = json.loads(sample)
    with_zero["result"][0]["rqmcl"] = 0
    calls = upstream(_response(json.dumps(with_zero).encode()))
    tool = data_tools.get_margin_data_tool
    result = tool.handler(stock_code="600519.SH", trade_date=_DAY)
    assert result["status"] == "partial"
    assert result["source"] == "sse.cn" and result["market"] == "SH"
    assert result["trade_date"] == _DAY and result["mode"] == "historical"
    assert result["rzye"] == 14696809923 and result["rqyl"] == 234950
    assert result["rqmcl"] == 0 and result["rqye"] is None and result["rzrqye"] is None
    assert result["request_count"] == len(calls) == 1
    assert result["units"]["amount"] == "CNY"
    [evidence] = collect_market_data_evidence(
        [{"role": "tool", "name": "get_margin_data", "content": json.dumps(result)}]
    )
    assert evidence["data_time"] == evidence["requested_date"] == _DAY
    assert evidence["source"] == "sse.cn" and evidence["amount_unit"] == "CNY"


def test_shenzhen_real_etf_replay(upstream):
    calls = upstream(_response((_FIXTURES / f"szse-margin-{_DAY}-preview.json").read_bytes()),
                     _response((_FIXTURES / f"szse-margin-{_DAY}.xlsx").read_bytes()))
    result = data_tools.get_margin_data_tool.handler("159915.SZ", _DAY)
    assert (result["status"], result["security_type"], result["market"]) == ("ok", "etf", "SZ")
    assert (result["rzrqye"], result["rqmcl"]) == (5325583403, 660300)
    assert result["rzche"] is None
    assert result["trade_date"] == _DAY and result["request_count"] == len(calls) == 2
    assert result["source_chain"][0]["provider"] == "szse.cn"


def test_restriction_blocks_next_request(upstream):
    calls = upstream(_response(status=429))
    first = data_tools.get_margin_data_tool.handler("600519.SH", _DAY)
    second = data_tools.get_margin_data_tool.handler("600519.SH", _DAY)
    assert first["status"] == "restricted" and first["request_count"] == 1 and first["http_status"] == 429
    assert second["status"] == "cooldown" and second["request_count"] == 0
    assert len(calls) == 1 and "trade_date" not in second


def test_unpublished_retains_requested_date_only(upstream):
    body = {"result": [], "pageHelp": {"total": 0}}
    calls = upstream(_response(json.dumps(body).encode()))
    result = data_tools.get_margin_data_tool.handler("600519.SH", _DAY)
    assert result["status"] == "no_data" and result["request_count"] == len(calls) == 1
    assert result["requested_date"] == _DAY and "trade_date" not in result
    [evidence] = collect_market_data_evidence(
        [{"role": "tool", "name": "get_margin_data", "content": json.dumps(result)}]
    )
    assert "data_time" not in evidence and evidence["requested_date"] == _DAY


@pytest.mark.parametrize(("symbol", "day", "status"), [
    ("000001.SH", _DAY, "not_supported"),
    ("920982.BJ", _DAY, "not_supported"),
    ("000001", _DAY, "not_supported"),
    ("600519.SH", "20261203", "error"),
])
def test_bad_scope_sends_nothing(upstream, symbol, day, status):
    calls = upstream()
    result = data_tools.get_margin_data_tool.handler(symbol, day)
    assert result["status"] == status and result["request_count"] == 0
    assert calls == []


def test_disabled_route_sends_nothing(upstream, monkeypatch):
    calls = upstream()
    monkeypatch.delenv("STOCK_DATA_SHARED_CAPABILITIES")
    result = data_tools.get_margin_data_tool.handler("600519.SH", _DAY)
    assert result["status"] == "not_enabled" and result["request_count"] == 0
    assert calls == []
