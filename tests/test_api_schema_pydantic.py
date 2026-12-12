"""Regression tests for API schema metadata under Pydantic v2."""

import json
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from api.app import create_app
from api.v1.router import router as api_v1_router
from api.v1.schemas.analysis import AnalyzeRequest, MarketReviewRequest
from api.v1.schemas.common import RootResponse
from api.v1.schemas.history import HistoryItem
from api.v1.schemas.stocks import StockQuote


DECISION_SIGNAL_PATHS = (
    "/api/v1/decision-signals",
    "/api/v1/decision-signals/reassess",
    "/api/v1/decision-signals/outcomes/run",
    "/api/v1/decision-signals/outcomes",
    "/api/v1/decision-signals/outcomes/stats",
    "/api/v1/decision-signals/latest/{stock_code}",
    "/api/v1/decision-signals/{signal_id}/outcomes",
    "/api/v1/decision-signals/{signal_id}/feedback",
    "/api/v1/decision-signals/{signal_id}",
    "/api/v1/decision-signals/{signal_id}/status",
    "/api/v1/decision-signals/stocks/{stock_code}/review",
)
DECISION_SIGNAL_SCHEMAS = (
    "DecisionSignalCreateRequest",
    "DecisionSignalFeedbackItem",
    "DecisionSignalFeedbackRequest",
    "DecisionSignalItem",
    "DecisionSignalListResponse",
    "DecisionSignalMutationResponse",
    "DecisionSignalOutcomeItem",
    "DecisionSignalOutcomeListResponse",
    "DecisionSignalOutcomeRunRequest",
    "DecisionSignalOutcomeRunResponse",
    "DecisionSignalOutcomeStatsBucket",
    "DecisionSignalOutcomeStatsResponse",
    "DecisionSignalProfileCalibration",
    "DecisionSignalProfileCalibrationBreakdowns",
    "DecisionSignalProfileCalibrationBucket",
    "DecisionSignalPreview",
    "DecisionSignalReassessErrorResponse",
    "DecisionSignalReassessRequest",
    "DecisionSignalReassessResponse",
    "DecisionSignalReviewMemory",
    "DecisionSignalStatusUpdateRequest",
    "DecisionSignalWarning",
)
P6_SIGNAL_LINKED_PATHS = (
    "/api/v1/alerts/triggers",
    "/api/v1/portfolio/risk",
)
P6_SIGNAL_LINKED_SCHEMAS = (
    "AlertTriggerItem",
    "AlertTriggerListResponse",
    "PortfolioDecisionSignalRiskBlock",
    "PortfolioDecisionSignalRiskItem",
    "PortfolioRiskResponse",
)
DATA_CAPABILITY_PATHS = (
    "/api/v1/data/overview",
    "/api/v1/data/capabilities",
)
DATA_CAPABILITY_SCHEMAS = (
    "DataCapabilityOverviewResponse",
    "DataDatasetQuality",
    "DataPriorityView",
    "DataProviderCapability",
)
RESEARCH_ARTIFACT_SCHEMAS = (
    "ResearchArtifact",
    "ResearchDataQuality",
    "ResearchEvidenceItem",
    "ResearchInvalidationCondition",
    "ResearchNextAction",
    "ResearchSubject",
    "ResearchThesis",
)


def _collect_component_schema_refs(node: Any) -> set[str]:
    refs: set[str] = set()
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/components/schemas/"):
            refs.add(ref.rsplit("/", 1)[-1])
        for value in node.values():
            refs.update(_collect_component_schema_refs(value))
    elif isinstance(node, list):
        for value in node:
            refs.update(_collect_component_schema_refs(value))
    return refs


def test_schema_examples_remain_in_openapi_schema() -> None:
    root_schema = RootResponse.model_json_schema()
    analyze_schema = AnalyzeRequest.model_json_schema()
    history_schema = HistoryItem.model_json_schema()
    quote_schema = StockQuote.model_json_schema()

    assert root_schema["properties"]["message"]["example"] == "Daily Stock Analysis API is running"
    assert root_schema["example"]["version"] == "1.0.0"
    assert analyze_schema["properties"]["stock_code"]["example"] == "600519"
    assert analyze_schema["properties"]["skills"]["example"] == ["bull_trend", "growth_quality"]
    assert analyze_schema["properties"]["analysis_phase"]["default"] == "auto"
    assert analyze_schema["properties"]["analysis_phase"]["enum"] == [
        "auto",
        "premarket",
        "intraday",
        "postmarket",
    ]
    assert history_schema["example"]["stock_code"] == "600519"
    assert quote_schema["example"]["stock_name"] == "贵州茅台"


def test_analyze_request_supports_legacy_strategies_dict_input() -> None:
    request = AnalyzeRequest.model_validate({
        "stock_code": "600519",
        "strategies": ["bull_trend", "growth_quality"],
    })

    assert request.skills == ["bull_trend", "growth_quality"]


def test_request_models_accept_report_language_camel_case_alias() -> None:
    analyze_request = AnalyzeRequest.model_validate({
        "stock_code": "600519",
        "reportLanguage": "en",
    })
    assert analyze_request.report_language == "en"

    market_review_request = MarketReviewRequest.model_validate({
        "send_notification": False,
        "reportLanguage": "en",
    })
    assert market_review_request.report_language == "en"


def test_market_review_request_accepts_notify_alias_for_send_notification() -> None:
    """Chat agents may send notify=false; market-review must honor it as send_notification."""
    via_alias = MarketReviewRequest.model_validate({"notify": False})
    assert via_alias.send_notification is False

    via_canonical = MarketReviewRequest.model_validate({"send_notification": False})
    assert via_canonical.send_notification is False

    assert MarketReviewRequest().send_notification is True


def test_request_models_accept_korean_report_language() -> None:
    analyze_request = AnalyzeRequest.model_validate({
        "stock_code": "005930.KS",
        "report_language": "ko",
    })
    assert analyze_request.report_language == "ko"

    market_review_request = MarketReviewRequest.model_validate({
        "send_notification": False,
        "report_language": "ko",
    })
    assert market_review_request.report_language == "ko"


@pytest.mark.parametrize(
    ("raw_region", "expected"),
    [
        ("cn", "cn"),
        ("US", "us"),
        ("TW", "tw"),
        ("tw,cn, TW", "cn,tw"),
        (" jp , kr ", "jp,kr"),
        ("kr,jp", "jp,kr"),
        ("cn,cn,us", "cn,us"),
        ("both", "cn,hk,us,jp,kr,tw,au"),
    ],
)
def test_market_review_request_normalizes_strict_region_input(
    raw_region: str,
    expected: str,
) -> None:
    request = MarketReviewRequest.model_validate({"region": raw_region})

    assert request.region == expected


@pytest.mark.parametrize(
    "raw_region",
    ["", "   ", "abc", "cn,abc", "cn,,us", "both,us", "tw,abc", "tw,,cn", "both,tw"],
)
def test_market_review_request_rejects_invalid_region_input(raw_region: str) -> None:
    with pytest.raises(ValidationError, match="region"):
        MarketReviewRequest.model_validate({"region": raw_region})


def test_market_review_request_omitted_region_inherits_server_config() -> None:
    assert MarketReviewRequest().region is None
    assert MarketReviewRequest.model_validate({"region": None}).region is None


def test_market_review_request_openapi_exposes_only_region_override_name() -> None:
    schema = MarketReviewRequest.model_json_schema()

    region_schema = schema["properties"]["region"]
    assert region_schema["example"] == "cn,us"
    string_schema = next(
        option for option in region_schema["anyOf"] if option.get("type") == "string"
    )
    assert string_schema["maxLength"] == 64
    assert string_schema["minLength"] == 1
    assert region_schema["examples"] == ["cn", "tw", "cn,tw", "both"]
    description = region_schema["description"]
    for contract_text in ("cn", "both 只能单独使用", "空 token", "整体返回 4xx", "64"):
        assert contract_text in description
    assert "market_review_region" not in schema["properties"]


def test_market_review_request_rejects_region_over_length_boundary() -> None:
    with pytest.raises(ValidationError, match="64"):
        MarketReviewRequest.model_validate({"region": "cn," * 22})


def test_analyze_request_analysis_phase_defaults_to_auto() -> None:
    request = AnalyzeRequest(stock_code="600519")

    assert request.analysis_phase == "auto"


def test_analyze_request_rejects_invalid_analysis_phase() -> None:
    try:
        AnalyzeRequest.model_validate({
            "stock_code": "600519",
            "analysis_phase": "lunch_break",
        })
    except Exception as exc:
        assert "analysis_phase" in str(exc)
    else:
        raise AssertionError("invalid analysis_phase should be rejected")


def test_decision_signal_static_api_spec_matches_runtime_paths() -> None:
    static_spec_path = Path(__file__).resolve().parents[1] / "docs" / "architecture" / "api_spec.json"
    static_spec = json.loads(static_spec_path.read_text(encoding="utf-8"))
    runtime_spec = create_app().openapi()

    assert static_spec["openapi"] == runtime_spec["openapi"]
    assert static_spec["info"]["description"] == runtime_spec["info"]["description"]
    assert "暂无认证要求" not in static_spec["info"]["description"]
    assert "ADMIN_AUTH_ENABLED=true" in static_spec["info"]["description"]
    for path in DECISION_SIGNAL_PATHS:
        assert static_spec["paths"][path] == runtime_spec["paths"][path]
        for operation in static_spec["paths"][path].values():
            assert "401" in operation["responses"]
            assert operation["security"] == [{"AdminSessionCookie": []}]
    assert static_spec["components"]["securitySchemes"] == runtime_spec["components"]["securitySchemes"]
    for schema_name in DECISION_SIGNAL_SCHEMAS:
        assert static_spec["components"]["schemas"][schema_name] == runtime_spec["components"]["schemas"][schema_name]

    for path in P6_SIGNAL_LINKED_PATHS:
        assert static_spec["paths"][path] == runtime_spec["paths"][path]
    for schema_name in P6_SIGNAL_LINKED_SCHEMAS:
        assert static_spec["components"]["schemas"][schema_name] == runtime_spec["components"]["schemas"][schema_name]
    for path in DATA_CAPABILITY_PATHS:
        assert static_spec["paths"][path] == runtime_spec["paths"][path]
    for schema_name in DATA_CAPABILITY_SCHEMAS:
        assert static_spec["components"]["schemas"][schema_name] == runtime_spec["components"]["schemas"][schema_name]
    for schema_name in RESEARCH_ARTIFACT_SCHEMAS:
        assert (
            static_spec["components"]["schemas"][schema_name]
            == runtime_spec["components"]["schemas"][schema_name]
        )
    assert (
        static_spec["components"]["schemas"]["AnalysisReport"]["properties"]["structured_report"]
        == runtime_spec["components"]["schemas"]["AnalysisReport"]["properties"]["structured_report"]
    )
    schema_refs = _collect_component_schema_refs(static_spec)
    missing_schema_refs = sorted(schema_refs - set(static_spec["components"]["schemas"]))
    assert missing_schema_refs == []

    status_schema = static_spec["components"]["schemas"]["DecisionSignalStatusUpdateRequest"]["properties"]["status"]
    assert status_schema["enum"] == ["active", "expired", "invalidated", "closed", "archived"]


def test_v1_prefix_is_applied_at_app_mount_level() -> None:
    assert api_v1_router.prefix == ""

    runtime_paths = create_app().openapi()["paths"]
    assert "/api/v1/history" in runtime_paths
    assert "/api/v1/decision-signals" in runtime_paths
    assert "/api/v1/history/" not in runtime_paths
    assert "/api/v1/decision-signals/" not in runtime_paths


@pytest.fixture
def quote_http(monkeypatch):
    from api.v1.endpoints.stocks import router
    from src.services import stock_service

    # Only the quote supplier and unused repository construction are isolated.
    monkeypatch.setattr(stock_service, "StockRepository", lambda: None)
    app = FastAPI()
    app.include_router(router, prefix="/api/v1/stocks")
    with TestClient(app) as client:
        yield client


@pytest.mark.parametrize(("as_of", "trade_date", "expected_as_of", "state"), [
    ("2026-12-01T16:14:10+08:00", "2026-12-01", "2026-12-01T16:14:10+08:00", "previous_date"),
    (None, "2026-12-01", None, "timestamp_unverified"),
    ("2026-12-01T16:14:10", "2026-12-01", None, "timestamp_unverified"),
    ("2026-12-01T16:14:10+08:00", "2026-12-02", None, "timestamp_unverified"),
])
def test_quote_http_keeps_provider_time_and_index_unit(
    quote_http, monkeypatch, as_of, trade_date, expected_as_of, state
):
    from types import SimpleNamespace
    from data_provider.realtime_types import RealtimeSource, UnifiedRealtimeQuote

    def get_quote(stock_code):
        assert stock_code == "000300.SH"
        return UnifiedRealtimeQuote(
            code=stock_code, name="沪深300", price=4082.27, market="sh",
            trade_date=trade_date, as_of=as_of, source=RealtimeSource.TENCENT, data_mode="snapshot",
            provenance={"instrument_type": "index", "snapshot_date_status": "previous_date"},
        )

    monkeypatch.setattr("data_provider.base.DataFetcherManager", lambda: SimpleNamespace(get_realtime_quote=get_quote))
    response = quote_http.get("/api/v1/stocks/000300.SH/quote")
    assert response.status_code == 200
    body = response.json()
    assert (body["stock_code"], body["current_price"], body["price_unit"], body["source"], body["data_mode"]) == (
        "000300.SH", 4082.27, "points", "tencent", "snapshot"
    )
    assert body["as_of"] == body["update_time"] == expected_as_of
    assert body["trade_date"] == ("2026-12-01" if expected_as_of else None)
    assert body["quote_time_status"] == state


@pytest.mark.parametrize("provider_timestamp", ["2026-12-01T15:00:00+08:00", None])
def test_quote_http_preserves_upstream_provider_metadata(quote_http, monkeypatch, provider_timestamp):
    from types import SimpleNamespace

    from data_provider.realtime_types import RealtimeSource, UnifiedRealtimeQuote

    quote = UnifiedRealtimeQuote(
        code="600519", source=RealtimeSource.TENCENT, price=1500,
        provider_timestamp=provider_timestamp, quote_date="2026-12-01",
    )
    monkeypatch.setattr(
        "data_provider.base.DataFetcherManager", lambda: SimpleNamespace(get_realtime_quote=lambda _: quote),
    )
    response = quote_http.get("/api/v1/stocks/600519/quote")
    assert response.status_code == 200
    body = response.json()
    assert body["as_of"] == body["update_time"] == provider_timestamp
    assert body["trade_date"] == "2026-12-01"


@pytest.mark.parametrize("failure", ("unavailable", "dependency_missing", "invalid_price"))
def test_quote_http_returns_no_placeholder_price(quote_http, monkeypatch, failure):
    from types import SimpleNamespace

    def make_manager():
        if failure == "dependency_missing":
            raise ImportError("simulated unavailable data adapter")
        result = SimpleNamespace(price=0) if failure == "invalid_price" else None
        return SimpleNamespace(get_realtime_quote=lambda _: result)

    monkeypatch.setattr("data_provider.base.DataFetcherManager", make_manager)
    response = quote_http.get("/api/v1/stocks/000300.SH/quote")
    assert response.status_code == 404
    assert "current_price" not in response.json() and "update_time" not in response.json()


def test_quote_http_keeps_real_tencent_collection_and_cache_evidence(quote_http, tmp_path, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from data_provider import akshare_fetcher, base
    from data_provider.shared_workspace import workspace_root

    workspace = workspace_root()
    evidence_dir = workspace if (workspace / "DATA_SOURCE_TEST_RESULTS.json").is_file() else workspace / "reports"
    if not (evidence_dir / "DATA_SOURCE_TEST_RESULTS.json").is_file():
        pytest.skip("The shared stock workspace contains the archived Tencent sample.")
    monkeypatch.syspath_prepend(str(workspace))
    from stock_data_shared import SharedCache
    from stock_data_shared import tencent_quote, test_tencent_quote_routes
    from stock_data_shared.test_tencent_quote_routes import OBSERVED, _line, _response

    symbol = "sh000300"
    monkeypatch.setattr(test_tencent_quote_routes, "ROOT", evidence_dir)
    sample = test_tencent_quote_routes._samples()[symbol]
    send = Mock(return_value=_response(_line(symbol, sample)))
    monkeypatch.setattr(tencent_quote.requests, "get", send)
    monkeypatch.setattr(tencent_quote, "_now", lambda: OBSERVED)
    monkeypatch.setattr(tencent_quote, "REQUEST_INTERVAL", 0)

    cache = SharedCache(tmp_path / "quotes.sqlite")
    monkeypatch.setattr(akshare_fetcher, "shared_cache_for", lambda name: (cache, "offline"))
    monkeypatch.setattr(akshare_fetcher, "workspace_module", lambda name: tencent_quote)
    monkeypatch.setattr("data_provider.shared_workspace.shared_enabled", lambda name: name == "tencent_quote")
    monkeypatch.setattr(akshare_fetcher, "shared_enabled", lambda name: name == "tencent_quote")
    monkeypatch.setattr("src.config.get_config", lambda: SimpleNamespace(
        enable_realtime_quote=True, realtime_source_priority="tencent",
    ))
    monkeypatch.setattr(base, "record_provider_run", lambda **kwargs: None)

    fetcher = object.__new__(akshare_fetcher.AkshareFetcher)
    monkeypatch.setattr(fetcher, "_enforce_rate_limit", lambda: None)
    manager = base.DataFetcherManager(fetchers=[fetcher])
    monkeypatch.setattr(base, "DataFetcherManager", lambda: manager)

    cold_response = quote_http.get("/api/v1/stocks/000300.SH/quote")
    hot_response = quote_http.get("/api/v1/stocks/000300.SH/quote")
    assert cold_response.status_code == hot_response.status_code == 200
    cold, hot = (response.json() for response in (cold_response, hot_response))
    for body in (cold, hot):
        assert (body["stock_code"], body["source"], body["current_price"], body["price_unit"]) == (
            "sh000300", "tencent", float(sample["price"]), "points",
        )
        assert body["as_of"] == body["update_time"] == "2026-12-01T16:14:10+08:00"
        assert body["observed_at"] == OBSERVED.isoformat() == "2026-12-01T23:13:10+08:00"
        assert body["trade_date"] == "2026-12-01" and body["quote_time_status"] == "current_date"
    assert cold["cache_hit"] is False and cold["source_request_count"] == 1
    assert hot["cache_hit"] is True and hot["source_request_count"] == 0
    send.assert_called_once()
    assert send.call_args.args[0].endswith("q=sh000300")


@pytest.mark.parametrize(("provider", "provenance", "observed_at", "cache_hit", "source_request_count"), [
    ("tencent", None, None, None, None),
    ("tencent", "invalid-provenance", None, None, None),
    ("tencent", {"upstream": "qt.gtimg.cn", "collected_at": None, "cache_hit": None, "request_count": None},
     None, None, None),
    ("tencent", {"upstream": "qt.gtimg.cn", "collected_at": "2026-12-02T09:30:10", "cache_hit": "false",
                 "request_count": True}, None, None, None),
    ("tencent", {"upstream": "qt.gtimg.cn", "collected_at": "invalid", "cache_hit": 1, "request_count": -1},
     None, None, None),
    ("tencent", {"upstream": "qt.gtimg.cn", "collected_at": "2026-12-02", "cache_hit": False, "request_count": 0},
     None, False, 0),
    ("tencent", {"upstream": "qt.gtimg.cn", "collected_at": "2026-12-02T01:30:10.500000Z", "cache_hit": False,
                 "request_count": 1}, "2026-12-02T01:30:10.500000+00:00", False, 1),
    ("tencent", {"upstream": "different-source", "collected_at": "2026-12-02T09:30:10+08:00", "cache_hit": True,
                 "request_count": 0}, None, None, None),
    ("sina", {"upstream": "qt.gtimg.cn", "collected_at": "2026-12-02T09:30:10+08:00", "cache_hit": True,
              "request_count": 0}, None, None, None),
])
def test_quote_http_safely_projects_only_verified_collection_fields(
    quote_http, monkeypatch, provider, provenance, observed_at, cache_hit, source_request_count,
):
    from types import SimpleNamespace

    from data_provider.realtime_types import RealtimeSource, UnifiedRealtimeQuote

    quote = UnifiedRealtimeQuote(
        code="600519", price=1481.06, source=RealtimeSource(provider), as_of="2026-12-01T16:14:36+08:00",
        trade_date="2026-12-01", market="sh", provenance=provenance,
    )
    manager = SimpleNamespace(get_realtime_quote=lambda _: quote)
    monkeypatch.setattr("data_provider.base.DataFetcherManager", lambda: manager)
    response = quote_http.get("/api/v1/stocks/600519/quote")
    assert response.status_code == 200
    body = response.json()
    assert body["source"] == provider and body["as_of"] == "2026-12-01T16:14:36+08:00"
    assert body["observed_at"] == observed_at and body["cache_hit"] is cache_hit
    assert body["source_request_count"] == source_request_count


def test_quote_http_keeps_previous_quote_date_even_when_freshly_collected(quote_http, monkeypatch):
    from types import SimpleNamespace

    from data_provider.realtime_types import RealtimeSource, UnifiedRealtimeQuote

    quote = UnifiedRealtimeQuote(
        code="600519", price=1481.06, amount=0, source=RealtimeSource.TENCENT,
        as_of="2026-12-01T16:14:36+08:00", trade_date="2026-12-01", market="sh",
        provenance={"upstream": "qt.gtimg.cn", "collected_at": "2026-12-02T09:30:10+08:00",
                    "snapshot_date_status": "previous_date", "cache_hit": False, "request_count": 1},
    )
    manager = SimpleNamespace(get_realtime_quote=lambda _: quote)
    monkeypatch.setattr("data_provider.base.DataFetcherManager", lambda: manager)
    response = quote_http.get("/api/v1/stocks/600519/quote")
    assert response.status_code == 200
    body = response.json()
    assert (body["quote_time_status"], body["trade_date"], body["as_of"], body["observed_at"]) == (
        "previous_date", "2026-12-01", "2026-12-01T16:14:36+08:00", "2026-12-02T09:30:10+08:00",
    )
    assert body["cache_hit"] is False and body["source_request_count"] == 1 and body["amount"] == 0
