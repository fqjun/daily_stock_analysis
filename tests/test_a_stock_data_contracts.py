"""Phase 1 regressions using simulated responses only."""

import json
from unittest.mock import Mock, patch

import pandas as pd
import pytest
import requests

from data_provider import a_stock_data_adapter as adapter
from data_provider.base import DataFetcherManager


def response(payload=None, *, status=200, body=None):
    result = requests.Response()
    result.status_code = status
    result.url = adapter.DATACENTER_URL
    result.encoding = "utf-8"
    result._content = (body if body is not None else json.dumps(payload)).encode()
    return result


@pytest.mark.parametrize("status", [403, 429])
def test_http_restriction_is_preserved_without_a_retry(status):
    with patch.object(adapter, "em_get", return_value=response(
        {"code": 0, "result": {"data": []}}, status=status
    )) as get:
        result = adapter.get_margin_data("600519")
    assert (result["status"], result["error_kind"], result["http_status"]) == ("error", "restricted", status)
    assert get.call_count == 1


@pytest.mark.parametrize("payload, status", [
    ({"success": True, "code": 0, "result": {"data": [{"SCODE": "600519"}]}}, "ok"),
    ({"success": True, "code": 0, "result": {"count": 0, "data": []}}, "no_data"),
    ({"success": False, "code": 9201, "result": None}, "no_data"),
    ({"success": False, "code": 0, "result": {"data": []}}, "error"),
    ({"success": False, "code": 100, "result": None}, "error"),
    ({"success": True, "code": 0, "result": None}, "error"),
    ({"success": True, "code": 0, "result": {"count": 1, "data": []}}, "error"),
    ({"success": True, "code": 0, "result": {"data": [{}, "bad"]}}, "error"),
    ({"success": True, "code": 0, "result": {"data": [{"SCODE": "000001"}]}}, "error"),
])
def test_datacenter_envelope_and_returned_security(payload, status):
    with patch.object(adapter, "em_get", return_value=response(payload)):
        assert adapter.get_margin_data("600519")["status"] == status


def test_datacenter_invalid_json():
    with patch.object(adapter, "em_get", return_value=response(body="<html>not JSON</html>")):
        assert adapter.get_margin_data("600519")["status"] == "error"


@pytest.mark.parametrize("payload, status", [
    ({"rc": 0, "data": None}, "no_data"),  # Phase 0 O4 explicit successful null
    ({"rc": 0, "data": {"klines": []}}, "no_data"),
    ({"rc": 0, "data": {}}, "error"),
    ({"rc": 0, "data": {"klines": {}}}, "error"),
    ({"rc": 100, "data": None}, "error"),
    ({"rc": 0, "data": {"code": "000300", "klines": []}}, "error"),
    ({"rc": 0, "data": {"code": "510300", "market": 0, "klines": []}}, "error"),
])
def test_stock_flow_o4_and_symbol_errors(payload, status):
    with patch.object(adapter, "em_get", return_value=response(payload)):
        assert adapter.get_fund_flow("510300.SH")["status"] == status


def test_stock_flow_does_not_hide_a_connection_failure():
    with patch.object(adapter, "em_get", side_effect=requests.ConnectionError("mock disconnect")):
        assert adapter.get_fund_flow("510300")["status"] == "error"


def test_market_routing_and_snapshot_identity():
    for request, secid in (
        ("510300.SH", "1.510300"), ("159915.SZ", "0.159915"),
        ("SH000300", "1.000300"), ("SZ000001", "0.000001"),
        ("SH000001", "1.000001"), ("920982.BJ", "0.920982"),
    ):
        digits = secid.split(".")[1]
        with patch.object(adapter, "em_get", return_value=response(
            {"rc": 0, "data": {"f57": digits}}
        )) as get:
            assert adapter.eastmoney_stock_info(request)["code"] == digits
        assert get.call_args.kwargs["params"]["secid"] == secid
    with patch.object(adapter, "em_get", return_value=response({"rc": 0, "data": {"f57": "000001"}})):
        with pytest.raises(RuntimeError, match="未返回"):
            adapter.eastmoney_stock_info("510300")


def test_snapshot_reports_missing_fundamentals_and_preserves_supplied_zero():
    fixture = {"rc": 0, "data": {"f57": "600519", "f58": "贵州茅台",
                                "f43": 1481.06, "f85": "-", "f116": 0, "f189": None}}
    with patch.object(adapter, "em_get", return_value=response(fixture)) as get:
        result = adapter.eastmoney_stock_info("600519")
    assert get.call_count == 1
    assert result["price"] == 1481.06
    assert result["mcap"] == 0
    assert set(result["missing_fields"]) == {"industry", "total_shares", "float_shares", "float_mcap", "list_date"}
    assert all(result[field] is None for field in result["missing_fields"])


@pytest.mark.parametrize("body,status", [
    ('jQuery_news({"result":{"cmsArticleWebOld":[{"title":"test"}]}});', "ok"),
    ('jQuery_news({"result":{"cmsArticleWebOld":[]}});', "no_data"),
    ('jQuery_news({"result":{"passportWeb":[]}});', "error"),
    ('jQuery_news({"result":{"cmsArticleWebOld":null}});', "error"),
    ('different({"result":{"cmsArticleWebOld":[]}});', "error"),
    ('jQuery_news(not-json);', "error"),
])
def test_stock_news_callback_and_empty_state(body, status):
    with patch.object(adapter, "em_get", return_value=response(body=body)):
        assert adapter.get_news("600519")["status"] == status


def test_global_news_public_trace_and_phase0_null_error():
    failure = {"code": 0, "message": "Required String parameter 'req_trace' is not present", "data": None}
    with patch.object(adapter, "em_get", return_value=response(failure)) as get:
        with pytest.raises(RuntimeError, match="data.fastNewsList"):
            adapter.eastmoney_global_news()
    assert get.call_args.kwargs["params"]["req_trace"]
    with patch.object(adapter, "em_get", return_value=response({"code": 0, "data": {"fastNewsList": []}})):
        assert adapter.eastmoney_global_news() == []


def quote_fixture(key="sh688146", returned_code="688146"):
    # Project quote.py and the a-stock-data 688146 calibration document 44=356.15 and 45=1300.61.
    fields = [""] * 58
    fields[1:5] = ["中船特气", returned_code, "245.60", "245.50"]
    fields[44:46] = ["356.15", "1300.61"]
    reply = Mock()
    reply.read.return_value = (f'v_{key}="' + "~".join(fields) + '";').encode("gbk")
    return reply


def test_tencent_market_caps_and_valuation_share_the_same_parser():
    with patch.object(adapter.urllib.request, "urlopen", return_value=quote_fixture()), \
            patch.object(adapter, "ths_eps_forecast", return_value=pd.DataFrame()):
        found = adapter.get_realtime_quote("SH688146")
        valuation = adapter.full_valuation("688146")
    assert found["status"] == "ok"
    assert found["data"]["float_mcap_yi"] == 356.15
    assert found["data"]["mcap_yi"] == valuation["mcap_yi"] == 1300.61


def test_tencent_rejects_mismatched_market_key_or_code():
    for fixture in (quote_fixture(returned_code="600519"), quote_fixture(key="sz688146")):
        with patch.object(adapter.urllib.request, "urlopen", return_value=fixture):
            assert adapter.get_realtime_quote("688146")["status"] == "error"


def test_manager_constructs_without_making_requests():
    with patch.object(requests.Session, "send", side_effect=AssertionError("network is forbidden")) as send:
        assert DataFetcherManager()._get_fetchers_snapshot()
    send.assert_not_called()
