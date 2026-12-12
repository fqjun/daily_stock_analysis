"""Project market-tool metadata into decision dashboards and Markdown reports."""

from datetime import date, datetime
import json
import re


EVIDENCE_KEY = "market_data_evidence"
_LABELS = {
    "get_realtime_quote": ("行情快照", "Quote snapshot"),
    "get_daily_history": ("历史日线", "Daily bars"),
    "get_archived_security_snapshot": ("单证券盘后归档", "Archived security"),
    "get_postclose_market_session": ("市场盘后归档", "Archived market session"),
    "get_active_turnover_session": ("活跃流通市值", "Active tradable capitalization"),
    "get_archived_dividend_spread": ("红利股债利差", "Dividend yield spread"),
    "get_archived_etf_snapshot": ("ETF份额与净值", "ETF shares and NAV"),
    "get_margin_data": ("\u878d\u8d44\u878d\u5238", "Margin trading"),
    "get_capital_flow": ("个股资金流", "Stock capital flow"),
    "get_historical_minute_bars": ("历史分钟线", "Historical minute bars"),
    "get_valuation_history": ("历史估值", "Historical valuation"),
    "get_quarterly_financial_indicators": ("季度财务指标", "Quarterly financial indicators"),
    "search_stock_news": ("资讯检索", "News search"),
}
_DISPLAY_FIELDS = ("security", "status", "source", "mode", "basis", "data_time", "price_unit", "volume_unit",
                   "amount_unit", "yield_unit", "spread_unit", "shares_unit", "shares_display_increment", "nav_unit",
                   "estimated_net_assets_unit",
                   "adjustment", "reason", "observed_at", "shares_observed_at", "nav_observed_at", "archive_sha256",
                   "requested_date", "requested_cutoff",
                   "cache", "fallback_reason")
_TIMES = {"data_time", "observed_at", "requested_date", "requested_cutoff", "shares_observed_at", "nav_observed_at"}


def _token(value):
    return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", value) else None


def _iso(value):
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        try:
            return datetime.fromisoformat(value).isoformat()
        except ValueError:
            return None


def _dict(value):
    return value if isinstance(value, dict) else {}


def _evidence(tool, data):
    stock_flow = tool == "get_capital_flow"
    archived = tool == "get_archived_security_snapshot"
    archived_valuation = tool == "get_valuation_history" and data.get("basis") == "native_close_archive"
    active_turnover = tool == "get_active_turnover_session"
    dividend_spread = tool == "get_archived_dividend_spread"
    etf_snapshot = tool == "get_archived_etf_snapshot"
    market_session = tool == "get_postclose_market_session" or active_turnover or dividend_spread or etf_snapshot
    market_pb = tool == "get_postclose_market_session" and data.get("basis") in ("market_pb", "market_pb_monthly")
    market_cap = tool == "get_postclose_market_session" and data.get("basis") in ("exchange_year_end_cap", "float_cap_turnover")
    breadth = tool == "get_postclose_market_session" and data.get("basis") == "right_side_breadth"
    dated_market_session = market_pb or market_cap or breadth or dividend_spread or etf_snapshot or (
        tool == "get_postclose_market_session" and (
            data.get("basis") == "industry_concentration"
            or (data.get("basis") == "postclose" and data.get("as_of") is not None)
        )
    )
    bar = _dict(data.get("bar"))
    metadata = _dict(data.get("market_data"))
    units = _dict(bar.get("units") or data.get("units") or metadata.get("units"))
    observed = _iso(data.get("package_ingested_at") or data.get("fetched_at") or metadata.get("fetched_at"))
    actual = _iso(data.get("as_of") or data.get("trade_date") or data.get("data_end")
                  or data.get("report_period") or data.get("actual_end"))
    if active_turnover or dated_market_session:
        observed = _iso(data.get("known_at"))
    if archived_valuation:
        observed = _iso(data.get("known_at"))
        actual = _iso(data.get("data_end")) if observed else None
    if archived or market_session:
        # A requested date or cutoff is input. It cannot timestamp missing data.
        has_observation = data.get("package_sha256") if market_session else data.get("observation")
        if market_pb or market_cap or breadth or dividend_spread or etf_snapshot:
            has_observation = observed
        actual = _iso(data.get("date")) if has_observation else None
        if archived and data.get("mode") == "historical_status" and data.get("reason") == "security_status_only":
            observed = _iso(data.get("status_known_at"))
            actual = _iso(data.get("date")) if observed else None
    if tool == "search_stock_news":
        results = data.get("results")
        dates = (_iso(_dict(row).get("published_date")) for row in (results if isinstance(results, list) else ()))
        actual = max((value[:10] for value in dates if value), default=None)
    status = _token(data.get("stock_flow_status") if stock_flow else data.get("status"))
    if not status:
        if data.get("timeout") is True:
            status = "timeout"
        elif data.get("error") or data.get("success") is False:
            status = "error"
        elif tool == "search_stock_news" and data.get("success") is True:
            status = "ok" if data.get("results_count") else "no_data"
        elif data.get("price") is not None or data.get("actual_records"):
            status = "ok"
        else:
            status = "unknown"
    mode = _token(data.get("data_mode") or data.get("mode") or metadata.get("data_mode"))
    diagnostics = _dict(data.get("stock_flow_diagnostics")) if stock_flow else {}
    reason = _token(data.get("reason") or diagnostics.get("reason"))
    if archived:
        master = _dict(data.get("verified_master"))
        listing = _dict(master.get("listed"))
        suspension = _dict(master.get("suspended"))
        if listing.get("status") == "known" and listing.get("value") is False:
            observed = _iso(listing.get("known_at")) or observed
            if _dict(data.get("observation")).get("trade_observation") == "traded":
                status, reason = "conflict", "listing_status_trade_conflict"
            else:
                reason = "confirmed_not_listed"
        elif suspension.get("status") == "known" and suspension.get("value") is True:
            observed = _iso(suspension.get("known_at")) or observed
            if _dict(data.get("observation")).get("trade_observation") == "traded":
                status, reason = "conflict", "suspension_trade_conflict"
            else:
                reason = "confirmed_suspension"
    shared_cache = _dict(data.get("shared_cache") or metadata.get("shared_cache"))
    cache_hit = data.get("cache_hit") is True or shared_cache.get("hit") is True
    cache = "stale" if data.get("stale") is True or status == "stale" else "hit" if cache_hit else None
    source = data.get("source") or data.get("provider")
    if source == "db_cache":
        source = metadata.get("source") or metadata.get("provider") or source
    if tool == "get_realtime_quote" and source == "tencent":
        provenance = _dict(data.get("provenance"))
        observed = observed or _iso(provenance.get("collected_at"))
        if provenance.get("cache_hit") is True:
            cache = "hit"
        if provenance.get("snapshot_date_status") == "previous_date" and status == "ok":
            status, reason = "stale", "previous_trade_date"
    if tool == "get_realtime_quote" and status == "ok" and not actual:
        mode, reason = "snapshot", "timestamp_unverified"

    etf_sources = _dict(data.get("sources")) if etf_snapshot else {}
    return {k: v for k, v in {
        "tool": tool, "status": status, "source": _token(source),
        "security": _token(data.get("stock_code") or data.get("code") or data.get("security_code")),
        "mode": mode, "basis": _token(data.get("basis")) if (
            market_pb or market_cap or dividend_spread or archived_valuation
        ) else None,
        "data_time": actual, "observed_at": observed,
        "requested_date": (_iso(data.get("date")) if archived or market_session else
                           _iso(data.get("end_date")) if archived_valuation else
                           _iso(data.get("requested_date")) if tool == "get_margin_data" else None),
        "requested_cutoff": _iso(data.get("as_of")) if (
            archived or active_turnover or dated_market_session or archived_valuation
        ) else None,
        "price_unit": _token(units.get("price") or data.get("close_unit")),
        "volume_unit": _token(units.get("volume") or data.get("volume_unit")),
        "amount_unit": _token(units.get("amount") or units.get("capitalization") or data.get("amount_unit")
                              or ("CNY" if market_session and data.get("amount_cny") is not None else None)),
        "yield_unit": _token(units.get("yield")) if dividend_spread else None,
        "spread_unit": _token(units.get("spread")) if dividend_spread else None,
        "shares_unit": _token(units.get("shares")) if etf_snapshot else None,
        "shares_display_increment": _token(str(data.get("shares_display_increment", ""))) if etf_snapshot else None,
        "nav_unit": _token(units.get("nav")) if etf_snapshot else None,
        "estimated_net_assets_unit": _token(units.get("estimated_net_assets")) if etf_snapshot else None,
        "shares_observed_at": _iso(_dict(etf_sources.get("shares")).get("observed_at")),
        "nav_observed_at": _iso(_dict(etf_sources.get("nav")).get("observed_at")),
        "archive_sha256": _token(data.get("archive_sha256")) if etf_snapshot else None,
        "adjustment": _token(bar.get("adjustment") or data.get("adjustment")
                             or data.get("price_adjustment") or metadata.get("adjustment")),
        "reason": reason, "cache": cache,
        "fallback_reason": _token(data.get("fallback_reason") or metadata.get("fallback_reason")),
    }.items() if v is not None}


def collect_market_data_evidence(messages):
    """Read only allowlisted tool results, preserving their original states."""
    evidence = []
    seen = set()
    for message in messages or ():
        if not isinstance(message, dict):
            continue
        tool = str(message.get("name") or "").rsplit(":", 1)[-1]
        if message.get("role") != "tool" or tool not in _LABELS:
            continue
        try:
            data = json.loads(message.get("content", ""))
        except (TypeError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        row = _evidence(tool, data)
        key = tuple(row.items())
        if key not in seen:
            evidence.append(row)
            seen.add(key)
    return evidence


def merge_stage_evidence(evidence, rows, stage):
    """Combine completed tool results and record all stages that observed each result."""
    def key(row):
        return tuple(sorted((field, value) for field, value in row.items() if field != "stages"))

    merged = {key(row): {**row, "stages": list(row["stages"])} for row in evidence}
    for row in rows:
        existing = merged.setdefault(key(row), {**row, "stages": []})
        if stage not in existing["stages"]:
            existing["stages"].append(stage)
    return list(merged.values())


def attach_market_data_evidence(dashboard, evidence):
    """Populate the report from observed tool results, replacing any authored copy."""
    dashboard.pop(EVIDENCE_KEY, None)
    nested = dashboard.get("dashboard")
    target = nested if isinstance(nested, dict) else dashboard
    target.pop(EVIDENCE_KEY, None)
    if evidence:
        target[EVIDENCE_KEY] = evidence


def public_market_data_evidence(snapshot):
    """Read only display-safe evidence from a dashboard or a stored report."""
    payload = _dict(snapshot)
    dashboard = _dict(payload.get("dashboard"))
    rows = dashboard.get(EVIDENCE_KEY) if EVIDENCE_KEY in dashboard else payload.get(EVIDENCE_KEY)
    if not isinstance(rows, list):
        return []
    evidence = []
    for row in rows:
        row = _dict(row)
        tool, status = _token(row.get("tool")), _token(row.get("status"))
        if tool not in _LABELS or not status:
            continue
        entry = {"tool": tool, "status": status}
        for key in _DISPLAY_FIELDS:
            if key == "status":
                continue
            value = _iso(row.get(key)) if key in _TIMES else _token(row.get(key))
            if value:
                entry[key] = value
        if isinstance(stages := row.get("stages"), list):
            labels = list(dict.fromkeys(label for stage in stages if (label := _token(stage))))
            if labels:
                entry["stages"] = labels
        evidence.append(entry)
    return evidence


def append_market_data_evidence(report, results, language):
    """Append the compact evidence section shared by both Markdown renderers."""
    index = int(language == "en")
    lines = []
    for result in results:
        entries = []
        for row in public_market_data_evidence(getattr(result, "dashboard", None)):
            parts = [f"`{key}={row[key]}`" for key in _DISPLAY_FIELDS if key in row]
            if stages := row.get("stages"):
                parts.append(f"`stages={'/'.join(stages)}`")
            entries.append(f"- {_LABELS[row['tool']][index]} · " + " · ".join(parts))
        if entries:
            lines.extend(["", f"### {_token(getattr(result, 'code', None)) or '—'}", "", *entries])
    if not lines:
        return report
    heading = "Market data evidence" if index else "行情与数据证据"
    return report.rstrip() + f"\n\n## {heading}\n" + "\n".join(lines)
