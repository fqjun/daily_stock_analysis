# -*- coding: utf-8 -*-
"""
AkShare fundamental adapter (fail-open).

This adapter intentionally uses capability probing against multiple AkShare
endpoint candidates. It should never raise to caller; partial data is allowed.
"""

from __future__ import annotations

import logging
import re
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd
import requests

logger = logging.getLogger(__name__)

_DIVIDEND_KEYWORD_MAP: Dict[str, List[str]] = {
    "per_share": [
        "每股派息",
        "每股现金红利",
        "每股分红",
        "每股派现",
        "派现(元/股)",
        "派息(元/股)",
        "税前派息(元/股)",
        "现金分红(税前)",
    ],
    "plan_text": [
        "分配方案",
        "分红方案",
        "实施方案",
        "派息方案",
        "方案",
        "预案",
        "方案说明",
    ],
    "ex_dividend_date": ["除权除息日", "除息日", "除权日", "除权除息", "除息日期"],
    "record_date": ["股权登记日", "登记日"],
    "announce_date": ["公告日期", "公告日", "实施公告日", "预案公告日"],
    "report_date": ["报告期", "报告日期", "截止日期", "统计截止日期"],
}


def _safe_float(value: Any) -> Optional[float]:
    """Best-effort float conversion."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            return float(value)
        except (TypeError, ValueError):
            return None
    s = str(value).strip().replace(",", "").replace("%", "")
    if not s:
        return None
    try:
        return float(s)
    except (TypeError, ValueError):
        return None


def _safe_str(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _safe_datetime(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    try:
        parsed = pd.to_datetime(value)
    except Exception:
        return None
    if pd.isna(parsed):
        return None
    try:
        return parsed.to_pydatetime()
    except Exception:
        return None


def _normalize_code(raw: Any) -> str:
    s = _safe_str(raw).upper()
    if "." in s:
        s = s.split(".", 1)[0]
    s = re.sub(r"^(SH|SZ|BJ)", "", s)
    return s


def _pick_by_keywords(row: pd.Series, keywords: List[str]) -> Optional[Any]:
    """
    Return first non-empty row value whose column name contains any keyword.
    """
    for col in row.index:
        col_s = str(col)
        if any(k in col_s for k in keywords):
            val = row.get(col)
            if val is not None and str(val).strip() not in ("", "-", "nan", "None"):
                return val
    return None


def _parse_dividend_plan_to_per_share(plan_text: str) -> Optional[float]:
    """Parse per-share cash dividend from Chinese plan text."""
    text = _safe_str(plan_text)
    if not text:
        return None

    for pattern in (
        r"(?:每)?\s*10\s*股?\s*派(?:发)?\s*([0-9]+(?:\.[0-9]+)?)\s*元",
        r"10\s*派\s*([0-9]+(?:\.[0-9]+)?)\s*元",
    ):
        match = re.search(pattern, text)
        if match:
            parsed = _safe_float(match.group(1))
            if parsed is not None and parsed > 0:
                return parsed / 10.0

    match_per_share = re.search(r"每\s*股\s*派(?:发)?\s*([0-9]+(?:\.[0-9]+)?)\s*元", text)
    if match_per_share:
        parsed = _safe_float(match_per_share.group(1))
        if parsed is not None and parsed > 0:
            return parsed
    return None


def _extract_cash_dividend_per_share(row: pd.Series) -> Optional[float]:
    """Extract pre-tax cash dividend per share from a row."""
    plan_text = _safe_str(_pick_by_keywords(row, _DIVIDEND_KEYWORD_MAP["plan_text"]))
    # Keep pre-tax semantics; skip explicit after-tax plans unless pre-tax marker exists.
    if "税后" in plan_text and "税前" not in plan_text and "含税" not in plan_text:
        return None

    direct = _safe_float(_pick_by_keywords(row, _DIVIDEND_KEYWORD_MAP["per_share"]))
    if direct is not None and direct > 0:
        return direct
    return _parse_dividend_plan_to_per_share(plan_text)


def _filter_rows_by_code(df: pd.DataFrame, stock_code: str) -> pd.DataFrame:
    if df is None or df.empty:
        return pd.DataFrame()
    code_cols = [c for c in df.columns if any(k in str(c) for k in ("代码", "股票代码", "证券代码", "symbol", "ts_code"))]
    if not code_cols:
        return df

    target = _normalize_code(stock_code)
    for col in code_cols:
        try:
            series = df[col].astype(str).map(_normalize_code)
            filtered = df[series == target]
            if not filtered.empty:
                return filtered
        except Exception:
            continue
    return pd.DataFrame()


def _normalize_report_date(value: Any) -> Optional[str]:
    parsed = _safe_datetime(value)
    return parsed.date().isoformat() if parsed else None


def _build_dividend_payload(
    dividend_df: pd.DataFrame,
    stock_code: str,
    max_events: int = 5,
) -> Dict[str, Any]:
    work_df = _filter_rows_by_code(dividend_df, stock_code)
    if work_df.empty:
        return {}

    now_date = datetime.now().date()
    ttm_start_date = now_date - timedelta(days=365)
    dedupe_keys = set()
    events: List[Dict[str, Any]] = []

    for _, row in work_df.iterrows():
        if not isinstance(row, pd.Series):
            continue
        ex_dt = _safe_datetime(_pick_by_keywords(row, _DIVIDEND_KEYWORD_MAP["ex_dividend_date"]))
        record_dt = _safe_datetime(_pick_by_keywords(row, _DIVIDEND_KEYWORD_MAP["record_date"]))
        announce_dt = _safe_datetime(_pick_by_keywords(row, _DIVIDEND_KEYWORD_MAP["announce_date"]))
        event_dt = ex_dt or record_dt or announce_dt
        if event_dt is None:
            continue
        event_date = event_dt.date()
        if event_date > now_date:
            continue

        per_share = _extract_cash_dividend_per_share(row)
        if per_share is None or per_share <= 0:
            continue

        dedupe_key = (event_date.isoformat(), round(per_share, 6))
        if dedupe_key in dedupe_keys:
            continue
        dedupe_keys.add(dedupe_key)

        events.append(
            {
                "event_date": event_date.isoformat(),
                "ex_dividend_date": ex_dt.date().isoformat() if ex_dt else None,
                "record_date": record_dt.date().isoformat() if record_dt else None,
                "announcement_date": announce_dt.date().isoformat() if announce_dt else None,
                "cash_dividend_per_share": round(per_share, 6),
                "is_pre_tax": True,
            }
        )

    if not events:
        return {}

    events.sort(key=lambda item: item.get("event_date") or "", reverse=True)
    ttm_events: List[Dict[str, Any]] = []
    for item in events:
        event_dt = _safe_datetime(item.get("event_date"))
        if event_dt is None:
            continue
        event_date = event_dt.date()
        if ttm_start_date <= event_date <= now_date:
            ttm_events.append(item)

    return {
        "events": events[:max(1, max_events)],
        "ttm_event_count": len(ttm_events),
        "ttm_cash_dividend_per_share": (
            round(sum(float(item.get("cash_dividend_per_share") or 0.0) for item in ttm_events), 6)
            if ttm_events else None
        ),
        "coverage": "cash_dividend_pre_tax",
        "as_of": now_date.isoformat(),
    }


def _extract_latest_row(df: pd.DataFrame, stock_code: str) -> Optional[pd.Series]:
    """
    Select the most relevant row for the given stock.
    """
    if df is None or df.empty:
        return None

    code_cols = [c for c in df.columns if any(k in str(c) for k in ("代码", "股票代码", "证券代码", "ts_code", "symbol"))]
    target = _normalize_code(stock_code)
    if code_cols:
        for col in code_cols:
            try:
                series = df[col].astype(str).map(_normalize_code)
                matched = df[series == target]
                if not matched.empty:
                    return matched.iloc[0]
            except Exception:
                continue
        return None

    # Fallback: use latest row
    return df.iloc[0]


class AkshareFundamentalAdapter:
    """AkShare adapter for fundamentals, capital flow and dragon-tiger signals."""

    def _call_df_candidates(
        self,
        candidates: List[Tuple[str, Dict[str, Any]]],
    ) -> Tuple[Optional[pd.DataFrame], Optional[str], List[str]]:
        errors: List[str] = []
        try:
            import akshare as ak
        except Exception as exc:
            return None, None, [f"import_akshare:{type(exc).__name__}"]

        for func_name, kwargs in candidates:
            fn = getattr(ak, func_name, None)
            if fn is None:
                continue
            try:
                df = fn(**kwargs)
                if isinstance(df, pd.Series):
                    df = df.to_frame().T
                if isinstance(df, pd.DataFrame) and not df.empty:
                    return df, func_name, errors
            except Exception as exc:
                errors.append(f"{func_name}:{type(exc).__name__}")
                continue
        return None, None, errors

    def get_fundamental_bundle(self, stock_code: str) -> Dict[str, Any]:
        """
        Return normalized fundamental blocks from AkShare with partial tolerance.
        """
        result: Dict[str, Any] = {
            "status": "not_supported",
            "growth": {},
            "earnings": {},
            "institution": {},
            "source_chain": [],
            "errors": [],
        }

        # Financial indicators
        fin_df, fin_source, fin_errors = self._call_df_candidates([
            ("stock_financial_abstract", {"symbol": stock_code}),
            ("stock_financial_analysis_indicator", {"symbol": stock_code}),
            ("stock_financial_analysis_indicator", {}),
        ])
        result["errors"].extend(fin_errors)
        if fin_df is not None:
            row = _extract_latest_row(fin_df, stock_code)
            if row is not None:
                revenue_yoy = _safe_float(_pick_by_keywords(row, ["营业收入同比", "营收同比", "收入同比", "同比增长"]))
                profit_yoy = _safe_float(_pick_by_keywords(row, ["净利润同比", "净利同比", "归母净利润同比"]))
                roe = _safe_float(_pick_by_keywords(row, ["净资产收益率", "ROE", "净资产收益"]))
                gross_margin = _safe_float(_pick_by_keywords(row, ["毛利率"]))
                report_date = _normalize_report_date(_pick_by_keywords(row, _DIVIDEND_KEYWORD_MAP["report_date"]))
                revenue = _safe_float(_pick_by_keywords(row, ["营业总收入", "营业收入", "营收"]))
                net_profit_parent = _safe_float(_pick_by_keywords(row, ["归母净利润", "母公司股东净利润", "净利润"]))
                operating_cash_flow = _safe_float(
                    _pick_by_keywords(row, ["经营活动产生的现金流量净额", "经营现金流", "经营活动现金流"])
                )
                result["growth"] = {
                    "revenue_yoy": revenue_yoy,
                    "net_profit_yoy": profit_yoy,
                    "roe": roe,
                    "gross_margin": gross_margin,
                }
                financial_report_payload = {
                    "report_date": report_date,
                    "revenue": revenue,
                    "net_profit_parent": net_profit_parent,
                    "operating_cash_flow": operating_cash_flow,
                    "roe": roe,
                }
                if any(v is not None for v in financial_report_payload.values()):
                    result["earnings"]["financial_report"] = financial_report_payload
                result["source_chain"].append(f"growth:{fin_source}")

        # Earnings forecast
        forecast_df, forecast_source, forecast_errors = self._call_df_candidates([
            ("stock_yjyg_em", {"symbol": stock_code}),
            ("stock_yjyg_em", {}),
            ("stock_yjbb_em", {"symbol": stock_code}),
            ("stock_yjbb_em", {}),
        ])
        result["errors"].extend(forecast_errors)
        if forecast_df is not None:
            row = _extract_latest_row(forecast_df, stock_code)
            if row is not None:
                result["earnings"]["forecast_summary"] = _safe_str(
                    _pick_by_keywords(row, ["预告", "业绩变动", "内容", "摘要", "公告"])
                )[:200]
                result["source_chain"].append(f"earnings_forecast:{forecast_source}")

        # Earnings quick report
        quick_df, quick_source, quick_errors = self._call_df_candidates([
            ("stock_yjkb_em", {"symbol": stock_code}),
            ("stock_yjkb_em", {}),
        ])
        result["errors"].extend(quick_errors)
        if quick_df is not None:
            row = _extract_latest_row(quick_df, stock_code)
            if row is not None:
                result["earnings"]["quick_report_summary"] = _safe_str(
                    _pick_by_keywords(row, ["快报", "摘要", "公告", "说明"])
                )[:200]
                result["source_chain"].append(f"earnings_quick:{quick_source}")

        # Dividend details (cash dividend, pre-tax)
        dividend_df, dividend_source, dividend_errors = self._call_df_candidates([
            ("stock_fhps_detail_em", {"symbol": stock_code}),
            ("stock_history_dividend_detail", {"symbol": stock_code, "indicator": "分红", "date": ""}),
            ("stock_dividend_cninfo", {"symbol": stock_code}),
        ])
        result["errors"].extend(dividend_errors)
        if dividend_df is not None:
            dividend_payload = _build_dividend_payload(dividend_df, stock_code, max_events=5)
            if dividend_payload:
                result["earnings"]["dividend"] = dividend_payload
                result["source_chain"].append(f"dividend:{dividend_source}")

        # Institution / top shareholders
        inst_df, inst_source, inst_errors = self._call_df_candidates([
            ("stock_institute_hold", {}),
            ("stock_institute_recommend", {}),
        ])
        result["errors"].extend(inst_errors)
        if inst_df is not None:
            row = _extract_latest_row(inst_df, stock_code)
            if row is not None:
                inst_change = _safe_float(_pick_by_keywords(row, ["增减", "变化", "变动", "持股变化"]))
                result["institution"]["institution_holding_change"] = inst_change
                result["source_chain"].append(f"institution:{inst_source}")

        top10_df, top10_source, top10_errors = self._call_df_candidates([
            ("stock_gdfx_top_10_em", {"symbol": stock_code}),
            ("stock_gdfx_top_10_em", {}),
            ("stock_zh_a_gdhs_detail_em", {"symbol": stock_code}),
            ("stock_zh_a_gdhs_detail_em", {}),
        ])
        result["errors"].extend(top10_errors)

        logger.info("[十大股东] 数据获取结果: source=%s, df_is_none=%s, errors=%s", top10_source, top10_df is None, top10_errors)

        if top10_df is not None:
            logger.info("[十大股东] DataFrame 列名: %s", list(top10_df.columns))
            logger.info("[十大股东] DataFrame 形状: %s", top10_df.shape)

            row = _extract_latest_row(top10_df, stock_code)
            if row is not None:
                holder_change = _safe_float(_pick_by_keywords(row, ["增减", "变化", "持股变化", "变动"]))
                result["institution"]["top10_holder_change"] = holder_change
                result["source_chain"].append(f"top10:{top10_source}")

            # 提取十大股东详细信息
            holders = []
            name_col = next((c for c in top10_df.columns if any(k in str(c) for k in ("股东名称", "名称", "股东"))), None)
            pct_col = next((c for c in top10_df.columns if any(k in str(c) for k in ("持股比例", "比例", "占比"))), None)
            change_col = next((c for c in top10_df.columns if any(k in str(c) for k in ("增减", "变化", "变动"))), None)

            logger.info("[十大股东] 列名匹配: name_col=%s, pct_col=%s, change_col=%s", name_col, pct_col, change_col)

            if name_col:
                for _, h_row in top10_df.head(10).iterrows():
                    holder = {"name": _safe_str(h_row.get(name_col))}
                    if pct_col:
                        holder["holding_pct"] = _safe_float(h_row.get(pct_col))
                    if change_col:
                        holder["change"] = _safe_str(h_row.get(change_col))
                    if holder.get("name"):
                        holders.append(holder)
            if holders:
                result["institution"]["top10_holders"] = holders
                logger.info("[十大股东] 提取的股东数据: %d 条", len(holders))
            else:
                logger.warning("[十大股东] 未提取到股东数据")

        has_content = bool(result["growth"] or result["earnings"] or result["institution"])
        result["status"] = "partial" if has_content else "not_supported"
        return result

    def get_capital_flow(self, stock_code: str, top_n: int = 5) -> Dict[str, Any]:
        """
        Return stock + sector capital flow.
        """
        result: Dict[str, Any] = {
            "status": "not_supported",
            "stock_flow": {},
            "sector_rankings": {"top": [], "bottom": []},
            "source_chain": [],
            "errors": [],
        }

        stock_df, stock_source, stock_errors = self._call_df_candidates([
            ("stock_individual_fund_flow", {"stock": stock_code}),
            ("stock_individual_fund_flow", {"symbol": stock_code}),
            ("stock_individual_fund_flow", {}),
            ("stock_main_fund_flow", {"symbol": stock_code}),
            ("stock_main_fund_flow", {}),
        ])
        result["errors"].extend(stock_errors)
        if stock_df is not None:
            row = _extract_latest_row(stock_df, stock_code)
            if row is not None:
                net_inflow = _safe_float(_pick_by_keywords(row, ["主力净流入", "净流入", "净额"]))
                inflow_5d = _safe_float(_pick_by_keywords(row, ["5日", "五日"]))
                inflow_10d = _safe_float(_pick_by_keywords(row, ["10日", "十日"]))
                result["stock_flow"] = {
                    "main_net_inflow": net_inflow,
                    "inflow_5d": inflow_5d,
                    "inflow_10d": inflow_10d,
                }
                result["source_chain"].append(f"capital_stock:{stock_source}")

        sector_df, sector_source, sector_errors = self._call_df_candidates([
            ("stock_sector_fund_flow_rank", {}),
            ("stock_sector_fund_flow_summary", {}),
        ])
        result["errors"].extend(sector_errors)
        if sector_df is not None:
            name_col = next((c for c in sector_df.columns if any(k in str(c) for k in ("板块", "行业", "名称", "name"))), None)
            flow_col = next((c for c in sector_df.columns if any(k in str(c) for k in ("净流入", "主力", "flow", "净额"))), None)
            if name_col and flow_col:
                work_df = sector_df[[name_col, flow_col]].copy()
                work_df[flow_col] = pd.to_numeric(work_df[flow_col], errors="coerce")
                work_df = work_df.dropna(subset=[flow_col])
                top_df = work_df.nlargest(top_n, flow_col)
                bottom_df = work_df.nsmallest(top_n, flow_col)
                result["sector_rankings"] = {
                    "top": [{"name": _safe_str(r[name_col]), "net_inflow": float(r[flow_col])} for _, r in top_df.iterrows()],
                    "bottom": [{"name": _safe_str(r[name_col]), "net_inflow": float(r[flow_col])} for _, r in bottom_df.iterrows()],
                }
                result["source_chain"].append(f"capital_sector:{sector_source}")

        has_content = bool(result["stock_flow"] or result["sector_rankings"]["top"] or result["sector_rankings"]["bottom"])
        result["status"] = "partial" if has_content else "not_supported"
        return result

    def get_margin_data(self, stock_code: str) -> Dict[str, Any]:
        """
        获取个股两融（融资融券）数据。

        返回: 融资余额、融券余额、融资融券余额、融资买入额、融券卖出量
        仅支持 A 股个股，ETF/港股/美股不支持。
        """
        import logging
        logger = logging.getLogger(__name__)

        result: Dict[str, Any] = {
            "status": "not_supported",
            "margin": {},
            "source_chain": [],
            "errors": [],
        }

        code = _normalize_code(stock_code)
        logger.info("[两融数据] 开始获取股票 %s 的两融数据, 归一化代码: %s", stock_code, code)

        # 6开头=沪市，0/3开头=深市
        # akshare 的两融接口需要传入 date 参数，格式为 "YYYYMMDD"
        from datetime import datetime, timedelta
        today = datetime.now().strftime("%Y%m%d")
        yesterday = (datetime.now() - timedelta(days=1)).strftime("%Y%m%d")

        if code.startswith("6"):
            candidates = [
                ("stock_margin_detail_sse", {"date": today}),
                ("stock_margin_detail_sse", {"date": yesterday}),
                ("stock_margin_detail_sse", {}),
            ]
        else:
            candidates = [
                ("stock_margin_detail_szse", {"date": today}),
                ("stock_margin_detail_szse", {"date": yesterday}),
                ("stock_margin_detail_szse", {}),
            ]

        logger.info("[两融数据] 尝试的候选接口: %s", [(c[0], c[1]) for c in candidates])

        df, source, errors = self._call_df_candidates(candidates)
        result["errors"].extend(errors)

        logger.info("[两融数据] 数据获取结果: source=%s, df_is_none=%s, errors=%s", source, df is None, errors)

        if df is not None:
            logger.info("[两融数据] DataFrame 列名: %s", list(df.columns))
            logger.info("[两融数据] DataFrame 形状: %s", df.shape)

            # 按股票代码筛选
            code_cols = [c for c in df.columns if any(k in str(c) for k in ("证券代码", "股票代码", "代码"))]
            logger.info("[两融数据] 代码列: %s", code_cols)

            matched = pd.DataFrame()
            for col in code_cols:
                try:
                    series = df[col].astype(str).map(_normalize_code)
                    cur = df[series == code]
                    if not cur.empty:
                        matched = cur
                        break
                except Exception as e:
                    logger.warning("[两融数据] 按列 %s 筛选失败: %s", col, e)
                    continue

            logger.info("[两融数据] 匹配结果: matched_is_empty=%s", matched.empty)

            if not matched.empty:
                row = matched.iloc[0]
                result["margin"] = {
                    "rzye": _safe_float(_pick_by_keywords(row, ["融资余额"])),
                    "rqye": _safe_float(_pick_by_keywords(row, ["融券余额"])),
                    "rzrqye": _safe_float(_pick_by_keywords(row, ["融资融券余额"])),
                    "rzmre": _safe_float(_pick_by_keywords(row, ["融资买入额"])),
                    "rqmcl": _safe_float(_pick_by_keywords(row, ["融券卖出量", "融券余量"])),
                }
                result["source_chain"].append(f"margin:{source}")
                logger.info("[两融数据] 提取的数据: %s", result["margin"])
            else:
                logger.warning("[两融数据] 未找到股票 %s 的匹配数据", stock_code)

        has_content = bool(result["margin"])
        result["status"] = "partial" if has_content else "not_supported"
        logger.info("[两融数据] 最终状态: %s, has_content=%s", result["status"], has_content)
        return result

    def get_dragon_tiger_flag(self, stock_code: str, lookback_days: int = 20) -> Dict[str, Any]:
        """
        Return dragon-tiger signal in lookback window.
        Enhanced: extract trading seat details (游资/机构), buy/sell amounts, and reasons.
        """
        import logging
        logger = logging.getLogger(__name__)

        result: Dict[str, Any] = {
            "status": "not_supported",
            "is_on_list": False,
            "recent_count": 0,
            "latest_date": None,
            "details": [],  # 龙虎榜席位详情
            "source_chain": [],
            "errors": [],
        }

        logger.info("[龙虎榜] 开始获取股票 %s 的龙虎榜数据", stock_code)

        # 优先使用详情接口，可获取席位名称和买卖金额
        df, source, errors = self._call_df_candidates([
            ("stock_lhb_detail_em", {}),
            ("stock_lhb_stock_statistic_em", {}),
            ("stock_lhb_jgmmtj_em", {}),
        ])
        result["errors"].extend(errors)

        logger.info("[龙虎榜] 数据获取结果: source=%s, df_is_none=%s, errors=%s", source, df is None, errors)

        if df is None:
            logger.warning("[龙虎榜] 未获取到任何龙虎榜数据")
            return result

        logger.info("[龙虎榜] DataFrame 列名: %s", list(df.columns))
        logger.info("[龙虎榜] DataFrame 形状: %s", df.shape)

        # Try code filter
        code_cols = [c for c in df.columns if any(k in str(c) for k in ("代码", "股票代码", "证券代码"))]
        target = _normalize_code(stock_code)
        matched = pd.DataFrame()
        for col in code_cols:
            try:
                series = df[col].astype(str).map(_normalize_code)
                cur = df[series == target]
                if not cur.empty:
                    matched = cur
                    break
            except Exception:
                continue
        if matched.empty:
            result["source_chain"].append(f"dragon_tiger:{source}")
            result["status"] = "ok" if code_cols else "partial"
            return result

        date_col = next((c for c in matched.columns if any(k in str(c) for k in ("日期", "上榜", "交易日", "time"))), None)
        parsed_dates: List[datetime] = []
        if date_col is not None:
            for val in matched[date_col].astype(str).tolist():
                try:
                    parsed_dates.append(pd.to_datetime(val).to_pydatetime())
                except Exception:
                    continue
        now = datetime.now()
        start = now - timedelta(days=max(1, lookback_days))
        recent_dates = [d for d in parsed_dates if start <= d <= now]

        result["is_on_list"] = bool(recent_dates)
        result["recent_count"] = len(recent_dates) if recent_dates else int(len(matched))
        result["latest_date"] = max(recent_dates).date().isoformat() if recent_dates else (
            max(parsed_dates).date().isoformat() if parsed_dates else None
        )

        # 提取席位详情（取最近 5 条）
        if not matched.empty:
            recent_rows = matched.head(5)
            for _, row in recent_rows.iterrows():
                detail = {}
                # 席位名称（游资/机构）
                seat_name = _pick_by_keywords(row, ["营业部", "席位", "机构", "名称", "买方", "卖方"])
                if seat_name:
                    detail["seat"] = _safe_str(seat_name)
                # 买入金额
                buy_amount = _safe_float(_pick_by_keywords(row, ["买入", "买入额", "买入金额"]))
                if buy_amount is not None:
                    detail["buy"] = buy_amount
                # 卖出金额
                sell_amount = _safe_float(_pick_by_keywords(row, ["卖出", "卖出额", "卖出金额"]))
                if sell_amount is not None:
                    detail["sell"] = sell_amount
                # 上榜原因
                reason = _pick_by_keywords(row, ["原因", "解读", "上榜原因", "说明"])
                if reason:
                    detail["reason"] = _safe_str(reason)
                # 日期
                if date_col:
                    date_val = _safe_str(row.get(date_col))
                    if date_val:
                        detail["date"] = date_val
                if detail:
                    result["details"].append(detail)

        result["status"] = "ok"
        result["source_chain"].append(f"dragon_tiger:{source}")
        return result


class AStockDataFundamentalAdapter:
    """
    基于 a-stock-data 直连 HTTP API 的基本面适配器。

    优先使用腾讯/东财/新浪等直连接口，不依赖 akshare 库，
    提高数据获取的稳定性。

    用法：
        adapter = AStockDataFundamentalAdapter()
        margin_data = adapter.get_margin_data("600519")
        dragon_tiger = adapter.get_dragon_tiger_flag("600519")
    """

    def __init__(self):
        """延迟导入 a_stock_data_adapter，避免循环依赖。"""
        self._adapter = None

    def _get_adapter(self):
        """懒加载 a_stock_data_adapter 模块。"""
        if self._adapter is None:
            from . import a_stock_data_adapter
            self._adapter = a_stock_data_adapter
        return self._adapter

    def get_margin_data(self, stock_code: str) -> Dict[str, Any]:
        """
        获取融资融券数据，转换为 fundamental_adapter 标准格式。

        参数:
            stock_code: 股票代码，如 "600519"

        返回:
            {
                "status": "ok" | "partial" | "not_supported" | "error",
                "margin": {
                    "rzye": 融资余额,
                    "rqye": 融券余额,
                    "rzrqye": 融资融券余额,
                    "rzmre": 融资买入额,
                    "rqmcl": 融券卖出量,
                },
                "source_chain": [...],
                "errors": [...]
            }
        """
        result: Dict[str, Any] = {
            "status": "not_supported",
            "margin": {},
            "source_chain": [],
            "errors": [],
        }

        try:
            adapter = self._get_adapter()
            code = _normalize_code(stock_code)
            logger.info("[A股适配器] 获取两融数据: %s (归一化: %s)", stock_code, code)

            # 调用 a_stock_data_adapter 的 margin_trading 函数
            data = adapter.margin_trading(code, page_size=5)

            if not data:
                logger.warning("[A股适配器] 两融数据为空: %s", code)
                result["status"] = "not_supported"
                result["errors"].append("no_margin_data_available")
                return result

            # 取最新一条数据
            latest = data[0]
            result["margin"] = {
                "rzye": latest.get("rzye"),
                "rqye": latest.get("rqye"),
                "rzrqye": latest.get("rzrqye"),
                "rzmre": latest.get("rzmre"),
                "rqmcl": latest.get("rqmcl"),
            }
            result["status"] = "ok"
            result["source_chain"].append("a_stock_data:eastmoney_datacenter")
            logger.info("[A股适配器] 两融数据获取成功: %s, 日期=%s", code, latest.get("date"))

        except Exception as e:
            logger.error("[A股适配器] 获取两融数据失败: %s, 错误: %s", stock_code, e)
            result["status"] = "error"
            result["errors"].append(str(e))

        return result

    def get_dragon_tiger_flag(self, stock_code: str, lookback_days: int = 20) -> Dict[str, Any]:
        """
        获取龙虎榜数据，转换为 fundamental_adapter 标准格式。

        参数:
            stock_code: 股票代码，如 "600519"
            lookback_days: 回看天数，默认20天

        返回:
            {
                "status": "ok" | "partial" | "not_supported" | "error",
                "is_on_list": True/False,
                "recent_count": 近期上榜次数,
                "latest_date": "最新上榜日期",
                "details": [
                    {
                        "seat": "席位名称",
                        "buy": 买入金额(万),
                        "sell": 卖出金额(万),
                        "reason": "上榜原因",
                        "date": "日期"
                    },
                    ...
                ],
                "source_chain": [...],
                "errors": [...]
            }
        """
        result: Dict[str, Any] = {
            "status": "not_supported",
            "is_on_list": False,
            "recent_count": 0,
            "latest_date": None,
            "details": [],
            "source_chain": [],
            "errors": [],
        }

        try:
            adapter = self._get_adapter()
            code = _normalize_code(stock_code)
            trade_date = datetime.now().strftime("%Y-%m-%d")

            logger.info("[A股适配器] 获取龙虎榜数据: %s, 回看%d天", code, lookback_days)

            # 调用 a_stock_data_adapter 的 dragon_tiger_board 函数
            data = adapter.dragon_tiger_board(code, trade_date, look_back=lookback_days)

            records = data.get("records", [])
            seats = data.get("seats", {"buy": [], "sell": []})

            if not records:
                logger.info("[A股适配器] 龙虎榜无记录: %s", code)
                result["status"] = "ok"
                result["is_on_list"] = False
                result["recent_count"] = 0
                result["source_chain"].append("a_stock_data:eastmoney_datacenter")
                return result

            # 有上榜记录
            result["is_on_list"] = True
            result["recent_count"] = len(records)
            result["latest_date"] = records[0].get("date")

            # 构建席位详情（合并买入和卖出席位）
            details = []
            for seat in seats.get("buy", [])[:3]:
                details.append({
                    "seat": seat.get("name", ""),
                    "buy": seat.get("buy_amt", 0),
                    "sell": seat.get("sell_amt", 0),
                    "reason": records[0].get("reason", "") if records else "",
                    "date": records[0].get("date", "") if records else "",
                })
            for seat in seats.get("sell", [])[:2]:
                details.append({
                    "seat": seat.get("name", ""),
                    "buy": seat.get("buy_amt", 0),
                    "sell": seat.get("sell_amt", 0),
                    "reason": records[0].get("reason", "") if records else "",
                    "date": records[0].get("date", "") if records else "",
                })

            result["details"] = details
            result["status"] = "ok"
            result["source_chain"].append("a_stock_data:eastmoney_datacenter")
            logger.info("[A股适配器] 龙虎榜数据获取成功: %s, 上榜%d次, 最新日期=%s",
                       code, len(records), result["latest_date"])

        except Exception as e:
            logger.error("[A股适配器] 获取龙虎榜数据失败: %s, 错误: %s", stock_code, e)
            result["status"] = "error"
            result["errors"].append(str(e))

        return result

    def get_fundamental_bundle(self, stock_code: str) -> Dict[str, Any]:
        """
        获取基本面数据包（暂未实现，保留接口）。

        这个方法可以后续扩展，用于获取财务指标、分红等数据。
        """
        return {
            "status": "not_supported",
            "growth": {},
            "earnings": {},
            "institution": {},
            "source_chain": [],
            "errors": ["not_implemented"],
        }

    def get_capital_flow(self, stock_code: str, top_n: int = 5) -> Dict[str, Any]:
        """分别获取个股资金流和行业资金流排名，保留成功的数据块。"""
        from src.core.trading_calendar import get_market_sessions_through

        adapter = self._get_adapter()
        flow = adapter.get_fund_flow(stock_code)
        result = {
            "status": "no_data",
            "stock_flow": {},
            "stock_flow_metadata": flow.get("metadata", {}),
            "stock_flow_status": flow.get("error_kind", flow["status"]),
            "sector_rankings": {"top": [], "bottom": []},
            "sector_flow_status": "not_requested",
            "source_chain": [],
            "errors": [],
        }
        if flow["status"] in ("ok", "stale"):
            recent = flow["data"][-20:]
            result["stock_flow_status"] = "no_data"
            if recent:
                last_day = recent[-1]["date"]
                last_amount = recent[-1]["main_net"]
                window_status = {"1d": "complete" if last_amount is not None else "missing_value"}
                stock_flow = {"main_net_inflow": last_amount, "date": last_day, "window_status": window_status}
                for days in (5, 10, 20):
                    window = recent[-days:]
                    amounts = [row["main_net"] for row in window]
                    if len(window) < days:
                        state = "insufficient_rows"
                    else:
                        sessions = get_market_sessions_through("cn", date.fromisoformat(last_day), days)
                        if sessions is None:
                            state = "calendar_unverified"
                        elif tuple(row["date"] for row in window) != sessions:
                            state = "missing_trading_session"
                        elif None in amounts:
                            state = "missing_value"
                        else:
                            state = "complete"
                    window_status[f"{days}d"] = state
                    stock_flow[f"inflow_{days}d"] = sum(amounts) if state == "complete" else None
                result["stock_flow"] = stock_flow
                complete_count = sum(state == "complete" for state in window_status.values())
                if complete_count:
                    result["stock_flow_status"] = (
                        "stale" if flow["status"] == "stale" else "ok" if complete_count == len(window_status) else "partial"
                    )
                    result["source_chain"].append("capital_stock:eastmoney_push2his")
        if flow.get("error"):
            result["errors"].append(f"个股资金流：{flow['error']}")
        for key in ("error_kind", "http_status", "request_count"):
            if key in flow:
                result[key] = flow[key]
        if flow.get("error_kind", flow["status"]) in ("restricted", "cooldown", "budget_exhausted"):
            result["status"] = "partial" if result["source_chain"] else "error"
            return result

        try:
            result["sector_rankings"] = adapter.industry_fund_flow(top_n)
        except (RuntimeError, ValueError, requests.RequestException) as exc:
            result["errors"].append(f"行业板块资金流：{exc}")
            result["sector_flow_status"] = adapter._eastmoney_error(exc, []).get("error_kind", "error")
        else:
            if result["sector_rankings"]["top"] or result["sector_rankings"]["bottom"]:
                result["sector_flow_status"] = "ok"
                result["source_chain"].append("capital_sector:eastmoney_bkzj")
            else:
                result["sector_flow_status"] = "no_data"

        if result["source_chain"]:
            result["status"] = "ok" if result["stock_flow_status"] == result["sector_flow_status"] == "ok" else "partial"
        elif result["errors"]:
            result["status"] = "error"
        return result
