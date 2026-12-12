"""Offline regression tests for the data-provider page and operation budgets."""

import json
import sys
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pandas as pd
import pytest
import requests

from data_provider import a_stock_data_adapter, akshare_fetcher, efinance_fetcher
from data_provider.base import DataFetcherManager, DataFetchError
from data_provider.realtime_types import RealtimeSource, UnifiedRealtimeQuote
from data_provider.request_budget import ProviderRequestStopped, RequestBudget, http_restricted


_FIELDS = {"f12": "代码", "f14": "名称", "f13": "市场编号", "f3": "涨跌幅"}
_MARKETS = {"stock": "mock stock", "ETF": "mock ETF"}


def _response(total=5, rows=None, status=200):
    response = requests.Response()
    response.url = "https://push2.eastmoney.com/api/qt/clist/get"
    response.status_code = status
    response._content = json.dumps({"rc": 0, "data": {"total": total, "diff": rows}}).encode()
    return response


def _row(number):
    return {"f12": f"{number:06}", "f13": 1, "f14": "标的", "f3": number}


def _fetch(session):
    return efinance_fetcher._read_market_quote_pages(session, _FIELDS, "mock", {})


def test_page_one_is_reused_with_server_page_cap_and_partial_final_page():
    session = Mock()
    # Requested 200, provider limits the first page to two. Support both
    # dictionary and array diff shapes and preserve all five rows.
    session.get.side_effect = [
        _response(rows={"0": _row(1), "1": _row(2)}),
        _response(rows=[_row(3), _row(4)]),
        _response(rows=[_row(5)]),
    ]
    assert _fetch(session) == [_row(i) for i in range(1, 6)]
    calls = [call.kwargs for call in session.get.call_args_list]
    assert [(call["params"]["pn"], call["params"]["pz"]) for call in calls] == [
        (1, 200), (2, 2), (3, 2),
    ]
    assert all(call["verify"] is True and not call["allow_redirects"] for call in calls)


def test_short_single_page_and_confirmed_empty_need_one_request():
    session = Mock()
    session.get.return_value = _response(total=1, rows=[_row(1)])
    assert _fetch(session) == [_row(1)]
    assert session.get.call_count == 1
    session.reset_mock()
    session.get.return_value = _response(total=0, rows=None)
    assert _fetch(session) == []
    assert session.get.call_count == 1


@pytest.mark.parametrize("later_rows", [[_row(1), _row(3)], [_row(3)]])
def test_incomplete_or_duplicate_pages_are_not_exposed_as_full_snapshot(later_rows):
    session = Mock()
    session.get.side_effect = [
        _response(total=4, rows=[_row(1), _row(2)]),
        _response(total=4, rows=later_rows),
    ]
    with pytest.raises(DataFetchError):
        _fetch(session)
    assert session.get.call_count == 2


def test_app_adapter_keeps_market_filter_and_quote_shape():
    session = Mock()
    session.get.return_value = _response(total=2, rows=[_row(1), _row(2)])
    config = SimpleNamespace(
        EASTMONEY_QUOTE_FIELDS=_FIELDS, EASTMONEY_REQUEST_HEADERS={}, FS_DICT=_MARKETS,
        MARKET_NUMBER_DICT={"1": "沪A"},
    )
    package_modules = {
        "efinance": SimpleNamespace(),
        "efinance.common": SimpleNamespace(),
        "efinance.common.config": config,
        "efinance.utils": SimpleNamespace(to_numeric=lambda fn: fn),
    }
    with patch.dict(sys.modules, package_modules), patch.object(
        efinance_fetcher.requests, "Session"
    ) as session_factory:
        session_factory.return_value.__enter__.return_value = session
        quotes = efinance_fetcher._get_market_quotes(["ETF"])
    assert quotes["股票代码"].tolist() == ["000002", "000001"]
    assert quotes["股票名称"].tolist() == ["标的", "标的"]
    assert quotes["行情ID"].tolist() == ["1.000002", "1.000001"]
    assert quotes["市场类型"].tolist() == ["沪A", "沪A"]
    assert session.get.call_args.kwargs["params"]["fs"] == "mock ETF"


@pytest.mark.parametrize("status", [403, 429])
def test_rejection_stops_page_loop_and_outer_retry_even_with_three_attempts(status):
    session = Mock()
    session.get.side_effect = [
        _response(total=3, rows=[_row(1)]),
        _response(status=status),
    ]
    manager = DataFetcherManager([SimpleNamespace(name="stub", priority=0)])
    with patch.object(manager, "_get_fundamental_config", return_value=SimpleNamespace(fundamental_retry_max=3)):
        result, error, _ = manager._run_with_retry(lambda: _fetch(session), 2.0, "clist")
    assert result is None
    assert str(status) in error
    assert session.get.call_count == 2


@pytest.fixture
def managed_eastmoney(tmp_path, monkeypatch):
    from stock_data_shared import eastmoney
    from stock_data_shared.config import configured_cache

    monkeypatch.setenv("STOCK_DATA_SHARED_CAPABILITIES", "eastmoney_protection")
    monkeypatch.setenv("STOCK_DATA_SHARED_DB", str(tmp_path / "shared.sqlite"))
    monkeypatch.setenv("STOCK_DATA_SHARED_ENTITLEMENT", "offline-case")
    monkeypatch.setattr(eastmoney, "LEGACY_FILE", tmp_path / "legacy.json")
    return configured_cache("eastmoney_protection")


def test_managed_market_denial_stops_other_exchange_wrappers_and_direct_reads(managed_eastmoney, monkeypatch):
    from stock_data_shared.protection import operation_budget

    page_session = Mock()
    rejection = _response(status=451)
    page_session.get.side_effect = [_response(total=2, rows=[_row(1)]), rejection]
    with operation_budget(4, 6) as budget, pytest.raises(requests.HTTPError) as failure:
        efinance_fetcher._read_market_quote_pages(page_session, _FIELDS, "mock", {},
                                                 coordinated=managed_eastmoney)
    assert http_restricted(failure.value)
    assert budget.counts == {"http": 2, "sdk_query": 0, "tcp_session": 0}
    assert page_session.get.call_count == 2
    assert all(c.kwargs["verify"] and c.kwargs["allow_redirects"] is False
               for c in page_session.get.call_args_list)

    stock, etf, history, direct = Mock(), Mock(), Mock(), Mock()
    monkeypatch.setitem(sys.modules, "akshare", SimpleNamespace(
        stock_zh_a_spot_em=stock, fund_etf_spot_em=etf, stock_zh_a_hist_em=history))
    monkeypatch.setattr(akshare_fetcher, "_realtime_cache", {"data": None, "timestamp": 0, "ttl": 600})
    monkeypatch.setattr(akshare_fetcher, "_etf_realtime_cache", {"data": None, "timestamp": 0, "ttl": 600})
    circuit = Mock()
    monkeypatch.setattr(akshare_fetcher, "get_realtime_circuit_breaker", lambda: circuit)
    monkeypatch.setattr(a_stock_data_adapter, "EM_SESSION", direct)
    monkeypatch.setattr(a_stock_data_adapter, "_em_last_call", [0.0])
    ak = akshare_fetcher.AkshareFetcher(sleep_min=0, sleep_max=0)
    for read in (
        lambda: ak._get_stock_realtime_quote_em("600519"),
        lambda: ak._get_etf_realtime_quote("510300"),
        lambda: ak._fetch_stock_data_em("600519", "2026-11-30", "2026-11-30"),
        lambda: a_stock_data_adapter.em_get(a_stock_data_adapter.DATACENTER_URL),
    ):
        with pytest.raises(ProviderRequestStopped) as skipped:
            read()
        assert skipped.value.status == "cooldown" and skipped.value.request_count == 0
        assert skipped.value.scope == "provider"
    for transport in (stock, etf, history, direct.get, circuit.record_failure):
        transport.assert_not_called()



def test_managed_akshare_pagination_does_not_start_unobservable_sdk(managed_eastmoney, monkeypatch):
    from data_provider.eastmoney_requests import protected_paged_sdk_call
    from stock_data_shared.protection import operation_budget

    retries_inside_sdk = Mock()
    with operation_budget(5, 5) as budget, pytest.raises(ProviderRequestStopped) as skipped:
        protected_paged_sdk_call(retries_inside_sdk, akshare_fetcher._AKSHARE_STOCK_CLIST)
    retries_inside_sdk.assert_not_called()
    assert (skipped.value.status, skipped.value.reason, skipped.value.request_count) == (
        "unsupported", "sdk_pagination_unbounded", 0,
    )
    assert budget.counts == {"http": 0, "sdk_query": 0, "tcp_session": 0}

    monkeypatch.delenv("STOCK_DATA_SHARED_CAPABILITIES")
    assert protected_paged_sdk_call(retries_inside_sdk, akshare_fetcher._AKSHARE_STOCK_CLIST) is retries_inside_sdk.return_value
    retries_inside_sdk.assert_called_once_with()


def test_managed_board_sdk_is_skipped_and_sina_industry_remains_available(managed_eastmoney, monkeypatch):
    industry, concept = Mock(), Mock()
    sina = Mock(return_value=pd.DataFrame({"\u677f\u5757": ["Bank", "Other"], "\u6da8\u8dcc\u5e45": [2, -1]}))
    monkeypatch.setitem(sys.modules, "akshare", SimpleNamespace(
        stock_board_industry_name_em=industry, stock_board_concept_name_em=concept, stock_sector_spot=sina,
    ))
    fetcher = akshare_fetcher.AkshareFetcher(sleep_min=0, sleep_max=0)
    top, bottom = fetcher.get_sector_rankings(1)
    assert (top[0]["name"], bottom[0]["name"]) == ("Bank", "Other")
    with pytest.raises(ProviderRequestStopped, match="sdk_pagination_unbounded"):
        fetcher.get_concept_rankings(1)
    industry.assert_not_called()
    concept.assert_not_called()
    sina.assert_called_once()


def test_managed_clist_honors_parent_request_count_in_background_worker(managed_eastmoney, monkeypatch):
    from stock_data_shared.protection import operation_budget

    page_session = Mock()
    page_session.get.return_value = _response(total=2, rows=[_row(1)])
    config = SimpleNamespace(EASTMONEY_QUOTE_FIELDS=_FIELDS, EASTMONEY_REQUEST_HEADERS={}, FS_DICT=_MARKETS,
                             MARKET_NUMBER_DICT={"1": "沪A"})
    for name, module in {
        "efinance": SimpleNamespace(), "efinance.common": SimpleNamespace(),
        "efinance.common.config": config, "efinance.utils": SimpleNamespace(to_numeric=lambda f: f),
    }.items():
        monkeypatch.setitem(sys.modules, name, module)
    factory = Mock()
    factory.return_value.__enter__ = Mock(return_value=page_session)
    factory.return_value.__exit__ = Mock(return_value=False)
    monkeypatch.setattr(efinance_fetcher.requests, "Session", factory)

    with operation_budget(1, 5) as budget, pytest.raises(ProviderRequestStopped, match="request_budget_exhausted"):
        efinance_fetcher._ef_call_with_timeout(efinance_fetcher._get_market_quotes, timeout=4)
    assert budget.counts == {"http": 1, "sdk_query": 0, "tcp_session": 0}
    assert page_session.get.call_count == 1


def test_managed_paths_do_not_activate_or_call_legacy_patch(managed_eastmoney, monkeypatch):
    from data_provider import eastmoney_requests

    config = SimpleNamespace(enable_eastmoney_patch=True)
    for adapter in (efinance_fetcher, akshare_fetcher):
        install = Mock()
        monkeypatch.setattr(adapter, "get_config", lambda: config)
        monkeypatch.setattr(adapter, "eastmoney_patch", install)
        cls = adapter.EfinanceFetcher if adapter is efinance_fetcher else adapter.AkshareFetcher
        cls(sleep_min=0, sleep_max=0)
        install.assert_not_called()

    monkeypatch.setattr(eastmoney_requests, "eastmoney_patch_active", lambda: True)
    sender = Mock()
    with pytest.raises(ProviderRequestStopped, match="incompatible_legacy_request_patch"):
        eastmoney_requests.protected_request(sender, _response().url, managed_eastmoney)
    with pytest.raises(ProviderRequestStopped, match="incompatible_legacy_request_patch"):
        eastmoney_requests.protected_sdk_call(sender, _response().url)
    sender.assert_not_called()


@pytest.mark.parametrize("security", ["600519", "510300"])
def test_managed_efinance_history_skips_sdk_with_disabled_tls_verification(managed_eastmoney, monkeypatch, security):
    source = efinance_fetcher.EfinanceFetcher(sleep_min=0, sleep_max=0)
    history = Mock()
    monkeypatch.setitem(sys.modules, "efinance", SimpleNamespace(stock=SimpleNamespace(get_quote_history=history)))
    with pytest.raises(ProviderRequestStopped, match="sdk_tls_verification_disabled") as exc:
        source._fetch_raw_data(security, "2026-11-30", "2026-11-30")
    assert exc.value.request_count == 0 and not http_restricted(exc.value)
    history.assert_not_called()


def test_managed_history_tls_skip_preserves_independent_manager_fallback(managed_eastmoney, monkeypatch):
    ef = efinance_fetcher.EfinanceFetcher(sleep_min=0, sleep_max=0)
    original = Mock()
    monkeypatch.setitem(sys.modules, "efinance", SimpleNamespace(stock=SimpleNamespace(get_quote_history=original)))
    data = pd.DataFrame({"date": ["2026-11-30"], "close": [1450]})
    independent = SimpleNamespace(name="BaostockFetcher", priority=2, get_daily_data=Mock(return_value=data))
    manager = DataFetcherManager([ef, independent])
    actual, source = manager.get_daily_data("600519", "2026-11-30", "2026-11-30")
    assert source == "BaostockFetcher"
    pd.testing.assert_frame_equal(actual, data)
    original.assert_not_called()
    independent.get_daily_data.assert_called_once()


def test_transient_errors_have_a_finite_manager_attempt_budget():
    manager = DataFetcherManager([SimpleNamespace(name="stub", priority=0)])
    task = Mock(side_effect=requests.ConnectionError("test disconnect"))
    with patch.object(manager, "_get_fundamental_config", return_value=SimpleNamespace(fundamental_retry_max=3)):
        result, error, _ = manager._run_with_retry(task, 2.0, "transport")
    assert result is None and error == "test disconnect"
    assert task.call_count == 3


@pytest.mark.parametrize(
    ("entry", "api", "cache", "code"),
    [
        ("_get_stock_realtime_quote_em", "stock_zh_a_spot_em", "_realtime_cache", "600519"),
        ("_get_etf_realtime_quote", "fund_etf_spot_em", "_etf_realtime_cache", "510300"),
    ],
)
def test_akshare_explicit_rejection_does_not_repeat_whole_market(entry, api, cache, code):
    fetcher = akshare_fetcher.AkshareFetcher(sleep_min=0, sleep_max=0)
    rejected = Mock(side_effect=requests.HTTPError(response=_response(status=429)))
    with patch.dict(sys.modules, {"akshare": SimpleNamespace(**{api: rejected})}), patch.object(
        akshare_fetcher, cache, {"data": None, "timestamp": 0, "ttl": 600}
    ), patch.object(akshare_fetcher, "get_realtime_circuit_breaker"):
        with pytest.raises(requests.HTTPError):
            getattr(fetcher, entry)(code)
    assert rejected.call_count == 1


def test_realtime_denial_skips_other_eastmoney_adapter_and_keeps_independent_sina():
    quote = UnifiedRealtimeQuote(code="600519", price=1450, source=RealtimeSource.AKSHARE_SINA)
    ef = SimpleNamespace(
        name="EfinanceFetcher", priority=0,
        get_realtime_quote=Mock(side_effect=requests.HTTPError(response=_response(status=403))),
    )
    ak = SimpleNamespace(name="AkshareFetcher", priority=1, get_realtime_quote=Mock(return_value=quote))
    manager = DataFetcherManager([ef, ak])
    config = SimpleNamespace(enable_realtime_quote=True, realtime_source_priority="efinance,akshare_em,akshare_sina")
    with patch("src.config.get_config", return_value=config):
        assert manager.get_realtime_quote("600519") is quote
    ef.get_realtime_quote.assert_called_once_with("600519")
    ak.get_realtime_quote.assert_called_once_with("600519", source="sina")


def test_daily_denial_skips_second_eastmoney_adapter_but_keeps_independent_source():
    frame = pd.DataFrame({"date": ["2026-11-30"], "close": [1450]})
    ef = SimpleNamespace(name="EfinanceFetcher", priority=0, get_daily_data=Mock(
        side_effect=requests.HTTPError(response=_response(status=429))
    ))
    ak = SimpleNamespace(name="AkshareFetcher", priority=1, get_daily_data=Mock())
    independent = SimpleNamespace(name="BaostockFetcher", priority=2, get_daily_data=Mock(return_value=frame))
    manager = DataFetcherManager([ef, ak, independent])
    data, source = manager.get_daily_data("600519", "2026-11-30", "2026-11-30")
    pd.testing.assert_frame_equal(data, frame)
    assert source == "BaostockFetcher"
    ef.get_daily_data.assert_called_once()
    ak.get_daily_data.assert_not_called()
    independent.get_daily_data.assert_called_once()


def test_board_denial_skips_the_direct_eastmoney_fallback():
    ef = SimpleNamespace(name="EfinanceFetcher", priority=0, get_belong_board=Mock(
        side_effect=requests.HTTPError(response=_response(status=403))
    ))
    manager = DataFetcherManager([ef])
    with patch.object(a_stock_data_adapter, "get_concept_blocks") as duplicate:
        assert manager.get_belong_boards("600519") == []
    ef.get_belong_board.assert_called_once_with("600519")
    duplicate.assert_not_called()


def test_parent_timeout_allows_in_flight_page_to_finish_without_starting_page_two():
    release = Event()
    completed = Event()
    session = Mock()

    def held_page(*args, **kwargs):
        assert release.wait(3)
        return _response(total=2, rows=[_row(1)])

    def paginate():
        try:
            return _fetch(session)
        finally:
            completed.set()

    session.get.side_effect = held_page
    manager = DataFetcherManager([SimpleNamespace(name="stub", priority=0)])
    try:
        result, error, _ = manager._run_with_timeout(
            lambda: efinance_fetcher._ef_call_with_timeout(paginate, timeout=2.0),
            0.2, "paging",
        )
        assert result is None and "timeout" in error
    finally:
        release.set()
        assert completed.wait(2)
    assert session.get.call_count == 1
    assert max(session.get.call_args.kwargs["timeout"]) <= 0.2001


def test_direct_adapter_does_not_use_session_after_budget_cancellation():
    budget = RequestBudget(2.0)

    def request_twice():
        a_stock_data_adapter.em_get("https://data.eastmoney.com/first")
        budget.cancelled.set()
        a_stock_data_adapter.em_get("https://data.eastmoney.com/second")

    with patch.object(a_stock_data_adapter, "EM_MIN_INTERVAL", 0), patch.object(
        a_stock_data_adapter.EM_SESSION, "get", return_value=object()
    ) as get:
        with pytest.raises(TimeoutError, match="budget expired"):
            budget.run(request_twice)
    assert get.call_count == 1
    assert 0 < get.call_args.kwargs["timeout"] <= 2



def test_named_operation_without_eastmoney_guard_blocks_direct_page_and_sdk(monkeypatch):
    from data_provider.eastmoney_requests import protected_sdk_call

    monkeypatch.setenv("STOCK_DATA_SHARED_OPERATION_ID", "0" * 32)
    monkeypatch.delenv("STOCK_DATA_SHARED_CAPABILITIES", raising=False)
    sdk, direct, page = Mock(), Mock(), Mock()
    monkeypatch.setattr(a_stock_data_adapter, "EM_SESSION", direct)
    for route in (
        lambda: protected_sdk_call(sdk, akshare_fetcher._AKSHARE_STOCK_CLIST),
        lambda: a_stock_data_adapter.em_get(a_stock_data_adapter.DATACENTER_URL),
        lambda: _fetch(page),
        efinance_fetcher._get_market_quotes,
    ):
        with pytest.raises(ProviderRequestStopped, match="eastmoney_protection_not_enabled") as rejected:
            route()
        assert rejected.value.request_count == 0
    for call in (sdk, direct.get, page.get):
        call.assert_not_called()


def test_named_market_review_skips_sdk_fallbacks_and_keeps_safe_page(managed_eastmoney, monkeypatch):
    from stock_data_shared.protection import shared_operation

    page = Mock()
    rejection = _response(status=429)
    page.get.side_effect = [_response(total=1, rows=[_row(1)]), rejection]
    market_review = Mock(side_effect=AssertionError("unbudgeted TickFlow request"))
    financed = SimpleNamespace(name="EfinanceFetcher", priority=3,
        get_main_indices=Mock(return_value=[{"code": "sh000001"}]),
        get_market_stats=lambda: {"up_count": len(efinance_fetcher._read_market_quote_pages(
            page, _FIELDS, "mock", {}, coordinated=managed_eastmoney))})
    # An independent SDK can be part of an ordinary market run. In a named
    # operation the number of upstream page sends must be accounted for.
    ak_sdk = Mock(side_effect=AssertionError("unbudgeted market SDK"))
    other = SimpleNamespace(name="AkshareFetcher", priority=1, get_market_stats=ak_sdk, get_main_indices=ak_sdk)
    manager = DataFetcherManager(fetchers=[other, financed])
    monkeypatch.setattr(manager, "_get_tickflow_fetcher", market_review)
    ak = akshare_fetcher.AkshareFetcher(sleep_min=0, sleep_max=0)
    store, entitlement = managed_eastmoney
    with shared_operation(store, entitlement, 2, 10) as operation:
        for key, value in operation.child_environment({}).items():
            monkeypatch.setenv(key, value)
        with pytest.raises(ProviderRequestStopped, match="akshare_market_stats_sdk_transport_unobserved"):
            ak.get_market_stats()
        with pytest.raises(ProviderRequestStopped, match="akshare_index_sdk_transport_unobserved"):
            ak.get_main_indices()
        assert manager.get_main_indices("us") == []
        assert manager.get_main_indices("cn") == [{"code": "sh000001"}]
        assert manager.get_market_stats() == {"up_count": 1}
        assert manager.get_market_stats() == {}
        assert operation.counts() == {"http": 2, "sdk_query": 0, "tcp_session": 0}
        assert manager.get_market_stats() == {}
        monkeypatch.delenv("STOCK_DATA_SHARED_CAPABILITIES")
        assert manager.get_market_stats() == {} and manager.get_main_indices("cn") == []
    assert page.get.call_count == 2
    market_review.assert_not_called()
    ak_sdk.assert_not_called()
    financed.get_main_indices.assert_called_once_with(region="cn")
