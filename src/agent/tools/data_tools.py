# -*- coding: utf-8 -*-
"""
Data tools — wraps DataFetcherManager methods as agent-callable tools.

Tools:
- get_realtime_quote: real-time stock quote
- get_daily_history: historical OHLCV data
- get_chip_distribution: chip distribution analysis
- get_analysis_context: historical analysis context from DB
"""

import logging
from dataclasses import replace
from datetime import date
from threading import Lock
from typing import Any, Dict, List, Optional, Tuple

from src.agent.tools.execution import check_tool_execution, get_tool_stock_identity, get_tool_analysis_target
from src.agent.tools.registry import ToolParameter, ToolDefinition, ToolPolicy

logger = logging.getLogger(__name__)

_MARKET_DATA_STOCK_POLICY = ToolPolicy.declared(
    read_only=True,
    side_effects=["network_read"],
    permissions=["market_data:read"],
    scope_dimensions=["stock"],
    supported_asset_types=("stock",),
)
_MARKET_QUOTE_POLICY = replace(_MARKET_DATA_STOCK_POLICY, supported_asset_types=("stock", "index"))
_MARKET_DATA_CACHE_POLICY = ToolPolicy.declared(
    read_only=True,
    side_effects=["network_read", "db_read", "db_write_cache"],
    permissions=["market_data:read"],
    scope_dimensions=["stock"],
    supported_asset_types=("stock", "index"),
)
_ANALYSIS_CONTEXT_POLICY = ToolPolicy.declared(
    read_only=True,
    side_effects=["db_read"],
    permissions=["analysis_context:read"],
    scope_dimensions=["stock"],
    cancellation_safe=True,
    supported_asset_types=("stock", "index"),
)
_PORTFOLIO_READ_POLICY = ToolPolicy.declared(
    read_only=True,
    side_effects=["db_read"],
    permissions=["portfolio:read"],
)

_fetcher_manager_singleton = None
_fetcher_manager_lock = Lock()
_DAILY_HISTORY_DEFAULT_DAYS = 60
_DAILY_HISTORY_MAX_DAYS = 365


def _get_fetcher_manager():
    """Return a module-level singleton DataFetcherManager.

    Re-creating the manager on every tool call causes Tushare re-init overhead
    (~2 s each) and prevents circuit-breaker cooldown from taking effect across
    consecutive tool calls within the same agent run.
    """
    from data_provider import DataFetcherManager
    global _fetcher_manager_singleton
    if _fetcher_manager_singleton is None:
        with _fetcher_manager_lock:
            if _fetcher_manager_singleton is None:
                _fetcher_manager_singleton = DataFetcherManager()
    return _fetcher_manager_singleton


def reset_fetcher_manager() -> None:
    """Clear the cached DataFetcherManager so runtime config reloads take effect."""
    global _fetcher_manager_singleton
    with _fetcher_manager_lock:
        _fetcher_manager_singleton = None


def _get_db():
    """Lazy import for DatabaseManager."""
    from src.storage import get_db
    return get_db()


def _normalize_history_days(days: Any) -> Tuple[int, Dict[str, Any]]:
    """Normalize LLM-provided history window and return response metadata."""
    requested_days = days
    warning = None
    try:
        if isinstance(days, bool):
            raise ValueError("bool is not a valid days value")
        effective_days = int(days)
    except (TypeError, ValueError):
        effective_days = _DAILY_HISTORY_DEFAULT_DAYS
        warning = (
            f"Invalid days value {requested_days!r}; "
            f"using default {_DAILY_HISTORY_DEFAULT_DAYS}."
        )

    if effective_days < 1:
        effective_days = 1
        warning = f"days must be >= 1; using {effective_days}."
    elif effective_days > _DAILY_HISTORY_MAX_DAYS:
        effective_days = _DAILY_HISTORY_MAX_DAYS
        warning = f"days exceeds max {_DAILY_HISTORY_MAX_DAYS}; truncated."

    metadata: Dict[str, Any] = {}
    if warning is not None:
        metadata.update(
            {
                "warning": warning,
                "requested_days": requested_days,
                "effective_days": effective_days,
            }
        )
    return effective_days, metadata


def _history_code_candidates(stock_code: str) -> Tuple[List[str], str]:
    """Return cache lookup candidates plus canonical write code."""
    identity = get_tool_stock_identity(stock_code)
    if identity is not None:
        return [identity.stock_code], identity.stock_code
    from data_provider.base import canonical_stock_code, normalize_stock_code
    from src.services.stock_list_parser import ParseStatus, parse_analysis_target

    raw_code = str(stock_code or "").strip()
    target = parse_analysis_target(raw_code)
    if target.asset_type == ParseStatus.INDEX:
        # Explicit index identities keep their canonical bucket (``sh000016``
        # / ``csi930955``) so index bars never land in the colliding stock
        # bucket (Story 1.5).
        return [target.canonical_id], target.canonical_id
    normalized_code = canonical_stock_code(normalize_stock_code(raw_code))
    candidates: List[str] = []
    for candidate in (canonical_stock_code(raw_code), normalized_code):
        if candidate and candidate not in candidates:
            candidates.append(candidate)
    return candidates, normalized_code


def _append_history_metadata(response: dict, metadata: Dict[str, Any]) -> dict:
    if metadata:
        response.update(metadata)
    return response


def _compact_fundamental_context(fundamental_context: dict) -> dict:
    """Reduce token footprint for tool responses while keeping key semantics."""
    if not isinstance(fundamental_context, dict):
        return {}
    blocks = (
        "valuation",
        "growth",
        "earnings",
        "institution",
        "capital_flow",
        "dragon_tiger",
        "boards",
    )
    compact = {
        "market": fundamental_context.get("market"),
        "status": fundamental_context.get("status"),
        "coverage": fundamental_context.get("coverage", {}),
    }
    for block in blocks:
        payload = fundamental_context.get(block, {})
        if isinstance(payload, dict):
            compact[block] = {
                "status": payload.get("status"),
                "data": payload.get("data", {}),
            }
        else:
            compact[block] = {"status": "failed", "data": {}}
    return compact


def _compact_portfolio_snapshot(snapshot: dict, include_positions: bool = False, top_n: int = 5) -> dict:
    """Shrink portfolio snapshot payload for default tool responses."""
    if not isinstance(snapshot, dict):
        return {}
    compact_accounts = []
    for account in snapshot.get("accounts", []) or []:
        if not isinstance(account, dict):
            continue
        positions = list(account.get("positions") or [])
        positions = sorted(
            positions,
            key=lambda item: float((item or {}).get("market_value_base") or 0.0),
            reverse=True,
        )
        account_payload = {
            "account_id": account.get("account_id"),
            "account_name": account.get("account_name"),
            "market": account.get("market"),
            "base_currency": account.get("base_currency"),
            "total_equity": account.get("total_equity"),
            "total_market_value": account.get("total_market_value"),
            "total_cash": account.get("total_cash"),
            "realized_pnl": account.get("realized_pnl"),
            "unrealized_pnl": account.get("unrealized_pnl"),
            "fx_stale": account.get("fx_stale"),
        }
        if include_positions:
            account_payload["positions"] = positions
        else:
            account_payload["position_count"] = len(positions)
            account_payload["top_positions"] = positions[:top_n]
        compact_accounts.append(account_payload)

    return {
        "as_of": snapshot.get("as_of"),
        "cost_method": snapshot.get("cost_method"),
        "currency": snapshot.get("currency"),
        "account_count": snapshot.get("account_count"),
        "total_cash": snapshot.get("total_cash"),
        "total_market_value": snapshot.get("total_market_value"),
        "total_equity": snapshot.get("total_equity"),
        "realized_pnl": snapshot.get("realized_pnl"),
        "unrealized_pnl": snapshot.get("unrealized_pnl"),
        "fx_stale": snapshot.get("fx_stale"),
        "accounts": compact_accounts,
    }


def _compact_portfolio_risk(risk: dict, top_n: int = 10) -> dict:
    """Shrink portfolio risk payload for tool responses."""
    if not isinstance(risk, dict):
        return {}
    concentration = risk.get("concentration", {}) or {}
    top_positions = list(concentration.get("top_positions") or [])
    top_positions = sorted(
        top_positions,
        key=lambda item: float((item or {}).get("weight_pct") or 0.0),
        reverse=True,
    )[:top_n]
    stop_loss = risk.get("stop_loss", {}) or {}
    stop_items = list(stop_loss.get("items") or [])
    stop_items = sorted(
        stop_items,
        key=lambda item: float((item or {}).get("loss_pct") or 0.0),
        reverse=True,
    )[:top_n]
    drawdown = risk.get("drawdown", {}) or {}
    return {
        "as_of": risk.get("as_of"),
        "currency": risk.get("currency"),
        "cost_method": risk.get("cost_method"),
        "thresholds": risk.get("thresholds", {}),
        "concentration": {
            "alert": concentration.get("alert", False),
            "top_weight_pct": concentration.get("top_weight_pct"),
            "top_positions": top_positions,
        },
        "drawdown": {
            "alert": drawdown.get("alert", False),
            "max_drawdown_pct": drawdown.get("max_drawdown_pct"),
            "current_drawdown_pct": drawdown.get("current_drawdown_pct"),
            "fx_stale": drawdown.get("fx_stale", False),
        },
        "stop_loss": {
            "near_alert": stop_loss.get("near_alert", False),
            "triggered_count": stop_loss.get("triggered_count", 0),
            "near_count": stop_loss.get("near_count", 0),
            "items": stop_items,
        },
    }


# ============================================================
# get_realtime_quote
# ============================================================

def _handle_get_realtime_quote(stock_code: str) -> dict:
    """Get real-time stock quote."""
    manager = _get_fetcher_manager()
    target = get_tool_analysis_target(stock_code)
    quote = manager.get_realtime_quote(stock_code, **({"analysis_target": target} if target is not None else {}))
    if quote is None:
        return {
            "error": f"No realtime quote available for {stock_code}",
            "retriable": False,
            "status": "unavailable",
            "note": "No source delivered a quote. Historical results carry their own data dates.",
        }

    return {
        "code": quote.code,
        "name": quote.name,
        "price": quote.price,
        "change_pct": quote.change_pct,
        "change_amount": quote.change_amount,
        "volume": quote.volume,
        "amount": quote.amount,
        "volume_ratio": quote.volume_ratio,
        "turnover_rate": quote.turnover_rate,
        "amplitude": quote.amplitude,
        "open": quote.open_price,
        "high": quote.high,
        "low": quote.low,
        "pre_close": quote.pre_close,
        "pe_ratio": quote.pe_ratio,
        "pb_ratio": quote.pb_ratio,
        "total_mv": quote.total_mv,
        "circ_mv": quote.circ_mv,
        "change_60d": quote.change_60d,
        "source": quote.source.value if hasattr(quote.source, 'value') else str(quote.source),
        "trade_date": getattr(quote, "trade_date", None),
        "as_of": getattr(quote, "as_of", None),
        "market": getattr(quote, "market", None),
        "data_mode": getattr(quote, "data_mode", None) or "snapshot",
        "volume_unit": getattr(quote, "volume_unit", None),
        "amount_unit": getattr(quote, "amount_unit", None),
        **({"provenance": quote.provenance} if getattr(quote, "provenance", None) else {}),
        **({"close_unit": "points"} if (getattr(quote, "provenance", None) or {}).get("instrument_type") == "index" else {}),
    }


get_realtime_quote_tool = ToolDefinition(
    name="get_realtime_quote",
    description="Get an equity quote or an exchange-qualified SH/SZ index snapshot when enabled. "
                "Equity valuation and turnover fields are optional. Index prices are in points. "
                "A snapshot with no verified time must not be described as current.",
    parameters=[
        ToolParameter(
            name="stock_code",
            type="string",
            description="Security code, e.g., '600519', '000300.SH' (CSI 300), 'AAPL', or 'hk00700'.",
        ),
    ],
    handler=_handle_get_realtime_quote,
    category="data",
    policy=_MARKET_QUOTE_POLICY,
)


# ============================================================
# get_daily_history
# ============================================================

def _handle_get_daily_history(stock_code: str, days: int = 60, bse_archive_end: Optional[str] = None) -> dict:
    """Get daily OHLCV history data."""
    effective_days, metadata = _normalize_history_days(days)

    if bse_archive_end is not None:
        from data_provider.base import DataFetchError, DataFetcherManager

        try:
            df, source = DataFetcherManager.get_bse_archive_daily_data(
                stock_code, end_date=bse_archive_end, count=effective_days,
            )
        except DataFetchError as exc:
            return _append_history_metadata({"error": str(exc), "code": stock_code,
                                             "requested_end": bse_archive_end, "data_mode": "historical"}, metadata)
    else:
        from src.services.history_loader import load_history_df
        df, source = load_history_df(stock_code, days=effective_days)

    if df is None or df.empty:
        return _append_history_metadata(
            {"error": f"No historical data available for {stock_code}"},
            metadata,
        )

    if source != "db_cache" and bse_archive_end is None:
        _, normalized_code = _history_code_candidates(stock_code)
        try:
            saved_count = _get_db().save_daily_data(df, normalized_code, source)
            logger.info(
                "Agent daily history persisted for %s (source=%s, new_records=%s)",
                normalized_code,
                source,
                saved_count,
            )
        except Exception as exc:
            logger.warning(
                "Agent daily history persistence failed for %s: %s",
                normalized_code,
                exc,
            )

    # Convert DataFrame to list of dicts (last N records)
    recent = df.tail(min(effective_days, len(df)))
    if bse_archive_end is not None:
        recent = recent.astype(object).where(recent.notna(), None)
    records = recent.to_dict(orient="records")
    # Ensure date is string
    for r in records:
        if "date" in r:
            r["date"] = str(r["date"])

    response_code = stock_code
    if source == "db_cache" and records:
        response_code = records[-1].get("code") or response_code
    provenance = dict(df.attrs) if bse_archive_end is not None else df.attrs.get("market_data")
    trace = {"market_data": provenance} if isinstance(provenance, dict) else {}

    return _append_history_metadata({
        "code": response_code,
        "source": source,
        "data_mode": "historical",
        "data_end": records[-1].get("date") if records else None,
        "cache_hit": source == "db_cache",
        "requested_days": effective_days,
        "effective_days": effective_days,
        "actual_records": len(records),
        "partial_cache": source == "db_cache" and len(records) < effective_days,
        "total_records": len(records),
        "data": records,
        **trace,
    }, metadata)


get_daily_history_tool = ToolDefinition(
    name="get_daily_history",
    description="Get daily OHLCV (open, high, low, close, volume) historical data. "
                "The default route includes MA5/MA10/MA20. The optional dated BSE archive route "
                "returns unadjusted bars and archive provenance.",
    parameters=[
        ToolParameter(
            name="stock_code",
            type="string",
            description="Stock code, e.g., '600519' (A-share), 'AAPL' (US)",
        ),
        ToolParameter(
            name="days",
            type="integer",
            description="Number of trading days to fetch (default: 60)",
            required=False,
            default=60,
        ),
        ToolParameter(
            name="bse_archive_end",
            type="string",
            description="Optional YYYY-MM-DD end for local unadjusted BSE archive bars. "
                        "Returns archived OHLCV and provenance without updating the normal daily history cache.",
            required=False,
        ),
    ],
    handler=_handle_get_daily_history,
    category="data",
    policy=_MARKET_DATA_CACHE_POLICY,
)


# ============================================================
# get_chip_distribution
# ============================================================

def _handle_get_chip_distribution(stock_code: str) -> dict:
    """Get chip distribution data."""
    manager = _get_fetcher_manager()
    chip = manager.get_chip_distribution(stock_code)

    if chip is None:
        return {"error": f"No chip distribution data available for {stock_code}"}

    return {
        "code": chip.code,
        "date": chip.date,
        "source": chip.source,
        "profit_ratio": chip.profit_ratio,
        "avg_cost": chip.avg_cost,
        "cost_90_low": chip.cost_90_low,
        "cost_90_high": chip.cost_90_high,
        "concentration_90": chip.concentration_90,
        "cost_70_low": chip.cost_70_low,
        "cost_70_high": chip.cost_70_high,
        "concentration_70": chip.concentration_70,
    }


get_chip_distribution_tool = ToolDefinition(
    name="get_chip_distribution",
    description="Get chip distribution analysis for a stock. Returns profit ratio, "
                "average cost, chip concentration at 90% and 70% levels. "
                "Useful for judging support/resistance and holding structure.",
    parameters=[
        ToolParameter(
            name="stock_code",
            type="string",
            description="A-share stock code, e.g., '600519'",
        ),
    ],
    handler=_handle_get_chip_distribution,
    category="data",
    policy=_MARKET_DATA_STOCK_POLICY,
)


# ============================================================
# get_analysis_context
# ============================================================

def _handle_get_analysis_context(stock_code: str) -> dict:
    """Get stored analysis context from database."""
    check_tool_execution()
    db = _get_db()
    context = db.get_analysis_context(stock_code)
    check_tool_execution()

    if context is None:
        return {"error": f"No analysis context in DB for {stock_code}"}

    # Return safely serializable version (remove raw_data to save tokens)
    safe_context = {}
    for k, v in context.items():
        check_tool_execution()
        if k == "raw_data":
            safe_context["has_raw_data"] = True
            safe_context["raw_data_count"] = len(v) if isinstance(v, list) else 0
        else:
            safe_context[k] = v

    return safe_context


get_analysis_context_tool = ToolDefinition(
    name="get_analysis_context",
    description="Get historical analysis context from the database for a stock. "
                "Returns today's and yesterday's OHLCV data, MA alignment status, "
                "volume and price changes. Provides the technical data foundation.",
    parameters=[
        ToolParameter(
            name="stock_code",
            type="string",
            description="Stock code, e.g., '600519'",
        ),
    ],
    handler=_handle_get_analysis_context,
    category="data",
    policy=_ANALYSIS_CONTEXT_POLICY,
)


# ============================================================
# get_stock_info
# ============================================================

def _handle_get_stock_info(stock_code: str) -> dict:
    """Get stock fundamental information through unified fundamental context."""
    manager = _get_fetcher_manager()
    target = get_tool_analysis_target(stock_code)
    try:
        fundamental_context = manager.get_fundamental_context(stock_code, **({"analysis_target": target} if target is not None else {}))
    except Exception as e:
        logger.warning(f"get_stock_info via fundamental pipeline failed for {stock_code}: {e}")
        fundamental_context = manager.build_failed_fundamental_context(stock_code, str(e))

    compact_context = _compact_fundamental_context(fundamental_context)
    valuation = compact_context.get("valuation", {}).get("data", {})
    sector_rankings = compact_context.get("boards", {}).get("data", {})
    belong_boards = manager.get_belong_boards(stock_code)

    stock_name = stock_code.upper()
    try:
        stock_name = manager.get_stock_name(stock_code, **({"analysis_target": target} if target is not None else {})) or stock_name
    except Exception:
        pass

    return {
        "code": stock_code.upper(),
        "name": stock_name,
        "pe_ratio": valuation.get("pe_ratio"),
        "pb_ratio": valuation.get("pb_ratio"),
        "total_mv": valuation.get("total_mv"),
        "circ_mv": valuation.get("circ_mv"),
        "fundamental_context": compact_context,
        "belong_boards": belong_boards,
        # Compatibility alias for existing callers; prefer belong_boards.
        # Planned for future deprecation in a major version.
        "boards": belong_boards,
        "sector_rankings": sector_rankings,
    }


get_stock_info_tool = ToolDefinition(
    name="get_stock_info",
    description="Get stock fundamental information: valuation, growth, earnings, institution flow, "
                "stock sector membership (belong_boards; boards is compatibility alias) and "
                "sector rankings. Returns a compact fundamental_context to reduce token usage.",
    parameters=[
        ToolParameter(
            name="stock_code",
            type="string",
            description="Stock code: A-share '600519', US 'AAPL', HK '00700'",
        ),
    ],
    handler=_handle_get_stock_info,
    category="data",
    policy=_MARKET_DATA_STOCK_POLICY,
)


# ============================================================
# get_portfolio_snapshot
# ============================================================

def _handle_get_portfolio_snapshot(
    account_id: Optional[int] = None,
    cost_method: str = "fifo",
    include_positions: bool = False,
    include_risk: bool = True,
    as_of: Optional[str] = None,
) -> dict:
    """Get compact portfolio snapshot for account-aware suggestions."""
    method = (cost_method or "fifo").strip().lower()
    if method not in {"fifo", "avg"}:
        return {"error": "cost_method must be fifo or avg"}

    as_of_date = None
    if as_of:
        try:
            as_of_date = date.fromisoformat(str(as_of).strip())
        except ValueError:
            return {"error": "as_of must be YYYY-MM-DD"}

    try:
        from src.services.portfolio_service import PortfolioService
        from src.services.portfolio_risk_service import PortfolioRiskService
    except Exception as exc:
        logger.warning("get_portfolio_snapshot unavailable: %s", exc)
        return {"status": "not_supported", "error": f"portfolio module unavailable: {exc}"}

    try:
        portfolio_service = PortfolioService()
        snapshot = portfolio_service.get_portfolio_snapshot(
            account_id=account_id,
            as_of=as_of_date,
            cost_method=method,
        )
        result = {
            "status": "ok",
            "snapshot": _compact_portfolio_snapshot(snapshot, include_positions=bool(include_positions)),
        }
        if include_risk:
            try:
                risk_service = PortfolioRiskService(portfolio_service=portfolio_service)
                risk = risk_service.get_risk_report(
                    account_id=account_id,
                    as_of=as_of_date,
                    cost_method=method,
                )
                result["risk"] = {"status": "ok", **_compact_portfolio_risk(risk)}
            except Exception as risk_exc:
                logger.warning("get_portfolio_snapshot risk block failed: %s", risk_exc)
                result["risk"] = {"status": "failed", "error": str(risk_exc)}
        return result
    except Exception as exc:
        logger.warning("get_portfolio_snapshot failed: %s", exc)
        return {"status": "failed", "error": f"failed to fetch portfolio snapshot: {exc}"}


get_portfolio_snapshot_tool = ToolDefinition(
    name="get_portfolio_snapshot",
    description="Get portfolio snapshot summary and optional risk blocks. "
                "Default returns compact summary for lower token usage; "
                "set include_positions=true to include full position details.",
    parameters=[
        ToolParameter(
            name="account_id",
            type="integer",
            description="Optional account id; omit to use all active accounts.",
            required=False,
            default=None,
        ),
        ToolParameter(
            name="cost_method",
            type="string",
            description="Cost method: fifo or avg (default: fifo).",
            required=False,
            default="fifo",
            enum=["fifo", "avg"],
        ),
        ToolParameter(
            name="include_positions",
            type="boolean",
            description="Whether to include full positions in snapshot output (default: false).",
            required=False,
            default=False,
        ),
        ToolParameter(
            name="include_risk",
            type="boolean",
            description="Whether to include risk summary block (default: true).",
            required=False,
            default=True,
        ),
        ToolParameter(
            name="as_of",
            type="string",
            description="Optional snapshot date in YYYY-MM-DD format (default: today).",
            required=False,
            default=None,
        ),
    ],
    handler=_handle_get_portfolio_snapshot,
    category="data",
    policy=_PORTFOLIO_READ_POLICY,
)


# ============================================================
# Export all data tools
# ============================================================

ALL_DATA_TOOLS = [
    get_realtime_quote_tool,
    get_daily_history_tool,
    get_chip_distribution_tool,
    get_analysis_context_tool,
    get_stock_info_tool,
    get_portfolio_snapshot_tool,
]


# ============================================================
# get_capital_flow
# ============================================================

def _handle_get_capital_flow(stock_code: str) -> dict:
    """Get main-force capital flow data for a stock."""
    manager = _get_fetcher_manager()
    try:
        ctx = manager.get_capital_flow_context(stock_code)
    except Exception as exc:
        logger.warning("get_capital_flow failed for %s: %s", stock_code, exc)
        return {
            "stock_code": stock_code,
            "status": "error",
            "error": f"capital flow fetch failed: {exc}",
        }

    status = ctx.get("status", "failed")
    if status == "not_supported":
        return {
            "stock_code": stock_code,
            "status": "not_supported",
            "stock_flow_status": "not_supported",
            "note": "Capital flow data is only available for A-share stocks (not ETFs/indices).",
        }

    data = ctx.get("data", {})
    stock_flow = data.get("stock_flow") or {}
    metadata = data.get("stock_flow_metadata") or {}
    sector_rankings = data.get("sector_rankings") or {}
    errors = ctx.get("errors") or []

    return {
        "stock_code": stock_code,
        "status": status,
        "main_net_inflow": stock_flow.get("main_net_inflow"),
        "inflow_5d": stock_flow.get("inflow_5d"),
        "inflow_10d": stock_flow.get("inflow_10d"),
        "inflow_20d": stock_flow.get("inflow_20d"),
        "trade_date": metadata.get("trade_date", stock_flow.get("date")),
        "as_of": metadata.get("as_of"),
        "as_of_precision": metadata.get("as_of_precision"),
        "timezone": metadata.get("timezone"),
        "market": metadata.get("market"),
        "market_code": metadata.get("market_code"),
        "security_code": metadata.get("security_code"),
        "source": metadata.get("source"),
        "source_url": metadata.get("source_url"),
        "amount_unit": metadata.get("amount_unit"),
        "data_mode": metadata.get("data_mode"),
        "window_status": stock_flow.get("window_status", {}),
        "stock_flow_status": data.get("stock_flow_status", status),
        "sector_flow_status": data.get("sector_flow_status", "unknown"),
        "stock_flow_diagnostics": data.get("stock_flow_diagnostics", {}),
        "sector_rankings": {
            "top_inflow_sectors": sector_rankings.get("top", [])[:3],
            "top_outflow_sectors": sector_rankings.get("bottom", [])[:3],
        },
        "errors": errors,
    }


get_capital_flow_tool = ToolDefinition(
    name="get_capital_flow",
    description=(
        "Get main-force (主力) capital flow data for an A-share stock. "
        "Returns the latest available historical daily net inflow, 5/10/20-session totals when complete, "
        "data date and source, and separate sector-level capital flow rankings. "
        "Only supported for A-share individual stocks (not ETFs, indices, HK, or US stocks)."
    ),
    parameters=[
        ToolParameter(
            name="stock_code",
            type="string",
            description="A-share stock code, e.g., '600519'",
        ),
    ],
    handler=_handle_get_capital_flow,
    category="data",
    policy=_MARKET_DATA_STOCK_POLICY,
)


ALL_DATA_TOOLS.append(get_capital_flow_tool)


# ============================================================
# get_margin_data
# ============================================================

def _handle_get_margin_data(stock_code: str, trade_date: str = None) -> dict:
    """Get margin trading (融资融券) data for a stock."""
    manager = _get_fetcher_manager()
    try:
        ctx = (manager.get_margin_context(stock_code) if trade_date is None
               else manager.get_margin_context(stock_code, trade_date=trade_date))
    except Exception as exc:
        logger.warning("get_margin_data failed for %s: %s", stock_code, exc)
        return {
            "stock_code": stock_code,
            "status": "error",
            "error": f"margin data fetch failed: {exc}",
        }

    status = ctx.get("status", "not_supported")
    if status == "not_supported" and trade_date is None:
        return {
            "stock_code": stock_code,
            "status": "not_supported",
            "note": "The undated margin lookup supports A-share stocks.",
        }

    data = ctx.get("data", {})
    margin = data.get("margin") or {}
    errors = ctx.get("errors") or []
    dated = {k: data[k] for k in ("requested_date", "trade_date", "source", "source_url", "fetched_at", "market",
                                   "mode", "units", "security_type", "reason", "http_status", "exception_type",
                                   "cooldown_until_epoch", "request_count", "shared_failure_replayed",
                                   "shared_cache", "workbook_sha256") if k in data}
    if trade_date is not None:
        dated.update(source_chain=ctx.get("source_chain") or [],
                     **{k: margin.get(k) for k in ("rzche", "rqyl", "rqchl")})

    return {
        **dated,
        "stock_code": stock_code,
        "status": status,
        "rzye": margin.get("rzye"),       # 融资余额
        "rqye": margin.get("rqye"),       # 融券余额
        "rzrqye": margin.get("rzrqye"),   # 融资融券余额
        "rzmre": margin.get("rzmre"),     # 融资买入额
        "rqmcl": margin.get("rqmcl"),     # 融券卖出量
        "errors": errors,
    }


get_margin_data_tool = ToolDefinition(
    name="get_margin_data",
    description=(
        "Get margin trading (融资融券) data for an A-share stock. "
        "Returns margin buying balance (融资余额), short selling balance (融券余额), "
        "total margin balance (融资融券余额), margin buying amount (融资买入额), "
        "and short selling volume (融券卖出量). "
        "For an exchange-published historical observation, pass trade_date and a market-qualified code "
        "(600519.SH or 159915.SZ). This route supports eligible Shanghai and Shenzhen A-shares and ETFs "
        "with the corresponding optional exchange capability. Missing fields remain null. "
        "The undated route supports A-share stocks."
    ),
    parameters=[
        ToolParameter(
            name="stock_code",
            type="string",
            description="A-share code or, for a dated query, exchange-qualified stock or ETF code",
        ),
        ToolParameter("trade_date", "string", "Optional historical trade date (YYYY-MM-DD)", required=False),
    ],
    handler=_handle_get_margin_data,
    category="data",
    policy=replace(_MARKET_DATA_CACHE_POLICY, supported_asset_types=("stock",)),
)


ALL_DATA_TOOLS.append(get_margin_data_tool)


def _handle_get_quarterly_financial_indicators(stock_code: str, year: int, quarter: int) -> dict:
    try:
        return _get_fetcher_manager().get_quarterly_financial_indicators(stock_code, year, quarter)
    except ValueError:
        return {"stock_code": stock_code, "status": "error", "reason": "invalid_report_year_or_quarter"}
    except Exception as exc:
        logger.warning("BaoStock report lookup failed for %s (%s)", stock_code, type(exc).__name__)
        return {"stock_code": stock_code, "status": getattr(exc, "status", "error"),
                "reason": getattr(exc, "reason", "quarterly_fetch_failed")}


get_quarterly_financial_indicators_tool = ToolDefinition(
    name="get_quarterly_financial_indicators",
    description=(
        "Get BaoStock historical quarterly financial indicators for a specified report period for an SSE/SZSE "
        "A-share. Returns the latest provider revision, publication dates, units and missing fields. "
        "This covers selected profitability, balance and cash-flow ratios and numbers. "
        "Requires the optional local baostock_quarterly workspace capability."
    ),
    parameters=[
        ToolParameter("stock_code", "string", "Market-qualified A-share code, e.g. '600519.SH'"),
        ToolParameter("year", "integer", "Report year, from 2007"),
        ToolParameter("quarter", "integer", "Report quarter, from 1 through 4"),
    ],
    handler=_handle_get_quarterly_financial_indicators,
    category="data",
)


def _handle_get_valuation_history(stock_code: str, start_date: str, end_date: str,
                                  as_of: Optional[str] = None) -> dict:
    try:
        manager = _get_fetcher_manager()
        if as_of is not None:
            return manager.get_valuation_history(stock_code, start_date, end_date, as_of=as_of)
        return manager.get_valuation_history(stock_code, start_date, end_date)
    except Exception as exc:
        logger.warning("BaoStock valuation lookup failed for %s (%s)", stock_code, type(exc).__name__)
        return {"stock_code": stock_code, "status": getattr(exc, "status", "error"),
                "reason": getattr(exc, "reason", "valuation_history_fetch_failed")}


get_valuation_history_tool = ToolDefinition(
    name="get_valuation_history",
    description=(
        "Get past BaoStock PE TTM, PB MRQ, PS TTM, price-to-cash-flow TTM and turnover for an SSE/SZSE A-share "
        "over an inclusive window of up to 92 calendar days. Returns unadjusted closes, actual trading dates, "
        "units, missing field counts and the original collection time. Use actual data dates when citing it. "
        "The latest provider revision is returned and may differ from values known on each historical date. "
        "With as_of, use the local end-of-day archive for one exact date (same start and end). The result "
        "requires an observation collected by that timezone-aware cutoff and makes no provider request. "
        "Requires the optional local baostock_valuation_history workspace capability."
    ),
    parameters=[
        ToolParameter("stock_code", "string", "Market-qualified A-share code, e.g. '600519.SH'"),
        ToolParameter("start_date", "string", "First date (YYYY-MM-DD, inclusive)"),
        ToolParameter("end_date", "string", "Last date (YYYY-MM-DD, inclusive, before today in China)"),
        ToolParameter("as_of", "string", "Optional archive cutoff, e.g. 2026-12-06T17:00:00+08:00",
                      required=False),
    ],
    handler=_handle_get_valuation_history,
    category="data",
)


def _handle_get_historical_minute_bars(stock_code: str, end_date: str, start_date: Optional[str] = None,
                                      period: int = 5, count: int = 48) -> dict:
    try:
        return _get_fetcher_manager().get_historical_minute_bars(stock_code, start_date, end_date, period, count)
    except ValueError:
        return {"stock_code": stock_code, "status": "error", "reason": "invalid_historical_minute_request"}
    except Exception as exc:
        logger.warning("BaoStock historical minutes failed for %s (%s)", stock_code, type(exc).__name__)
        return {"stock_code": stock_code, "status": getattr(exc, "status", "error"),
                "reason": getattr(exc, "reason", "historical_minute_fetch_failed"),
                **getattr(exc, "details", {})}


get_historical_minute_bars_tool = ToolDefinition(
    name="get_historical_minute_bars",
    description=(
        "Get BaoStock unadjusted minute OHLCV for an SSE/SZSE A-share in a specified past date window "
        "(at most 180 calendar days). The eligible dates end before today in China. "
        "Returns up to count records at 5, 15, 30 or 60 minute resolution, with actual cutoff, timestamp, "
        "volume in shares, value in CNY, and session coverage. Use solely as historical data. "
        "Requires the optional local baostock_history_minute workspace capability."
    ),
    parameters=[
        ToolParameter("stock_code", "string", "Market-qualified A-share code, e.g. '600519.SH'"),
        ToolParameter("end_date", "string", "Last date (YYYY-MM-DD, inclusive, before today in China)"),
        ToolParameter("start_date", "string", "Optional first date (YYYY-MM-DD, inclusive); omit for a recent tail",
                      required=False),
        ToolParameter("period", "integer", "Minutes per bar (5, 15, 30 or 60)", required=False, default=5),
        ToolParameter("count", "integer", "Maximum returned records (1–320)", required=False, default=48),
    ],
    handler=_handle_get_historical_minute_bars,
    category="data",
)


def _handle_get_archived_security_snapshot(stock_code: str, trade_date: str, as_of: str, kind: str) -> dict:
    from data_provider.shared_workspace import shared_enabled, workspace_module

    if not shared_enabled("tdx_archived_security"):
        return {"status": "not_enabled", "reason": "tdx_archived_security_disabled", "upstream_calls": 0}
    try:
        archive = workspace_module("stock_data_shared.security_history")
        return archive.archived_security(stock_code, trade_date, as_of, kind)
    except Exception as exc:
        logger.warning("Archive security snapshot failed (%s)", type(exc).__name__)
        return {"status": "error", "reason": getattr(exc, "reason", "security_archive_unavailable"),
                "upstream_calls": 0}


get_archived_security_snapshot_tool = ToolDefinition(
    name="get_archived_security_snapshot",
    description=(
        "Read dated evidence from TDX, issuer disclosures, exchange yearbooks and archived BaoStock flags. "
        "Returns unadjusted OHLC, reference close and units when a trade is verified, plus date-effective "
        "master facts and exact A-share capitalization where known. Use the reported observation date "
        "and evidence availability time. A historical_status partial result contains dated status evidence "
        "with no verified price bar. Treat BaoStock flags as provider observations. A zero-volume "
        "observation alone does not establish suspension. "
        "No market data service is called. Requires the optional tdx_archived_security workspace capability."
    ),
    parameters=[
        ToolParameter("stock_code", "string", "Six digits with exchange suffix, e.g. '600519.SH' or '920045.BJ'"),
        ToolParameter("trade_date", "string", "Requested historical date (YYYY-MM-DD)"),
        ToolParameter("as_of", "string", "Evidence cutoff (ISO datetime with offset, e.g. 2026-12-06T12:00:00+08:00)"),
        ToolParameter("kind", "string", "Security type; required to distinguish overlapping codes",
                      enum=["a_share", "etf", "index"]),
    ],
    handler=_handle_get_archived_security_snapshot,
    category="data",
)
