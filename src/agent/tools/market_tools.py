# -*- coding: utf-8 -*-
"""
Market tools — wraps DataFetcherManager market-level methods as agent tools.

Tools:
- get_market_indices: major market index data
- get_sector_rankings: sector performance rankings
"""

import logging

from src.agent.tools.registry import ToolParameter, ToolDefinition, ToolPolicy

logger = logging.getLogger(__name__)

_MARKET_READ_POLICY = ToolPolicy.declared(
    read_only=True,
    side_effects=["network_read"],
    permissions=["market_data:read"],
)
_ARCHIVE_READ_POLICY = ToolPolicy.declared(
    read_only=True,
    side_effects=["file_read"],
    permissions=["market_data:read"],
)


def _get_fetcher_manager():
    """Lazy import to avoid circular deps."""
    from data_provider import DataFetcherManager
    return DataFetcherManager()


# ============================================================
# get_market_indices
# ============================================================

def _handle_get_market_indices(region: str = "cn") -> dict:
    """Get major market indices."""
    manager = _get_fetcher_manager()
    indices = manager.get_main_indices(region=region)

    if not indices:
        return {"error": f"No market index data available for region '{region}'"}

    return {
        "region": region,
        "indices_count": len(indices),
        "indices": indices,
    }


get_market_indices_tool = ToolDefinition(
    name="get_market_indices",
    description="Get major market indices (e.g., Shanghai Composite, Shenzhen Component, "
                "CSI 300 for China; S&P 500, Nasdaq, Dow for US). Provides market overview.",
    parameters=[
        ToolParameter(
            name="region",
            type="string",
            description="Market region: 'cn' for China A-shares, 'hk' for Hong Kong, 'us' for US stocks (default: 'cn')",
            required=False,
            default="cn",
            enum=["cn", "hk", "us"],
        ),
    ],
    handler=_handle_get_market_indices,
    category="market",
    policy=_MARKET_READ_POLICY,
)


# ============================================================
# get_sector_rankings
# ============================================================

def _handle_get_sector_rankings(top_n: int = 10) -> dict:
    """Get sector performance rankings."""
    manager = _get_fetcher_manager()
    result = manager.get_sector_rankings(n=top_n)

    if result is None:
        return {"error": "No sector ranking data available"}

    # get_sector_rankings returns Tuple[List[Dict], List[Dict]]
    # (top_sectors, bottom_sectors)
    if isinstance(result, tuple) and len(result) == 2:
        top_sectors, bottom_sectors = result
        return {
            "top_sectors": top_sectors,
            "bottom_sectors": bottom_sectors,
        }
    elif isinstance(result, list):
        return {"sectors": result}
    else:
        return {"data": str(result)}


get_sector_rankings_tool = ToolDefinition(
    name="get_sector_rankings",
    description="Get sector/industry performance rankings. Returns top N and bottom N "
                "sectors by daily change percentage. Useful for sector rotation analysis.",
    parameters=[
        ToolParameter(
            name="top_n",
            type="integer",
            description="Number of top/bottom sectors to return (default: 10)",
            required=False,
            default=10,
        ),
    ],
    handler=_handle_get_sector_rankings,
    category="market",
    policy=_MARKET_READ_POLICY,
)


def _handle_get_postclose_market_session(
    trade_date: str, scope: str = "all", basis: str = "postclose", as_of: str | None = None,
) -> dict:
    from data_provider.shared_workspace import shared_enabled, workspace_module

    if not shared_enabled("tdx_postclose_market"):
        return {"date": trade_date, "status": "not_enabled", "reason": "tdx_postclose_market_disabled"}
    try:
        archive = workspace_module("stock_data_shared.postclose")
        return archive.postclose_session(trade_date, scope, basis=basis, as_of=as_of)
    except (TypeError, ValueError):
        return {"date": trade_date, "status": "error", "reason": "invalid_postclose_request"}
    except Exception as exc:
        logger.warning("Post-close market archive read failed (%s)", type(exc).__name__)
        return {"date": trade_date, "status": getattr(exc, "status", "error"),
                "reason": getattr(exc, "reason", "postclose_archive_unavailable")}


get_postclose_market_session_tool = ToolDefinition(
    name="get_postclose_market_session",
    description=(
        "Read the locally archived TDX post-close A-share session for an exact trading date in Shanghai, "
        "Shenzhen and Beijing. Returns gainers, decliners, turnover in CNY, turnover concentration and "
        "MA20 participation with the underlying sample size. In the all scope, shows the verified turnover "
        "comparison and modeled limit candidates if available from the same post-close package. "
        "An independent_temperature with status ok is a historical four-component score on a 0 to 100 scale. "
        "Supply a timezone-aware as_of for point-in-time post-close counts, MA20, turnover comparison, modeled "
        "limit candidates and independent temperature. Each measure requires its own dated inputs. "
        "The highest modeled streak is a lower bound when some candidates are unresolved. "
        "Select basis industry_concentration with a timezone-aware as_of for the CAPCO industry turnover "
        "CR3 bounds, classified turnover and coverage of the exact observed date. This basis includes ST "
        "and uses the turnover of unclassified securities in the denominator. "
        "Select basis market_pb with a timezone-aware as_of for the archived SH/SZ ordinary A-share median "
        "of positive PB on traded securities. A five-year percentile requires every expected session "
        "to be present and observed by that cutoff. "
        "Select basis market_pb_monthly with a timezone-aware as_of for a separate public monthly PB series. "
        "It uses 60 complete month ends and has no verified constituent list or ST exclusion. "
        "Select basis right_side_breadth with an explicit sh_sz or bj scope and a timezone-aware as_of "
        "for archived right-side counts and their warmed-up traded denominator. The Beijing scope is the "
        "observed listing directory cohort. "
        "Select exchange_year_end_cap for published total and tradable capitalization concentration from yearbooks, "
        "or float_cap_turnover for explicitly labeled turnover-implied ranges. These two bases use sh_sz, sh or sz. "
        "Use this as historical context and respect missing fields. The package acquisition timestamp "
        "identifies when the raw package was locally archived. No market data service is called. "
        "Requires the optional tdx_postclose_market workspace capability."
    ),
    parameters=[
        ToolParameter("trade_date", "string", "Exact archived trading date (YYYY-MM-DD)"),
        ToolParameter("scope", "string", "A-share scope for the selected basis. For capitalization use sh_sz, sh or sz.",
                      enum=["all", "without_st", "sh_sz", "bj", "sh", "sz"],
                      required=False, default="all"),
        ToolParameter("basis", "string", "Archived market counts, industry CR3, daily or monthly PB, or right-side breadth",
                      enum=["postclose", "industry_concentration", "market_pb", "market_pb_monthly",
                            "right_side_breadth", "exchange_year_end_cap", "float_cap_turnover"],
                      required=False, default="postclose"),
        ToolParameter("as_of", "string", "ISO timestamp with timezone for point-in-time lookup, required for other bases.",
                      required=False),
    ],
    handler=_handle_get_postclose_market_session,
    category="market",
    policy=_ARCHIVE_READ_POLICY,
)


def _handle_get_archived_dividend_spread(
    index_code: str, trade_date: str, as_of: str, start_date: str | None = None, basis: str = "official_dp2",
) -> dict:
    from data_provider.shared_workspace import shared_enabled, workspace_module

    identity = {"code": index_code, "date": trade_date, "as_of": as_of}
    if not shared_enabled("tdx_postclose_market"):
        return {**identity, "status": "not_enabled", "reason": "tdx_postclose_market_disabled"}
    try:
        archive = workspace_module("stock_data_shared.postclose")
        return archive.archived_dividend_spread(index_code, trade_date, as_of, start_date=start_date, basis=basis)
    except (TypeError, ValueError):
        return {**identity, "status": "error", "reason": "invalid_official_dividend_spread_request"}
    except Exception as exc:
        logger.warning("Official dividend spread archive read failed (%s)", type(exc).__name__)
        return {**identity, "status": getattr(exc, "status", "error"),
                "reason": getattr(exc, "reason", "official_dividend_spread_archive_unavailable")}


get_archived_dividend_spread_tool = ToolDefinition(
    name="get_archived_dividend_spread",
    description=(
        "Read the archived official CSI D/P2 dividend yield and ChinaBond 10-year treasury yield "
        "for the same exact trading date, with the difference in percentage points. "
        "For a separate longer series, explicitly select implied_estimate, derived from CSI price and gross-return "
        "index closes over a complete 12-month window. An estimate is labeled and never fills missing official D/P2. "
        "An optional start_date lists only paired observations known by as_of through trade_date. "
        "A missing end date keeps its own missing status. This tool uses local archives with zero supplier requests."
    ),
    parameters=[
        ToolParameter("index_code", "string", "CSI index code", enum=["000922", "H30269"]),
        ToolParameter("trade_date", "string", "Exact trading date or end of the requested window (YYYY-MM-DD)"),
        ToolParameter("as_of", "string", "Observation cutoff as an ISO 8601 timestamp with timezone"),
        ToolParameter("start_date", "string", "Optional inclusive start of the observed window (YYYY-MM-DD)",
                      required=False),
        ToolParameter("basis", "string", "Official D/P2 or the separate 12-month estimated dividend yield.",
                      enum=["official_dp2", "implied_estimate"], required=False, default="official_dp2"),
    ],
    handler=_handle_get_archived_dividend_spread,
    category="market",
    policy=_ARCHIVE_READ_POLICY,
)


def _handle_get_archived_etf_snapshot(stock_code: str, trade_date: str, as_of: str) -> dict:
    from data_provider.shared_workspace import shared_enabled, workspace_module

    identity = {"code": stock_code, "date": trade_date, "as_of": as_of, "upstream_calls": 0}
    if not shared_enabled("tdx_postclose_market"):
        return {**identity, "status": "not_enabled", "reason": "tdx_postclose_market_disabled"}
    try:
        archive = workspace_module("stock_data_shared.etf_snapshot")
        return archive.archived_etf_snapshot(stock_code, trade_date, as_of)
    except (TypeError, ValueError):
        return {**identity, "status": "error", "reason": "invalid_official_etf_snapshot_request"}
    except Exception as exc:
        logger.warning("Official ETF snapshot archive read failed (%s)", type(exc).__name__)
        return {**identity, "status": getattr(exc, "status", "error"),
                "reason": getattr(exc, "reason", "official_etf_snapshot_archive_unavailable")}


get_archived_etf_snapshot_tool = ToolDefinition(
    name="get_archived_etf_snapshot",
    description=(
        "Read same-day exchange displayed shares and fund-manager unit NAV for the Harvest CSI 300 ETF "
        "(159919.SZ, 21 sessions November 6 to December 4, 2026) and the ChinaAMC CSI 300 ETF "
        "(510330.SH, 10 sessions November 6 to 19, 2026). Each source must have been observed by the cutoff. "
        "Only dates with verified row-level provenance can return values. Displayed shares are in units "
        "of 10,000 to two decimal places (100 shares). Estimated net assets multiply the displayed shares "
        "by disclosed unit NAV. Cumulative NAV is returned where independently linked. Includes timestamps, "
        "source URLs and digests. This historical tool makes zero supplier requests."
    ),
    parameters=[
        ToolParameter("stock_code", "string", "Qualified ETF code: 159919.SZ or 510330.SH"),
        ToolParameter("trade_date", "string", "Exact trading date (YYYY-MM-DD)"),
        ToolParameter("as_of", "string", "Observation cutoff as an ISO 8601 timestamp with timezone"),
    ],
    handler=_handle_get_archived_etf_snapshot,
    category="market",
    policy=_ARCHIVE_READ_POLICY,
)


def _handle_get_active_turnover_session(trade_date: str, as_of: str, scope: str = "sz", basis: str = "yearbook") -> dict:
    from data_provider.shared_workspace import shared_enabled, workspace_module

    if not shared_enabled("tdx_postclose_market"):
        return {"date": trade_date, "scope": scope, "status": "not_enabled", "reason": "tdx_postclose_market_disabled"}
    try:
        archive = workspace_module("stock_data_shared.postclose")
        return archive.active_turnover_session(trade_date, as_of, scope, basis=basis)
    except (TypeError, ValueError):
        return {"date": trade_date, "scope": scope, "status": "error", "reason": "invalid_active_turnover_request"}
    except Exception as exc:
        logger.warning("Active turnover archive read failed (%s)", type(exc).__name__)
        return {"date": trade_date, "scope": scope, "status": getattr(exc, "status", "error"),
                "reason": getattr(exc, "reason", "active_turnover_archive_unavailable")}


get_active_turnover_session_tool = ToolDefinition(
    name="get_active_turnover_session",
    description=(
        "Read independent historical A-share turnover activity for an exact audited session. The default "
        "yearbook basis uses reported tradable capitalization with official post-close quotes. The optional "
        "turnover_estimate basis uses ranges implied by provider turnover and applies only to reconciled "
        "traded securities. The bse_directory_estimate basis requires scope bj and uses the next day's Beijing "
        "directory shares with same-day trading; share effective dates are unverified. No supplier is called."
    ),
    parameters=[
        ToolParameter("trade_date", "string", "Exact audited trading date (YYYY-MM-DD)"),
        ToolParameter("as_of", "string", "Observation cutoff as ISO 8601 with timezone"),
        ToolParameter("scope", "string", "Exchange scope (Beijing requires bse_directory_estimate)",
                      enum=["sh", "sz", "sh_sz", "bj"],
                      required=False, default="sz"),
        ToolParameter("basis", "string", "Reported yearbook values, turnover-implied sample, or Beijing directory estimate",
                      enum=["yearbook", "turnover_estimate", "bse_directory_estimate"],
                      required=False, default="yearbook"),
    ],
    handler=_handle_get_active_turnover_session,
    category="market",
    policy=_ARCHIVE_READ_POLICY,
)


ALL_MARKET_TOOLS = [
    get_market_indices_tool,
    get_sector_rankings_tool,
]
