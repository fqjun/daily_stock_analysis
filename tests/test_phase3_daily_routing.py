"""Daily provider selection regressions using synthetic responses."""

from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd
import pytest
import requests

from data_provider import base, shared_workspace
from data_provider.baostock_fetcher import BaostockFetcher


@pytest.fixture(autouse=True)
def diagnostic(monkeypatch):
    mocked = Mock()
    monkeypatch.setattr(base, "record_provider_run", mocked)
    base.DataFetcherManager.reset_daily_source_health()
    yield mocked
    base.DataFetcherManager.reset_daily_source_health()


def provider(name, priority, **mock_options):
    return SimpleNamespace(name=name, priority=priority, get_daily_data=Mock(**mock_options))


def frame(code):
    return pd.DataFrame({"code": [code], "date": ["2026-11-30"], "close": [1450]})


def test_daily_primary_success_and_later_recovery_need_no_backup():
    primary = provider("EfinanceFetcher", 0, side_effect=[frame("600519"), TimeoutError(), frame("600519")])
    independent = provider("BaostockFetcher", 1, return_value=frame("600519"))
    manager = base.DataFetcherManager([primary, independent])
    assert manager.get_daily_data("600519")[1] == "EfinanceFetcher"
    independent.get_daily_data.assert_not_called()
    assert manager.get_daily_data("600519")[1] == "BaostockFetcher"
    assert manager.get_daily_data("600519")[1] == "EfinanceFetcher"
    independent.get_daily_data.assert_called_once()


@pytest.mark.parametrize(("has_row", "terminal_code", "error"), [
    pytest.param(True, "10001001", "next page failed", id="partial-cursor-failure"),
    pytest.param(False, "0", "未查询到 600519 的数据", id="empty-success"),
    pytest.param(True, "0", None, id="valid-zero-volume"),
])
def test_daily_baostock_cursor_completion(monkeypatch, diagnostic, has_row, terminal_code, error):
    cursor = SimpleNamespace(
        fields="date,open,high,low,close,volume,amount,pctChg".split(","),
        error_code="0",
        error_msg="",
        get_row_data=Mock(return_value=["2026-11-27", "1440", "1440", "1440", "1440", "0", "0", "0"]),
    )
    rows_left = iter([True] if has_row else [])

    def advance():
        if next(rows_left, False):
            return True
        cursor.error_code = terminal_code
        cursor.error_msg = "next page failed" if terminal_code != "0" else ""
        return False

    cursor.next = advance
    client = SimpleNamespace(query_history_k_data_plus=Mock(return_value=cursor))
    baostock = BaostockFetcher()
    monkeypatch.setattr(baostock, "priority", 0)
    monkeypatch.setattr(baostock, "_baostock_session", lambda: nullcontext(client))
    monkeypatch.setattr(shared_workspace, "shared_cache_for", Mock(return_value=None))
    independent = provider("EfinanceFetcher", 1, return_value=frame("600519"))
    manager = base.DataFetcherManager([baostock, independent])

    result, source = manager.get_daily_data("600519", start_date="2026-11-27", end_date="2026-11-30")

    client.query_history_k_data_plus.assert_called_once()
    assert cursor.get_row_data.call_count == int(has_row)
    if error is None:
        assert source == "BaostockFetcher"
        assert result[["close", "volume", "amount"]].iloc[0].tolist() == [1440, 0, 0]
        independent.get_daily_data.assert_not_called()
    else:
        assert source == "EfinanceFetcher"
        assert result.iloc[0]["close"] == 1450
        independent.get_daily_data.assert_called_once()
        trace = diagnostic.call_args_list[0].kwargs
        assert trace["provider"] == "BaostockFetcher" and trace["success"] is False
        assert trace["fallback_to"] == "EfinanceFetcher"
        assert error in trace["error_message"]


@pytest.mark.parametrize("status", [403, 429, 503])
def test_daily_access_hold_never_repeats_eastmoney_through_akshare(status, diagnostic):
    response = requests.Response()
    response.status_code = status
    response.headers["Retry-After"] = "120"
    primary = provider("EfinanceFetcher", 0, side_effect=requests.HTTPError(response=response))
    same_provider = provider("AkshareFetcher", 1, return_value=frame("600519"))
    independent = provider("BaostockFetcher", 2, return_value=frame("600519"))
    manager = base.DataFetcherManager([primary, same_provider, independent])
    assert manager.get_daily_data("600519")[1] == "BaostockFetcher"
    same_provider.get_daily_data.assert_not_called()
    assert diagnostic.call_args_list[0].kwargs["fallback_to"] == "BaostockFetcher"


def test_wrong_daily_stock_is_rejected_and_index_is_not_replaced_by_stock():
    wrong = provider("EfinanceFetcher", 0, return_value=frame("000001"))
    right = provider("BaostockFetcher", 1, return_value=frame("600519.SH"))
    wrong_index = provider("TencentFetcher", 2, return_value=frame("000001.SZ"))
    manager = base.DataFetcherManager([wrong, right, wrong_index])
    assert manager.get_daily_data("600519")[1] == "BaostockFetcher"
    data, source = manager.get_daily_data("000001.SH")
    assert data.empty
    assert source == ""
    wrong.get_daily_data.assert_called_once()
    right.get_daily_data.assert_called_once()
    wrong_index.get_daily_data.assert_called_once()


def test_nested_sdk_denial_in_args_and_reason_prevents_same_provider_replay():
    response = requests.Response()
    response.status_code = 429
    inner = OSError("SDK reason")
    inner.reason = requests.HTTPError(response=response)
    primary = provider("EfinanceFetcher", 0, side_effect=RuntimeError("SDK wrapper", inner))
    same_provider = provider("AkshareFetcher", 1)
    independent = provider("BaostockFetcher", 2, return_value=frame("600519"))
    manager = base.DataFetcherManager([primary, same_provider, independent])

    assert manager.get_daily_data("600519")[1] == "BaostockFetcher"
    primary.get_daily_data.assert_called_once()
    same_provider.get_daily_data.assert_not_called()


def test_expired_budget_does_not_start_daily_provider(monkeypatch):
    monkeypatch.setattr(base, "_DAILY_REQUEST_BUDGET_SECONDS", 0)
    primary = provider("EfinanceFetcher", 0, return_value=frame("600519"))
    manager = base.DataFetcherManager([primary])
    with pytest.raises(base.DataFetchError, match="总预算已用尽"):
        manager.get_daily_data("600519")
    primary.get_daily_data.assert_not_called()
