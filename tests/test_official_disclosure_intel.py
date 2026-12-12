"""Official public disclosures in the existing DSA report entry points."""

import importlib.util
import json
import sys
from datetime import date, datetime
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch

import pytest
import requests

from data_provider import official_disclosures as official
from src.agent.tools import search_tools
from src.search_service import SearchService


SSE_PATH = "/disclosure/listedinfo/announcement/c/new/2026-11-28/600519_20261128_3ZUX.pdf"
SSE_ROW = {"SECURITY_CODE": "600519", "TITLE": "贵州茅台2026年中期利润分配方案公告",
           "SSEDATE": "2026-11-28", "URL": SSE_PATH}
# Public metadata retained from the live 000001.SZ response on 2026-12-06.
SZSE_ROW = {
    "secCode": ["000001"], "channelCode": None,
    "title": "平安银行：关于2026年二级资本债券（债券通）发行完毕的公告",
    "publishTime": "2026-11-18 00:00:00",
    "attachPath": "/disc/disk03/finalpage/2026-11-18/2e88fc97-97d0-4202-929a-1d9ab42482ac.PDF",
    "attachFormat": "PDF",
}
PBOC_BODY = b'''<rss version="2.0"><channel><item><title>Official release...</title>
<link>www.pbc.gov.cn/goutongjiaoliu/113456/113469/2026120515584864543/index.html</link>
<pubDate>4 Dec 2026 16:00:00 GMT</pubDate></item></channel></rss>'''


def sse_body(*rows, issuer="600519"):
    return json.dumps({"productId": issuer, "pageHelp": {"total": len(rows), "data": rows}}).encode()


def szse_body(*rows):
    return json.dumps({"announceCount": len(rows), "data": rows}).encode()


def test_sse_json_and_known_jsonp():
    body = sse_body(SSE_ROW)
    rows = official.parse_sse(body, "600519")
    assert rows == official.parse_sse(b"issuerDisclosure(" + body + b");", "600519")
    assert rows == [official.Disclosure(SSE_ROW["TITLE"], "https://static.sse.com.cn" + SSE_PATH,
                                       date(2026, 11, 28))]
    assert official.parse_sse(sse_body(), "600519") == []


@pytest.mark.parametrize("body", [
    sse_body(SSE_ROW, issuer="601068"), sse_body(dict(SSE_ROW, SECURITY_CODE="601068")),
    sse_body(dict(SSE_ROW, URL="//other.example/item.pdf")), b"anotherCallback({});",
    b'{"productId":"600519","pageHelp":{"total":6,"data":[]}}',
])
def test_sse_rejects_missing_or_wrong_identity_or_payload(body):
    with pytest.raises(official.DisclosureError) as error:
        official.parse_sse(body, "600519")
    assert error.value.status == "parse_error"


@pytest.mark.parametrize("row", [
    dict(SZSE_ROW, secCode=["000002"]),
    dict(SZSE_ROW, secCode=[]),
    dict(SZSE_ROW, secCode=["000001", "000002"]),
    dict(SZSE_ROW, attachPath="//external.example/not-an-exchange.pdf"),
    dict(SZSE_ROW, publishTime=""),
    dict(SZSE_ROW, channelCode="bondinfoNotice_disc"),
])
def test_szse_rejects_wrong_or_incomplete_row(row):
    with pytest.raises(official.DisclosureError) as error:
        official.parse_szse(szse_body(row), "000001")
    assert error.value.status == "parse_error"


def test_szse_valid_empty_and_truncated_payload():
    assert official.parse_szse(szse_body(), "000001") == []
    with pytest.raises(official.DisclosureError, match="深交所"):
        official.parse_szse(b'{"announceCount":1,"data":[]}', "000001")


def test_pboc_gmt_publication_day_and_feed_link():
    row, = official.parse_pboc(PBOC_BODY)
    assert row.published_on == date(2026, 12, 5)
    assert row.url.startswith("https://www.pbc.gov.cn/")
    assert row.title.endswith("...")
    with pytest.raises(official.DisclosureError, match="RSS"):
        official.parse_pboc(b"<!DOCTYPE rss []>" + PBOC_BODY)


def test_date_window_deduplicates_excludes_future_and_keeps_source_dates(monkeypatch):
    clock = Mock(wraps=datetime)
    clock.now.return_value = datetime(2026, 12, 5, tzinfo=official._CHINA)
    monkeypatch.setattr(official, "datetime", clock)
    row, = official.parse_pboc(PBOC_BODY)
    old, = official.parse_sse(sse_body(SSE_ROW), "600519")
    future = official.Disclosure("future", old.url + "x", date(2026, 12, 6))
    assert official._recent([future, old, row, row], 3, 4) == [row]
    assert official._recent([old, row], 8, 4) == [row, old]


def test_single_normal_request_and_restriction_cooldown(monkeypatch):
    monkeypatch.setattr(official, "_NEXT_REQUEST", {})
    monkeypatch.setattr(official.time, "monotonic", lambda: 100)
    response = Mock(status_code=429, headers={"Retry-After": "3600"})
    with patch.object(official.requests, "get") as get:
        get.return_value.__enter__.return_value = response
        with pytest.raises(official.DisclosureError) as error:
            official._read(official.PBOC)
        assert error.value.status == "restricted"
        assert official._NEXT_REQUEST[official.PBOC] == 3700
        with pytest.raises(official.DisclosureError) as error:
            official._read(official.PBOC)
        assert error.value.status == "cooldown"
        get.assert_called_once()
        assert get.call_args.args == (official.PBOC,)
        assert get.call_args.kwargs["allow_redirects"] is False
        assert get.call_args.kwargs["timeout"] == (3, 5)
        prepared = object()
        assert get.call_args.kwargs["auth"](prepared) is prepared


def test_transport_error_not_empty_data(monkeypatch):
    monkeypatch.setattr(official, "_NEXT_REQUEST", {})
    with patch.object(official.requests, "get", side_effect=requests.Timeout):
        with pytest.raises(official.DisclosureError) as error:
            official._read(official.SSE)
    assert error.value.status == "network_error"
    assert error.value.as_dict()["request_count"] == 1


@pytest.fixture
def shared_disclosures(monkeypatch, tmp_path):
    protection = official.shared_workspace.workspace_module("stock_data_shared.protection")
    path = tmp_path / "disclosures.sqlite"
    monkeypatch.setenv("STOCK_DATA_SHARED_CAPABILITIES", "exchange_disclosures")
    monkeypatch.setenv("STOCK_DATA_SHARED_DB", str(path))
    monkeypatch.setenv("STOCK_DATA_SHARED_ENTITLEMENT", "test-disclosures")
    monkeypatch.delenv(protection.OPERATION_ENV, raising=False)
    cache, entitlement = official.shared_workspace.shared_cache_for("exchange_disclosures")
    return protection, cache, entitlement


def test_disclosures_charge_shared_budget_only_when_sent(shared_disclosures, monkeypatch):
    protection, cache, entitlement = shared_disclosures
    reply = Mock(status_code=200, headers={})
    reply.iter_content.return_value = [sse_body(SSE_ROW)]
    with (
        protection.shared_operation(cache, entitlement, 1, 20) as operation,
        patch.object(official.requests, "get") as get,
        patch.object(official.requests, "post") as post,
    ):
        monkeypatch.setenv(protection.OPERATION_ENV, operation.operation_id)
        get.return_value.__enter__.return_value = reply
        body = official._read(official.SSE)
        assert official.parse_sse(body, "600519")[0].title == SSE_ROW["TITLE"]
        with pytest.raises(official.DisclosureError) as denied:
            official.szse_announcements("000001", days=30)
        assert denied.value.as_dict() == {
            "status": "error", "reason": "shared_operation_budget_exhausted", "provider": "szse.cn",
            "host": "www.szse.cn", "endpoint": "/api/disc/announcement/annList", "request_count": 0,
        }
        get.assert_called_once()
        post.assert_not_called()
        assert operation.counts()["http"] == 1


def test_disclosure_restriction_persists_in_shared_store_and_keeps_other_exchange(shared_disclosures, monkeypatch):
    protection, cache, entitlement = shared_disclosures
    monkeypatch.setenv("OFFICIAL_DISCLOSURE_INTEL", "true")
    service = SearchService(searxng_public_instances_enabled=False)
    monkeypatch.setattr(search_tools, "_get_search_service", lambda: service)
    ok = Mock(status_code=200, headers={})
    ok.iter_content.return_value = [sse_body(SSE_ROW)]
    with (
        protection.shared_operation(cache, entitlement, 2, 20) as operation,
        patch.object(official.requests, "get") as get,
        patch.object(official.requests, "post") as post,
    ):
        monkeypatch.setenv(protection.OPERATION_ENV, operation.operation_id)
        post.return_value.__enter__.return_value = Mock(status_code=429, headers={"Retry-After": "3600"})
        denied = search_tools._handle_search_comprehensive_intel("000001.SZ", "平安银行")
        with cache.connection() as conn:
            restriction = conn.execute("SELECT provider, scope, subject, until FROM source_cooldown").fetchone()
        assert tuple(restriction[:3]) == ("szse.cn", "host", "www.szse.cn")
        monkeypatch.setattr(official, "_NEXT_REQUEST", {})
        cooled = search_tools._handle_search_comprehensive_intel("000001.SZ", "平安银行")

        get.return_value.__enter__.return_value = ok
        assert official._read(official.SSE) == sse_body(SSE_ROW)
        get.assert_called_once()
        post.assert_called_once()
        assert operation.counts()["http"] == 2

    details = denied["dimensions"]["announcements"]["error_details"]
    assert (details["status"], details["reason"], details["request_count"], details["http_status"]) == (
        "restricted", "provider_restriction", 1, 429,
    )
    assert details["cooldown_until_epoch"] == restriction[3]
    details = cooled["dimensions"]["announcements"]["error_details"]
    assert (details["status"], details["reason"], details["request_count"]) == ("cooldown", "provider_restriction", 0)
    assert "http_status" not in details


def test_disclosure_parse_error_reports_dispatch_and_omits_payload(shared_disclosures, monkeypatch):
    protection, cache, entitlement = shared_disclosures
    monkeypatch.setenv("OFFICIAL_DISCLOSURE_INTEL", "true")
    service = SearchService(searxng_public_instances_enabled=False)
    monkeypatch.setattr(search_tools, "_get_search_service", lambda: service)
    reply = Mock(status_code=200, headers={})
    reply.iter_content.return_value = [sse_body({**SSE_ROW, "SSEDATE": "raw invalid value"})]
    with protection.shared_operation(cache, entitlement, 1, 20) as operation, patch.object(official.requests, "get") as get:
        monkeypatch.setenv(protection.OPERATION_ENV, operation.operation_id)
        get.return_value.__enter__.return_value = reply
        result = search_tools._handle_search_comprehensive_intel("600519.SH", "贵州茅台")
        assert operation.counts()["http"] == 1
        get.assert_called_once()

    summary = result["dimensions"]["announcements"]
    assert summary["error_details"] == {
        "status": "parse_error", "reason": "parse_error", "provider": "sse.cn", "host": "query.sse.com.cn",
        "endpoint": "/security/stock/queryCompanyBulletin.do", "request_count": 1, "http_status": 200,
    }
    assert "raw invalid value" not in json.dumps(result)


@pytest.mark.parametrize(("overrides", "endpoint", "method", "reason"), [
    ({"STOCK_DATA_SHARED_CAPABILITIES": ""}, official.SSE, "GET", "exchange_disclosures_protection_not_enabled"),
    ({"STOCK_DATA_SHARED_DB": "relative.sqlite"}, official.SSE, "GET", "shared_storage_configuration_invalid"),
    ({"STOCK_DATA_SHARED_ENTITLEMENT": "another"}, official.SSE, "GET", "shared_operation_not_found"),
    ({}, official.SZSE, "GET", "unsupported"),
    ({}, official.SSE + "/unverified", "GET", "unsupported"),
    ({}, official.PBOC, "GET", "pboc_disclosures_not_supported_in_shared_operation"),
])
def test_unconfigured_or_wrong_disclosure_route_never_sends(
    shared_disclosures, monkeypatch, overrides, endpoint, method, reason,
):
    protection, cache, entitlement = shared_disclosures
    with (
        protection.shared_operation(cache, entitlement, 1, 20) as operation,
        patch.object(official.requests, "get") as get,
        patch.object(official.requests, "post") as post,
    ):
        monkeypatch.setenv(protection.OPERATION_ENV, operation.operation_id)
        for name, value in overrides.items():
            monkeypatch.setenv(name, value)
        with pytest.raises(official.DisclosureError) as denied:
            official._read(endpoint, method=method)
        assert (denied.value.reason, denied.value.as_dict()["request_count"]) == (reason, 0)
        get.assert_not_called()
        post.assert_not_called()
        assert operation.counts()["http"] == 0


def test_stock_tool_works_without_search_engines_and_keeps_official_identity(monkeypatch):
    service = SearchService(searxng_public_instances_enabled=False)
    row, = official.parse_sse(sse_body(SSE_ROW), "600519")
    monkeypatch.setenv("OFFICIAL_DISCLOSURE_INTEL", "true")
    monkeypatch.setattr(search_tools, "_get_search_service", lambda: service)
    monkeypatch.setattr(search_tools, "_persist_news_response", Mock())
    with patch.object(official, "sse_announcements", return_value=[row]) as fetch:
        response = search_tools._handle_search_comprehensive_intel("600519.SH", "贵州茅台")
        fetch.assert_called_once_with("600519", days=3, limit=3)
        assert "error" in search_tools._handle_search_comprehensive_intel("000001.SH", "上证指数")
    assert list(response["dimensions"]) == ["announcements"]
    result, = response["dimensions"]["announcements"]["results"]
    assert (result["source"], result["published_date"], result["url"]) == (
        "上海证券交易所", "2026-11-28", row.url,
    )
    assert row.url in response["report"]


def test_shenzhen_stock_tool_preserves_live_metadata_with_bounded_query(monkeypatch):
    clock = Mock(wraps=datetime)
    clock.now.return_value = datetime(2026, 12, 6, tzinfo=official._CHINA)
    monkeypatch.setattr(official, "datetime", clock)
    monkeypatch.setattr(official, "_NEXT_REQUEST", {})
    monkeypatch.setenv("OFFICIAL_DISCLOSURE_INTEL", "true")
    service = SearchService(searxng_public_instances_enabled=False, news_max_age_days=30, news_strategy_profile="long")
    monkeypatch.setattr(search_tools, "_get_search_service", lambda: service)
    monkeypatch.setattr(search_tools, "_persist_news_response", Mock())
    reply = Mock(status_code=200, headers={})
    reply.iter_content.return_value = [szse_body(SZSE_ROW)]
    with patch.object(official.requests, "post") as post:
        post.return_value.__enter__.return_value = reply
        result = search_tools._handle_search_comprehensive_intel("000001.SZ", "平安银行")
        post.assert_called_once()
        assert post.call_args.args == (official.SZSE,)
        assert post.call_args.kwargs["json"] == {
            "stock": ["000001"], "channelCode": ["listedNotice_disc"],
            "seDate": ["2026-11-07", "2026-12-06"], "pageNum": 1, "pageSize": 10,
        }
        assert not post.call_args.kwargs["allow_redirects"]
    item, = result["dimensions"]["announcements"]["results"]
    assert item["title"] == SZSE_ROW["title"]
    assert item["published_date"] == "2026-11-18"
    assert item["source"] == "深圳证券交易所"
    assert item["url"] == "https://disc.static.szse.cn" + SZSE_ROW["attachPath"]
    assert item["url"] in result["report"]


def test_szse_denial_cooldown_preserves_error_in_stock_tool(monkeypatch):
    service = SearchService(searxng_public_instances_enabled=False)
    monkeypatch.setattr(search_tools, "_get_search_service", lambda: service)
    monkeypatch.setattr(official, "_NEXT_REQUEST", {})
    monkeypatch.setenv("OFFICIAL_DISCLOSURE_INTEL", "true")
    with patch.object(official.requests, "post") as post:
        post.return_value.__enter__.return_value = Mock(status_code=403, headers={})
        denied = search_tools._handle_search_comprehensive_intel("000001.SZ", "平安银行")
        cooled = search_tools._handle_search_comprehensive_intel("000001.SZ", "平安银行")
        post.assert_called_once()
    assert "restricted" in denied["dimensions"]["announcements"]["error"]
    assert "cooldown" in cooled["dimensions"]["announcements"]["error"]
    assert "取数未完成" in denied["report"]


def test_stock_tool_shows_restriction_and_flag_default(monkeypatch):
    service = SearchService(searxng_public_instances_enabled=False)
    monkeypatch.setattr(search_tools, "_get_search_service", lambda: service)
    monkeypatch.delenv("OFFICIAL_DISCLOSURE_INTEL", raising=False)
    denied = official.DisclosureError("restricted", "HTTP 403")
    with patch.object(official, "sse_announcements", side_effect=denied) as send:
        assert "error" in search_tools._handle_search_comprehensive_intel("600519", "贵州茅台")
        send.assert_not_called()
        monkeypatch.setenv("OFFICIAL_DISCLOSURE_INTEL", "true")
        result = search_tools._handle_search_comprehensive_intel("600519", "贵州茅台")
        assert "restricted" in result["dimensions"]["announcements"]["error"]
        assert "取数未完成" in result["report"]


def test_market_entry_only_applies_official_rss_to_a_shares(monkeypatch):
    if importlib.util.find_spec("pydantic") is None:
        module = ModuleType("src.schemas.market_light")
        module.MarketLightSnapshot = type("MarketLightSnapshot", (), {})
        monkeypatch.setitem(sys.modules, module.__name__, module)
    from src import market_analyzer

    cfg = SimpleNamespace(news_max_age_days=3, report_language="zh")
    monkeypatch.setattr(market_analyzer, "get_config", lambda: cfg)
    monkeypatch.setattr(market_analyzer, "DataFetcherManager", Mock())
    monkeypatch.setenv("OFFICIAL_DISCLOSURE_INTEL", "true")
    with patch.object(official, "pboc_updates", return_value=official.parse_pboc(PBOC_BODY)) as fetch:
        analyzer = market_analyzer.MarketAnalyzer(region="cn")
        output = analyzer._build_news_block(analyzer.search_market_news())
        assert "中国人民银行 / 2026-12-05" in output and "https://www.pbc.gov.cn/" in output
        assert market_analyzer.MarketAnalyzer(region="hk").search_market_news() == []
        fetch.assert_called_once_with(days=3)
