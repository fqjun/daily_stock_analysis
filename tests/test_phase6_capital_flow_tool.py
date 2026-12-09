"""Regression coverage for the agent tool with networking replaced at the HTTP boundary."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests

from data_provider import DataFetcherManager, a_stock_data_adapter
from src.agent.tools import data_tools


HISTORY = (Path(__file__).resolve().parents[2]
           / "投研会/取数/fixtures/eastmoney_phase5b/history.jsonp")


def http_response(payload=None, *, status=200, body=None, retry_after=None):
    response = requests.Response()
    response.url = a_stock_data_adapter.STOCK_FLOW_HISTORY_URL
    response.status_code = status
    response.encoding = "utf-8"
    response._content = (json.dumps(payload) if body is None else body).encode("utf-8")
    if retry_after is not None:
        response.headers["Retry-After"] = retry_after
    return response


@pytest.fixture
def run_tool(monkeypatch):
    monkeypatch.setenv("STOCK_DATA_SHARED_CAPABILITIES", "eastmoney_protection")
    config = SimpleNamespace(fundamental_fetch_timeout_seconds=4, fundamental_retry_max=1)
    manager = DataFetcherManager(fetchers=[])
    monkeypatch.setattr("src.config.get_config", lambda: config)
    monkeypatch.setattr(data_tools, "_get_fetcher_manager", lambda: manager)
    sector = Mock(return_value={"top": [], "bottom": []})
    fetch = Mock()
    monkeypatch.setattr(a_stock_data_adapter, "industry_fund_flow", sector)
    monkeypatch.setattr(a_stock_data_adapter, "em_get", fetch)
    return data_tools.get_capital_flow_tool.handler, fetch, sector


@pytest.fixture
def browser_history():
    if not HISTORY.is_file():
        pytest.skip("Phase 5B browser fixture is supplied by the parent stock workspace")
    return HISTORY.read_text(encoding="utf-8").strip()


@pytest.mark.parametrize("case", ["captured", "synthetic_zero", "synthetic_missing"])
def test_fundamental_tool_replays_phase5c_scenarios(run_tool, browser_history, case):
    tool, fetch, _ = run_tool
    body = browser_history
    if case != "captured":
        payload = json.loads(browser_history.removeprefix("phase5bFixture(").removesuffix(");"))
        rows = payload["data"]["klines"]
        last = rows[-1].split(",")
        last[1] = "0" if case == "synthetic_zero" else "-"
        if case == "synthetic_zero":
            last[4:6] = ["0", "0"]
        rows[-1] = ",".join(last)
        body = json.dumps(payload)
    fetch.return_value = http_response(body=body)

    result = tool("600519.SH")
    assert result["trade_date"] == result["as_of"] == "2026-12-04"
    assert result["as_of_precision"] == "date"
    assert result["timezone"] == "Asia/Shanghai"
    assert (result["security_code"], result["market"], result["market_code"]) == ("600519", "SH", 1)
    assert result["source"] == "eastmoney_push2his"
    assert result["source_url"] == a_stock_data_adapter.STOCK_FLOW_HISTORY_URL
    assert (result["amount_unit"], result["data_mode"]) == ("CNY", "historical")
    assert result["sector_flow_status"] == "no_data"
    assert fetch.call_count == 1
    assert fetch.call_args.kwargs["params"]["secid"] == "1.600519"
    if case == "captured":
        assert result["status"] == "partial" and result["stock_flow_status"] == "ok"
        assert result["main_net_inflow"] == 620949936
        assert result["inflow_5d"] == -260969072
        assert result["inflow_10d"] == 457142336
        assert result["inflow_20d"] == 1441349872
    elif case == "synthetic_zero":
        assert result["stock_flow_status"] == "ok" and result["main_net_inflow"] == 0
        assert result["inflow_20d"] == 1441349872 - 620949936
    else:
        assert result["status"] == result["stock_flow_status"] == "no_data"
        assert all(result[key] is None for key in ("main_net_inflow", "inflow_5d", "inflow_10d", "inflow_20d"))
    expected = "missing_value" if case == "synthetic_missing" else "complete"
    assert result["window_status"] == dict.fromkeys(("1d", "5d", "10d", "20d"), expected)


@pytest.mark.parametrize("change, reason", [("gap", "missing_trading_session"), ("short", "insufficient_rows")])
def test_history_window_requires_dates_not_just_row_count(run_tool, browser_history, change, reason):
    tool, fetch, sector = run_tool
    payload = json.loads(browser_history.removeprefix("phase5bFixture(").removesuffix(");"))
    rows = payload["data"]["klines"]
    if change == "gap":
        rows = [row for row in rows if not row.startswith("2026-11-26,")]
        assert len(rows) > 20
    else:
        rows = rows[-7:]
    payload["data"]["klines"] = rows
    fetch.return_value = http_response(payload)
    sector.return_value = {"top": [{"name": "白酒", "net_inflow": 1}], "bottom": []}

    result = tool("600519")
    assert result["status"] == result["stock_flow_status"] == "partial"
    assert result["sector_flow_status"] == "ok"
    assert result["inflow_5d"] == -260969072
    assert result["inflow_10d"] is None and result["inflow_20d"] is None
    assert result["window_status"]["20d"] == reason


@pytest.mark.parametrize("payload", [{"rc": 0, "data": None}, {"rc": 0, "data": {"klines": []}}])
def test_supported_stock_with_empty_response_is_not_unsupported(run_tool, payload):
    tool, fetch, _ = run_tool
    fetch.return_value = http_response(payload)
    result = tool("000001.SZ")
    assert result["status"] == result["stock_flow_status"] == "no_data"
    assert result["trade_date"] is None and result["inflow_20d"] is None
    assert fetch.call_args.kwargs["params"]["secid"] == "0.000001"


@pytest.mark.parametrize("ticker", ["510300.SH", "000001.SH", "399001", "HK00700", "113001"])
def test_unsupported_security_sends_no_requests(run_tool, ticker):
    tool, fetch, sector = run_tool
    result = tool(ticker)
    assert result["status"] == result["stock_flow_status"] == "not_supported"
    fetch.assert_not_called()
    sector.assert_not_called()


def test_explicit_mismatched_market_is_not_silently_rerouted(run_tool):
    tool, fetch, _ = run_tool
    result = tool("600519.SZ")
    assert result["status"] == "failed"
    assert result["market"] is None and result["main_net_inflow"] is None
    fetch.assert_not_called()


class CoolingSkip(RuntimeError):
    status = "cooldown"


@pytest.mark.parametrize("scenario, expected, skip_sector", [
    ("disconnect", "network_error", False),
    ("business", "business_error", False),
    ("bad_json", "parse_error", False),
    ("wrong_security", "parse_error", False),
    ("cooling", "cooldown", True),
    ("budget", "budget_exhausted", True),
    ("429", "restricted", True),
    ("403", "restricted", True),
    ("401", "restricted", True),
    ("503_retry_after", "restricted", True),
    ("502", "http_error", False),
])
def test_failures_propagate_and_candidate_routes_stay_disabled(run_tool, scenario, expected, skip_sector):
    tool, fetch, sector = run_tool
    if scenario == "disconnect":
        fetch.side_effect = requests.ConnectionError("offline test disconnect")
    elif scenario == "business":
        fetch.return_value = http_response({"rc": 100, "data": None})
    elif scenario == "bad_json":
        fetch.return_value = http_response(body="<html>sample error</html>")
    elif scenario == "wrong_security":
        fetch.return_value = http_response({"rc": 0, "data": {"code": "000001", "market": 0, "klines": []}})
    elif scenario == "cooling":
        fetch.side_effect = CoolingSkip("simulated cooldown skip")
    elif scenario == "budget":
        fetch.side_effect = TimeoutError("provider request budget expired")
    elif scenario == "503_retry_after":
        fetch.return_value = http_response(status=503, retry_after="60")
    else:
        fetch.return_value = http_response(status=int(scenario))

    result = tool("600519")
    assert result["status"] == "failed"
    assert result["stock_flow_status"] == expected
    assert result["stock_flow_diagnostics"]["error_kind"] == expected
    assert result["inflow_20d"] is None and result["errors"]
    assert [call.args[0] for call in fetch.call_args_list] == [
        "https://push2his.eastmoney.com/api/qt/stock/fflow/daykline/get",
    ]
    assert sector.call_count == int(not skip_sector)
    if scenario == "cooling":
        assert result["stock_flow_diagnostics"]["request_count"] == 0
    if expected == "restricted":
        assert result["stock_flow_diagnostics"]["http_status"] == int(scenario[:3])


def test_stale_input_preserves_historical_date_and_zero(run_tool, monkeypatch):
    tool, fetch, sector = run_tool
    day = "2026-12-04"
    monkeypatch.setattr(a_stock_data_adapter, "get_fund_flow", lambda _: {
        "status": "stale", "data": [{"date": day, "main_net": 0}],
        "metadata": {"trade_date": day, "as_of": day, "data_mode": "historical"},
    })
    sector.return_value = {"top": [{"name": "白酒", "net_inflow": 1}], "bottom": []}
    result = tool("600519")
    assert result["status"] == "partial" and result["stock_flow_status"] == "stale"
    assert result["trade_date"] == day and result["main_net_inflow"] == 0
    assert result["inflow_20d"] is None
    fetch.assert_not_called()


def test_stale_input_with_explicit_restriction_never_starts_sector_query(run_tool, monkeypatch):
    tool, fetch, sector = run_tool
    day = "2026-12-04"
    monkeypatch.setattr(a_stock_data_adapter, "get_fund_flow", lambda _: {
        "status": "stale", "error_kind": "restricted", "http_status": 429, "error": "HTTP 429",
        "data": [{"date": day, "main_net": 0}], "metadata": {"trade_date": day, "data_mode": "historical"},
    })
    result = tool("600519")
    assert result["status"] == "partial" and result["stock_flow_status"] == "stale"
    assert result["trade_date"] == day and result["main_net_inflow"] == 0
    assert result["stock_flow_diagnostics"] == {"error_kind": "restricted", "http_status": 429}
    fetch.assert_not_called()
    sector.assert_not_called()


def test_missing_calendar_preserves_last_day_but_withholds_windows(run_tool, browser_history, monkeypatch):
    tool, fetch, _ = run_tool
    fetch.return_value = http_response(body=browser_history)
    monkeypatch.setattr("src.core.trading_calendar._XCALS_AVAILABLE", False)
    result = tool("600519")
    assert result["main_net_inflow"] == 620949936
    assert result["inflow_5d"] is None and result["inflow_20d"] is None
    assert result["stock_flow_status"] == "partial"
    assert result["window_status"]["20d"] == "calendar_unverified"
