"""Daily provider selection regressions using synthetic responses."""

from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd
import pytest
import requests

from data_provider import base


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
