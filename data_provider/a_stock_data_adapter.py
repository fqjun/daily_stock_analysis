# -*- coding: utf-8 -*-
"""
A-Stock Data Adapter - 基于 a-stock-data 仓库的直连 HTTP API 方案

这个适配器使用直连 HTTP API 获取 A 股数据，不依赖 akshare 库，
提高了数据获取的稳定性。

数据源优先级：
1. 腾讯财经（实时行情、PE/PB/市值）
2. 东方财富（研报、龙虎榜、融资融券、资金流向等）
3. 新浪财经（财报三表）
4. 巨潮资讯（公告）
"""

from __future__ import annotations

import json
import logging
import math
import os
import random
import re
import secrets
import time
import uuid
from datetime import datetime, timedelta, date as _date
from io import StringIO
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd
import requests
import urllib.request

from .request_budget import check_request_budget, http_restricted, request_timeout
from .shared_workspace import shared_cache_for, shared_enabled, workspace_module

logger = logging.getLogger(__name__)

# =============================================================================
# 共用 Helper
# =============================================================================

# 市场前缀规则
def get_prefix(code: str) -> str:
    """6位代码 → 市场前缀"""
    if code.startswith(("4", "8", "92")):
        return "bj"
    if code.startswith(("5", "6", "9")):
        return "sh"
    return "sz"


_CN_SECURITY = re.compile(
    r"(?:(sh|sz|bj|ss)\.?([0-9]{6})|([0-9]{6})(?:\.(sh|sz|bj|ss|xshg|xshe))?)",
    re.IGNORECASE,
)


def _cn_security(code: str) -> Tuple[str, str]:
    """Return the exchange and six-digit code without losing explicit index routing."""
    parsed = _CN_SECURITY.fullmatch(code.strip())
    if not parsed:
        raise ValueError(f"无效的沪深北证券代码: {code!r}")
    prefix, prefix_code, bare_code, suffix = parsed.groups()
    digits = prefix_code or bare_code
    market = (prefix or suffix or "").lower()
    market = {"ss": "sh", "xshg": "sh", "xshe": "sz"}.get(market, market)
    natural = get_prefix(digits)
    if market and market != natural and not (market == "sh" and digits.startswith("000")):
        raise ValueError(f"证券代码 {code!r} 的市场标识与号段不一致")
    return market or natural, digits


def _eastmoney_secid(code: str) -> str:
    market, digits = _cn_security(code)
    return f"{int(market == 'sh')}.{digits}"


# 东财共用 Helper
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"
DATACENTER_URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"
STOCK_FLOW_HISTORY_URL = "https://push2his.eastmoney.com/api/qt/stock/fflow/daykline/get"

EM_SESSION = requests.Session()
EM_SESSION.headers.update({"User-Agent": UA})
EM_MIN_INTERVAL = 1.0
_em_last_call = [0.0]


def em_get(url: str, params: dict = None, headers: dict = None,
           timeout: int = 15, **kwargs):
    """东财统一请求入口：自动节流 + 复用 session + 默认 UA。"""
    from .eastmoney_requests import configured_eastmoney, protected_request

    coordinated = configured_eastmoney()
    check_request_budget()
    wait = EM_MIN_INTERVAL - (time.time() - _em_last_call[0])
    if wait > 0:
        time.sleep(wait + random.uniform(0.1, 0.5))
    timeout = request_timeout(timeout)
    try:
        if coordinated is not None:
            kwargs["allow_redirects"] = False
            if kwargs.get("verify") is False:
                raise ValueError("共享东财请求要求 TLS 证书校验")
            kwargs.setdefault("verify", True)
            return protected_request(
                lambda: EM_SESSION.get(url, params=params, headers=headers, timeout=request_timeout(timeout), **kwargs),
                url, coordinated, interval=EM_MIN_INTERVAL,
            )
        return EM_SESSION.get(url, params=params, headers=headers, timeout=timeout, **kwargs)
    finally:
        _em_last_call[0] = time.time()


class _EastmoneyPayloadError(RuntimeError):
    def __init__(self, message: str, kind: str = "parse_error"):
        super().__init__(message)
        self.kind = kind


def _eastmoney_json(response, endpoint: str, callback: Optional[str] = None,
                    *, allow_jsonp: bool = False) -> dict:
    """Validate HTTP status and decode JSON or the expected JSONP callback."""
    response.raise_for_status()
    try:
        if callback is None:
            try:
                payload = response.json()
            except ValueError:
                if not allow_jsonp:
                    raise
                payload = None
        if callback is not None or (allow_jsonp and payload is None):
            text = response.text.strip().removeprefix("\ufeff").strip()
            name = (re.escape(callback) if callback is not None else
                    r"[$A-Z_a-z][\w$]*(?:\.[$A-Z_a-z][\w$]*)*")
            match = re.fullmatch(rf"{name}\s*\((.*)\)\s*;?", text, re.DOTALL)
            if match is None:
                raise ValueError("unexpected JSONP callback")
            payload = json.loads(match[1])
    except ValueError as exc:
        raise _EastmoneyPayloadError(f"东财 {endpoint} 返回的内容不是有效的 JSON/JSONP") from exc
    if not isinstance(payload, dict):
        raise _EastmoneyPayloadError(f"东财 {endpoint} 返回内容不是 JSON 对象")
    return payload


def _eastmoney_data(url: str, params: dict, headers: dict, timeout: int,
                    *, allow_jsonp: bool = False) -> Optional[dict]:
    payload = _eastmoney_json(em_get(url, params=params, headers=headers, timeout=timeout), url,
                             allow_jsonp=allow_jsonp)
    if str(payload.get("rc")) != "0" or payload.get("success") is False:
        raise _EastmoneyPayloadError(
            f"东财 {url} 返回异常 (rc={payload.get('rc')}, secid={params.get('secid')})", "business_error",
        )
    if "data" not in payload:
        raise _EastmoneyPayloadError(f"东财 {url} 缺少 data 字段")
    data = payload["data"]
    if data is not None and not isinstance(data, dict):
        raise _EastmoneyPayloadError(f"东财 {url} 的 data 字段格式异常")
    return data


def _eastmoney_error(exc: Exception, data: Any) -> dict:
    """Keep the legacy error envelope and identify what prevented data delivery."""
    result = {"status": "error", "data": data, "error": str(exc)}
    if getattr(exc, "status", None) == "cooldown":
        result.update(error_kind="cooldown", request_count=0)
    elif http_restricted(exc):
        result["error_kind"] = "restricted"
    elif isinstance(exc, requests.HTTPError):
        result["error_kind"] = "http_error"
    elif isinstance(exc, requests.RequestException):
        result["error_kind"] = "network_error"
    elif isinstance(exc, TimeoutError):
        result["error_kind"] = "budget_exhausted"
    elif isinstance(exc, _EastmoneyPayloadError):
        result["error_kind"] = exc.kind
    if isinstance(exc, requests.HTTPError) and exc.response is not None:
        result["http_status"] = exc.response.status_code
    return result


def eastmoney_datacenter(report_name: str, columns: str = "ALL",
                          filter_str: str = "", page_size: int = 50,
                          sort_columns: str = "", sort_types: str = "-1") -> list:
    """东财数据中心统一查询"""
    params = {
        "reportName": report_name, "columns": columns,
        "filter": filter_str, "pageNumber": "1", "pageSize": str(page_size),
        "sortColumns": sort_columns, "sortTypes": sort_types,
        "source": "WEB", "client": "WEB",
    }
    payload = _eastmoney_json(em_get(DATACENTER_URL, params=params, timeout=15), report_name)
    code, result = str(payload.get("code")), payload.get("result")
    if code == "9201" and result is None and payload.get("success") is not True:
        return []
    if code != "0" or payload.get("success") is False:
        raise RuntimeError(f"东财数据中心 {report_name} 返回业务错误 (code={code})")
    rows = result.get("data") if isinstance(result, dict) else None
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise RuntimeError(f"东财数据中心 {report_name} 缺少有效 result.data 列表")
    if not rows and result.get("count") not in (None, 0, "0"):
        raise RuntimeError(f"东财数据中心 {report_name} 返回空首页，但记录数不为零")
    match = re.search(r'\((SECURITY_CODE|SCODE)="([0-9]{6})"\)', filter_str)
    if match is not None:
        key, expected = match.groups()
        if any(key in row and str(row[key]) != expected for row in rows):
            raise RuntimeError(f"东财数据中心 {report_name} 返回了其他证券 (预期 {expected})")
    return rows


# =============================================================================
# Layer 1: 行情层
# =============================================================================

def tencent_quote(codes: list) -> dict:
    """批量拉取腾讯财经实时行情。"""
    prefixed = ["".join(_cn_security(code)) for code in codes]

    configured = shared_cache_for("tencent_quote")
    if configured:
        if len({symbol[2:] for symbol in prefixed}) != len(set(prefixed)):
            raise ValueError("腾讯行情旧字典接口无法表示跨市场同号，请按市场分别查询")
        adapter = workspace_module("stock_data_shared.tencent_quote")
        rows = adapter.snapshot_rows(prefixed, configured, before_start=check_request_budget,
                                     request_timeout=request_timeout)
        return {symbol[2:]: adapter.project_quote(row) for symbol, row in rows.items()}

    url = "https://qt.gtimg.cn/q=" + ",".join(prefixed)
    req = urllib.request.Request(url)
    req.add_header("User-Agent", "Mozilla/5.0")
    resp = urllib.request.urlopen(req, timeout=10)
    data = resp.read().decode("gbk")

    result = {}
    for line in data.strip().split(";"):
        if not line.strip() or "=" not in line or '"' not in line:
            continue
        key = line.split("=")[0].split("_")[-1]
        vals = line.split('"')[1].split("~")
        if vals == [""]:
            continue
        if key in prefixed and len(vals) < 53:
            raise RuntimeError("腾讯行情返回了不完整的记录")
        if len(vals) < 53:
            continue
        if key not in prefixed or vals[2] != key[2:]:
            raise RuntimeError("腾讯行情返回了其他证券")
        code = key[2:]
        result[code] = {
            "name":         vals[1],
            "price":        float(vals[3]) if vals[3] else 0,
            "last_close":   float(vals[4]) if vals[4] else 0,
            "open":         float(vals[5]) if vals[5] else 0,
            "change_amt":   float(vals[31]) if vals[31] else 0,
            "change_pct":   float(vals[32]) if vals[32] else 0,
            "high":         float(vals[33]) if vals[33] else 0,
            "low":          float(vals[34]) if vals[34] else 0,
            "amount_wan":   float(vals[37]) if vals[37] else 0,
            "turnover_pct": float(vals[38]) if vals[38] else 0,
            "pe_ttm":       float(vals[39]) if vals[39] else 0,
            "amplitude_pct":float(vals[43]) if vals[43] else 0,
            "float_mcap_yi":float(vals[44]) if vals[44] else 0,  # 零基下标，单位亿元
            "mcap_yi":      float(vals[45]) if vals[45] else 0,
            "pb":           float(vals[46]) if vals[46] else 0,
            "limit_up":     float(vals[47]) if vals[47] else 0,
            "limit_down":   float(vals[48]) if vals[48] else 0,
            "vol_ratio":    float(vals[49]) if vals[49] else 0,
            "pe_static":    float(vals[52]) if vals[52] else 0,
        }
    return result


def baidu_kline_with_ma(code: str, start_time: str = "") -> dict:
    """百度股市通K线 — 返回自带 ma5/ma10/ma20"""
    url = "https://finance.pae.baidu.com/selfselect/getstockquotation"
    params = {
        "all": "1", "isIndex": "false", "isBk": "false", "isBlock": "false",
        "isFutures": "false", "isStock": "true", "newFormat": "1",
        "group": "quotation_kline_ab", "finClientType": "pc",
        "code": code, "start_time": start_time, "ktype": "1",
    }
    headers = {
        "User-Agent": "Mozilla/5.0",
        "Accept": "application/vnd.finance-web.v1+json",
        "Origin": "https://gushitong.baidu.com",
        "Referer": "https://gushitong.baidu.com/",
    }
    r = requests.get(url, params=params, headers=headers, timeout=10)
    d = r.json()
    result = d.get("Result", {})
    md = result.get("newMarketData", {})
    keys = md.get("keys", [])
    rows = md.get("marketData", "").split(";")
    return {"keys": keys, "rows": rows}


# =============================================================================
# Layer 2: 研报层
# =============================================================================

REPORT_API = "https://reportapi.eastmoney.com/report/list"
PDF_TPL = "https://pdf.dfcfw.com/pdf/H3_{info_code}_1.pdf"


def eastmoney_reports(code: str, max_pages: int = 5) -> list:
    """拉取指定股票的研报列表"""
    all_records = []
    for page in range(1, max_pages + 1):
        params = {
            "industryCode": "*", "pageSize": "100", "industry": "*",
            "rating": "*", "ratingChange": "*",
            "beginTime": "2000-01-01", "endTime": "2030-01-01",
            "pageNo": str(page), "fields": "", "qType": "0",
            "orgCode": "", "code": code, "rcode": "",
            "p": str(page), "pageNum": str(page), "pageNumber": str(page),
        }
        r = em_get(REPORT_API, params=params,
                   headers={"Referer": "https://data.eastmoney.com/"}, timeout=30)
        d = r.json()
        rows = d.get("data") or []
        if not rows:
            break
        all_records.extend(rows)
        if page >= (d.get("TotalPage", 1) or 1):
            break
    return all_records


def download_pdf(record: dict, target_dir: str = "./reports") -> str:
    """下载单份研报PDF"""
    info_code = record.get("infoCode", "")
    if not info_code:
        return None
    date = (record.get("publishDate") or "")[:10]
    org = record.get("orgSName") or "未知"
    title = re.sub(r'[\\/:*?"<>|]', "_", record.get("title", ""))[:80]
    fname = f"{date}_{org}_{title}.pdf"
    target = Path(target_dir) / fname
    if target.exists():
        return str(target)
    url = PDF_TPL.format(info_code=info_code)
    r = em_get(url, headers={"Referer": "https://data.eastmoney.com/"}, timeout=60)
    if r.status_code == 200 and len(r.content) >= 1024:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(r.content)
        return str(target)
    return None


def ths_eps_forecast(code: str) -> pd.DataFrame:
    """同花顺机构一致预期EPS。"""
    url = f"https://basic.10jqka.com.cn/new/{code}/worth.html"
    headers = {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
        "Referer": "https://basic.10jqka.com.cn/",
    }
    r = requests.get(url, headers=headers, timeout=15)
    r.encoding = "gbk"
    dfs = pd.read_html(StringIO(r.text))
    for df in dfs:
        cols = [str(c) for c in df.columns]
        if any("每股收益" in c or "均值" in c for c in cols):
            return df
    return dfs[0] if dfs else pd.DataFrame()


# =============================================================================
# Layer 3: 信号层
# =============================================================================

def ths_hot_reason(date: str = None) -> pd.DataFrame:
    """同花顺当日强势股归因（含题材 reason tags）。"""
    if date is None:
        date = _date.today().strftime("%Y-%m-%d")

    url = (
        f"http://zx.10jqka.com.cn/event/api/getharden/"
        f"date/{date}/orderby/date/orderway/desc/charset/GBK/"
    )
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "Chrome/117.0.0.0 Safari/537.36"
        )
    }
    r = requests.get(url, headers=headers, timeout=10)
    data = r.json()
    if data.get("errocode", 0) != 0:
        raise RuntimeError(f"同花顺热点错误: {data.get('errormsg', '')}")

    rows = data.get("data") or []
    df = pd.DataFrame(rows)
    if df.empty:
        return df

    rename_map = {
        "name": "名称", "code": "代码", "reason": "题材归因",
        "close": "收盘价", "zhangdie": "涨跌额", "zhangfu": "涨幅%",
        "huanshou": "换手率%", "chengjiaoe": "成交额",
        "chengjiaoliang": "成交量", "ddejingliang": "大单净量",
        "market": "市场",
    }
    df = df.rename(columns=rename_map)
    return df


HSGT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "Chrome/117.0.0.0 Safari/537.36"
    ),
    "Host": "data.hexin.cn",
    "Referer": "https://data.hexin.cn/",
}


def hsgt_realtime() -> pd.DataFrame:
    """沪深股通当日实时分钟流向。"""
    url = "https://data.hexin.cn/market/hsgtApi/method/dayChart/"
    r = requests.get(url, headers=HSGT_HEADERS, timeout=10)
    d = r.json()
    times = d.get("time", [])
    hgt = d.get("hgt", [])
    sgt = d.get("sgt", [])
    n = len(times)
    return pd.DataFrame({
        "time": times,
        "hgt_yi": hgt[:n] + [None] * (n - len(hgt)),
        "sgt_yi": sgt[:n] + [None] * (n - len(sgt)),
    })


def _northbound_cache_path() -> Path:
    p = Path.home() / ".tradingagents" / "cache" / "northbound_daily.csv"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def _save_northbound_snapshot(date: str, hgt: float, sgt: float):
    path = _northbound_cache_path()
    rows = {}
    if path.exists():
        for line in path.read_text().strip().split("\n")[1:]:
            parts = line.split(",")
            if len(parts) == 3:
                rows[parts[0]] = line
    rows[date] = f"{date},{hgt},{sgt}"
    with open(path, "w") as f:
        f.write("date,hgt,sgt\n")
        for d in sorted(rows.keys()):
            f.write(rows[d] + "\n")


def _load_northbound_history(n: int = 20) -> pd.DataFrame:
    path = _northbound_cache_path()
    if not path.exists():
        return pd.DataFrame()
    df = pd.read_csv(path)
    return df.tail(n)


def _eastmoney_board_rows(secid: str, spt: int, fields: str) -> list:
    url = "https://push2.eastmoney.com/api/qt/slist/get"
    params = {"secid": secid, "spt": spt, "pi": 0, "pz": 200, "po": 1,
              "fltt": 2, "invt": 2, "fields": fields}
    data = _eastmoney_data(url, params, {"Referer": "https://quote.eastmoney.com/"}, 15)
    return [] if data is None else _eastmoney_diff(data)


def _eastmoney_diff(data: dict) -> list:
    rows = data.get("diff")
    if "diff" in data and rows is None and data.get("total") in (0, "0"):
        return []
    if isinstance(rows, dict):
        rows = list(rows.values())
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise RuntimeError("东财板块归属的 diff 字段格式异常")
    return rows


def eastmoney_concept_blocks(code: str) -> dict:
    """获取全部板块归属，并按东财个股标签填充原有的分类字段。"""
    secid = _eastmoney_secid(code)
    rows = _eastmoney_board_rows(secid, 3, "f12,f14,f3,f128")
    boards = [
        {"name": row["f14"], "code": row["f12"], "change_pct": row.get("f3", ""),
         "lead_stock": row.get("f128", ""), "desc": ""}
        for row in rows
    ]
    result = {"industry": [], "concept": [], "region": [], "concept_tags": [], "boards": boards}
    if not boards:
        return result
    try:
        stock_rows = _eastmoney_board_rows(secid, 1, "f12,f100,f102,f103")
        digits = secid.partition(".")[2]
        stock = next(row for row in stock_rows if row.get("f12") == digits)
    except (requests.RequestException, RuntimeError, StopIteration) as exc:
        result["classification_error"] = str(exc) or "东财没有返回该证券的板块分类字段"
        return result

    for category, field in (("industry", "f100"), ("region", "f102"), ("concept", "f103")):
        names = {name.strip() for name in str(stock.get(field) or "").split(",")} - {"", "-"}
        result[category] = [board for board in boards if board["name"] in names]
    result["concept_tags"] = [board["name"] for board in result["concept"]]
    return result


def industry_fund_flow(top_n: int = 5) -> dict:
    """data/bkzj 的行业 f174 排名前 N，单位元，时间窗口尚未核实。"""
    url = "https://data.eastmoney.com/dataapi/bkzj/getbkzj"
    data = _eastmoney_data(url, {"key": "f174", "code": "m:90+t:2"},
                           {"Referer": "https://data.eastmoney.com/"}, 8)
    if data is None:
        raise RuntimeError("东财行业资金流缺少 data 对象")
    rows = [
        {"name": row["f14"], "net_inflow": float(row["f174"])}
        for row in _eastmoney_diff(data)
        if row.get("f14") and row.get("f174") not in (None, "", "-")
    ]
    rows.sort(key=lambda row: row["net_inflow"], reverse=True)
    return {"top": rows[:top_n], "bottom": list(reversed(rows))[:top_n]}


def eastmoney_fund_flow_minute(code: str) -> list:
    """个股分钟资金流。每行是截至该分钟的当日累计净额，单位为元。"""
    url = "https://push2.eastmoney.com/api/qt/stock/fflow/kline/get"
    params = {
        "secid": _eastmoney_secid(code), "klt": 1,
        "fields1": "f1,f2,f3,f7",
        "fields2": "f51,f52,f53,f54,f55,f56,f57",
    }
    headers = {
        "User-Agent": UA,
        "Referer": "https://quote.eastmoney.com/",
        "Origin": "https://quote.eastmoney.com",
    }
    data = _eastmoney_data(url, params, headers, 10, allow_jsonp=True)
    return _fund_flow_rows(data, "time", params["secid"])


def dragon_tiger_board(code: str, trade_date: str, look_back: int = 30) -> dict:
    """龙虎榜数据聚合。"""
    start = datetime.strptime(trade_date, "%Y-%m-%d") - timedelta(days=look_back)
    start_str = start.strftime("%Y-%m-%d")

    records = []
    data = eastmoney_datacenter(
        "RPT_DAILYBILLBOARD_DETAILSNEW",
        filter_str=f"(TRADE_DATE>='{start_str}')(TRADE_DATE<='{trade_date}')(SECURITY_CODE=\"{code}\")",
        page_size=50,
        sort_columns="TRADE_DATE", sort_types="-1",
    )
    for row in data:
        records.append({
            "date": str(row.get("TRADE_DATE", ""))[:10],
            "reason": row.get("EXPLANATION", ""),
            "net_buy": round((row.get("BILLBOARD_NET_AMT") or 0) / 10000, 1),
            "turnover": round(float(row.get("TURNOVERRATE") or 0), 2),
        })

    seats = {"buy": [], "sell": []}
    buy_data = []
    sell_data = []
    if records:
        latest_date = records[0]["date"]
        buy_data = eastmoney_datacenter(
            "RPT_BILLBOARD_DAILYDETAILSBUY",
            filter_str=f"(TRADE_DATE='{latest_date}')(SECURITY_CODE=\"{code}\")",
            page_size=10,
            sort_columns="BUY", sort_types="-1",
        )
        for row in buy_data[:5]:
            seats["buy"].append({
                "name": row.get("OPERATEDEPT_NAME", ""),
                "buy_amt": round((row.get("BUY") or 0) / 10000, 1),
                "sell_amt": round((row.get("SELL") or 0) / 10000, 1),
                "net": round((row.get("NET") or 0) / 10000, 1),
            })
        sell_data = eastmoney_datacenter(
            "RPT_BILLBOARD_DAILYDETAILSSELL",
            filter_str=f"(TRADE_DATE='{latest_date}')(SECURITY_CODE=\"{code}\")",
            page_size=10,
            sort_columns="SELL", sort_types="-1",
        )
        for row in sell_data[:5]:
            seats["sell"].append({
                "name": row.get("OPERATEDEPT_NAME", ""),
                "buy_amt": round((row.get("BUY") or 0) / 10000, 1),
                "sell_amt": round((row.get("SELL") or 0) / 10000, 1),
                "net": round((row.get("NET") or 0) / 10000, 1),
            })

    institution = {"buy_amt": 0, "sell_amt": 0, "net_amt": 0}
    for detail_data, side in [(buy_data, "buy"), (sell_data, "sell")]:
        for row in detail_data:
            if str(row.get("OPERATEDEPT_CODE", "")) == "0":
                amt = (row.get("BUY") or 0) if side == "buy" else (row.get("SELL") or 0)
                if side == "buy":
                    institution["buy_amt"] += amt
                else:
                    institution["sell_amt"] += amt
    institution["buy_amt"] = round(institution["buy_amt"] / 10000, 1)
    institution["sell_amt"] = round(institution["sell_amt"] / 10000, 1)
    institution["net_amt"] = round(institution["buy_amt"] - institution["sell_amt"], 1)

    return {"records": records, "seats": seats, "institution": institution}


def lockup_expiry(code: str, trade_date: str, forward_days: int = 90) -> dict:
    """限售解禁日历。"""
    history_data = eastmoney_datacenter(
        "RPT_LIFT_STAGE",
        filter_str=f'(SECURITY_CODE="{code}")',
        page_size=15,
        sort_columns="FREE_DATE", sort_types="-1",
    )
    history = []
    for row in history_data:
        history.append({
            "date": str(row.get("FREE_DATE", ""))[:10],
            "type": row.get("LIMITED_STOCK_TYPE", ""),
            "shares": row.get("FREE_SHARES_NUM", 0),
            "ratio": row.get("FREE_RATIO", 0),
        })

    end_date = datetime.strptime(trade_date, "%Y-%m-%d") + timedelta(days=forward_days)
    end_str = end_date.strftime("%Y-%m-%d")
    upcoming_data = eastmoney_datacenter(
        "RPT_LIFT_STAGE",
        filter_str=f'(SECURITY_CODE="{code}")(FREE_DATE>=\'{trade_date}\')(FREE_DATE<=\'{end_str}\')',
        page_size=20,
        sort_columns="FREE_DATE", sort_types="1",
    )
    upcoming = []
    for row in upcoming_data:
        upcoming.append({
            "date": str(row.get("FREE_DATE", ""))[:10],
            "type": row.get("LIMITED_STOCK_TYPE", ""),
            "shares": row.get("FREE_SHARES_NUM", 0),
            "ratio": row.get("FREE_RATIO", 0),
        })

    return {"history": history, "upcoming": upcoming}


def industry_comparison(top_n: int = 20) -> dict:
    """全行业涨跌幅排名。"""
    url = "https://push2.eastmoney.com/api/qt/clist/get"
    params = {
        "pn": "1", "pz": "100", "po": "1", "np": "1",
        "fltt": "2", "invt": "2",
        "fs": "m:90+t:2",
        "fields": "f2,f3,f4,f12,f13,f14,f104,f105,f128,f136,f140,f141,f207",
    }
    headers = {"User-Agent": UA}
    data = _eastmoney_data(url, params, headers, 15)
    if data is None:
        raise RuntimeError("东财行业排名缺少 data 对象")
    items = _eastmoney_diff(data)
    if not items:
        return {"top": [], "bottom": [], "total": 0}

    rows = []
    for i, item in enumerate(items):
        rows.append({
            "rank": i + 1,
            "name": item.get("f14", ""),
            "change_pct": item.get("f3", 0),
            "code": item.get("f12", ""),
            "up_count": item.get("f104", 0),
            "down_count": item.get("f105", 0),
            "leader": item.get("f140", ""),
            "leader_change": item.get("f136", 0),
        })

    return {
        "top": rows[:top_n],
        "bottom": rows[-top_n:],
        "total": len(rows),
    }


def daily_dragon_tiger(trade_date: str = None, min_net_buy: float = None) -> dict:
    """全市场龙虎榜。"""
    if trade_date is None:
        trade_date = datetime.now().strftime("%Y-%m-%d")

    data = eastmoney_datacenter(
        "RPT_DAILYBILLBOARD_DETAILSNEW",
        filter_str=f"(TRADE_DATE>='{trade_date}')(TRADE_DATE<='{trade_date}')",
        page_size=500,
        sort_columns="BILLBOARD_NET_AMT", sort_types="-1",
    )
    if not data:
        return {"date": trade_date, "total_records": 0, "stocks": [],
                "note": "无数据（非交易日或盘后未更新）"}

    actual_date = str(data[0].get("TRADE_DATE", ""))[:10] if data else trade_date
    stocks = []
    for row in data:
        net_buy = (row.get("BILLBOARD_NET_AMT") or 0) / 10000
        if min_net_buy is not None and net_buy < min_net_buy:
            continue
        stocks.append({
            "code": row.get("SECURITY_CODE", ""),
            "name": row.get("SECURITY_NAME_ABBR", ""),
            "reason": row.get("EXPLANATION", ""),
            "close": row.get("CLOSE_PRICE") or 0,
            "change_pct": round(float(row.get("CHANGE_RATE") or 0), 2),
            "net_buy_wan": round(net_buy, 1),
            "buy_wan": round((row.get("BILLBOARD_BUY_AMT") or 0) / 10000, 1),
            "sell_wan": round((row.get("BILLBOARD_SELL_AMT") or 0) / 10000, 1),
            "turnover_pct": round(float(row.get("TURNOVERRATE") or 0), 2),
        })
    return {"date": actual_date, "total_records": len(stocks), "stocks": stocks}


# =============================================================================
# Layer 4: 资金面/筹码层
# =============================================================================

def margin_trading(code: str, page_size: int = 30) -> list:
    """融资融券明细（日级）。"""
    data = eastmoney_datacenter(
        "RPTA_WEB_RZRQ_GGMX",
        filter_str=f'(SCODE="{code}")',
        page_size=page_size,
        sort_columns="DATE", sort_types="-1",
    )
    rows = []
    for row in data:
        rows.append({
            "date": str(row.get("DATE", ""))[:10],
            "rzye": row.get("RZYE", 0),
            "rzmre": row.get("RZMRE", 0),
            "rzche": row.get("RZCHE", 0),
            "rqye": row.get("RQYE", 0),
            "rqmcl": row.get("RQMCL", 0),
            "rqchl": row.get("RQCHL", 0),
            "rzrqye": row.get("RZRQYE", 0),
        })
    return rows


def block_trade(code: str, page_size: int = 20) -> list:
    """大宗交易记录。"""
    data = eastmoney_datacenter(
        "RPT_DATA_BLOCKTRADE",
        filter_str=f'(SECURITY_CODE="{code}")',
        page_size=page_size,
        sort_columns="TRADE_DATE", sort_types="-1",
    )
    rows = []
    for row in data:
        close = row.get("CLOSE_PRICE") or 0
        deal_price = row.get("DEAL_PRICE") or 0
        premium = ((deal_price / close - 1) * 100) if close else 0
        rows.append({
            "date": str(row.get("TRADE_DATE", ""))[:10],
            "price": deal_price,
            "close": close,
            "premium_pct": round(premium, 2),
            "vol": row.get("DEAL_VOLUME", 0),
            "amount": row.get("DEAL_AMT", 0),
            "buyer": row.get("BUYER_NAME", ""),
            "seller": row.get("SELLER_NAME", ""),
        })
    return rows


def holder_num_change(code: str, page_size: int = 10) -> list:
    """股东户数变化（季度级）。"""
    data = eastmoney_datacenter(
        "RPT_HOLDERNUMLATEST",
        filter_str=f'(SECURITY_CODE="{code}")',
        page_size=page_size,
        sort_columns="END_DATE", sort_types="-1",
    )
    rows = []
    for row in data:
        rows.append({
            "date": str(row.get("END_DATE", ""))[:10],
            "holder_num": row.get("HOLDER_NUM", 0),
            "change_num": row.get("HOLDER_NUM_CHANGE", 0),
            "change_ratio": row.get("HOLDER_NUM_RATIO", 0),
            "avg_shares": row.get("AVG_FREE_SHARES", 0),
        })
    return rows


def dividend_history(code: str, page_size: int = 20) -> list:
    """分红送转历史。"""
    data = eastmoney_datacenter(
        "RPT_SHAREBONUS_DET",
        filter_str=f'(SECURITY_CODE="{code}")',
        page_size=page_size,
        sort_columns="EX_DIVIDEND_DATE", sort_types="-1",
    )
    rows = []
    for row in data:
        rows.append({
            "date": str(row.get("EX_DIVIDEND_DATE", ""))[:10],
            "bonus_rmb": row.get("PRETAX_BONUS_RMB", 0),
            "transfer_ratio": row.get("TRANSFER_RATIO", 0),
            "bonus_ratio": row.get("BONUS_RATIO", 0),
            "plan": row.get("ASSIGN_PROGRESS", ""),
        })
    return rows


def stock_fund_flow_120d(code: str) -> list:
    """个股资金流（日级，最近120个交易日）。单位: 元"""
    params = {
        "secid": _eastmoney_secid(code),
        "fields1": "f1,f2,f3,f7",
        "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61,f62,f63,f64,f65",
        "lmt": "120",
    }
    headers = {
        "User-Agent": UA,
        "Referer": "https://quote.eastmoney.com/",
        "Origin": "https://quote.eastmoney.com",
    }
    data = _eastmoney_data(STOCK_FLOW_HISTORY_URL, params, headers, 15, allow_jsonp=True)
    return _fund_flow_rows(data, "date", params["secid"])


def _fund_flow_rows(data: Optional[dict], time_key: str, secid: str) -> list:
    from decimal import Decimal, InvalidOperation

    if data is None:  # rc=0 且显式 data:null 是此端点的空响应
        return []
    market, _, code = secid.partition(".")
    if ("code" in data and str(data["code"]) != code
            or "market" in data and str(data["market"]) != market):
        raise _EastmoneyPayloadError(f"东财资金流返回了其他证券 (预期 {secid})")
    klines = data.get("klines")
    if not isinstance(klines, list):
        raise _EastmoneyPayloadError("东财资金流的 klines 字段格式异常")
    if klines and ("code" not in data or "market" not in data):
        raise _EastmoneyPayloadError(f"东财资金流缺少证券身份 (预期 {secid})")
    minute = time_key == "time"
    time_format = "%Y-%m-%d %H:%M" if minute else "%Y-%m-%d"
    rows = []
    first = previous = None
    for index, line in enumerate(klines):
        parts = line.split(",") if isinstance(line, str) else []
        if len(parts) != (6 if minute else 15):
            raise _EastmoneyPayloadError("东财资金流记录列数与端点不符")
        try:
            stamp = datetime.strptime(parts[0], time_format)
        except ValueError as exc:
            raise _EastmoneyPayloadError("东财资金流时间格式异常") from exc
        if stamp.strftime(time_format) != parts[0] or (previous is not None and stamp <= previous):
            raise _EastmoneyPayloadError("东财资金流时间格式异常、重复或未升序")
        first = first or stamp
        if minute:
            expected = 571 + index if index < 120 else 781 + index - 120
            if index >= 240 or stamp.date() != first.date() or stamp.hour * 60 + stamp.minute != expected:
                raise _EastmoneyPayloadError("东财分钟资金流跨日或交易时段不连续")
        previous = stamp
        try:
            amounts = [Decimal(value) if value != "-" else None for value in parts[1:6]]
            if any(value is not None and (not value.is_finite() or not math.isfinite(float(value)))
                   for value in amounts):
                raise InvalidOperation
        except InvalidOperation as exc:
            raise _EastmoneyPayloadError("东财资金流返回了无效金额") from exc
        values = [None if value is None else int(value) if value == value.to_integral_value() else float(value)
                  for value in amounts]
        rows.append({
            time_key: parts[0],
            **dict(zip(("main_net", "small_net", "mid_net", "large_net", "super_net"), values)),
        })
    return rows


# =============================================================================
# Layer 5: 新闻层
# =============================================================================

def _eastmoney_news_rows(payload: dict, container_key: str, rows_key: str) -> list:
    if (payload.get("success") is False
            or any(key in payload and str(payload[key]) != "0" for key in ("code", "rc"))):
        raise RuntimeError(f"东财资讯返回业务错误 (code={payload.get('code')}, rc={payload.get('rc')})")
    container = payload.get(container_key)
    rows = container.get(rows_key) if isinstance(container, dict) else None
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise RuntimeError(f"东财资讯缺少有效 {container_key}.{rows_key} 列表")
    return rows


def eastmoney_stock_news(code: str, page_size: int = 20) -> list:
    """东财个股新闻（JSONP 接口）。"""
    cb = "jQuery_news"
    url = "https://search-api-web.eastmoney.com/search/jsonp"
    inner_params = json.dumps({
        "uid": "",
        "keyword": code,
        "type": ["cmsArticleWebOld"],
        "client": "web",
        "clientType": "web",
        "clientVersion": "curr",
        "param": {"cmsArticleWebOld": {"searchScope": "default", "sort": "default",
                  "pageIndex": 1, "pageSize": page_size, "preTag": "", "postTag": ""}},
    }, separators=(',', ':'))
    params = {"cb": cb, "param": inner_params}
    headers = {"User-Agent": UA, "Referer": "https://so.eastmoney.com/"}
    payload = _eastmoney_json(em_get(url, params=params, headers=headers, timeout=15), url, cb)

    rows = []
    articles = _eastmoney_news_rows(payload, "result", "cmsArticleWebOld")
    for a in articles:
        rows.append({
            "title": re.sub(r'<[^>]+>', '', a.get("title", "")),
            "content": re.sub(r'<[^>]+>', '', a.get("content", ""))[:200],
            "time": a.get("date", ""),
            "source": a.get("mediaName", ""),
            "url": a.get("url", ""),
        })
    return rows


def eastmoney_global_news(page_size: int = 50) -> list:
    """东方财富全球财经资讯（7x24 滚动）。"""
    url = "https://np-weblist.eastmoney.com/comm/web/getFastNewsList"
    params = {
        "client": "web", "biz": "web_724",
        "fastColumn": "102", "sortEnd": "",
        "pageSize": str(page_size),
        "req_trace": str(uuid.uuid4()),
    }
    headers = {"User-Agent": UA, "Referer": "https://kuaixun.eastmoney.com/"}
    payload = _eastmoney_json(em_get(url, params=params, headers=headers, timeout=10), url)

    rows = []
    for item in _eastmoney_news_rows(payload, "data", "fastNewsList"):
        rows.append({
            "title": item.get("title", ""),
            "summary": item.get("summary", "")[:200],
            "time": item.get("showTime", ""),
        })
    return rows


# =============================================================================
# Layer 6: 基础数据层
# =============================================================================

def eastmoney_stock_info(code: str) -> dict:
    """东财个股基本面信息，缺失字段用 None 并列在 missing_fields。"""
    secid = _eastmoney_secid(code)
    url = "https://push2.eastmoney.com/api/qt/stock/get"
    params = {
        "fltt": "2", "invt": "2",
        "fields": "f57,f58,f84,f85,f127,f116,f117,f189,f43",
        "secid": secid,
    }
    headers = {"User-Agent": UA}
    d = _eastmoney_data(url, params, headers, 10)
    if d is None or d.get("f57") != secid.partition(".")[2]:
        raise RuntimeError(f"东财 {url} 未返回 {secid} 对应的证券快照")
    data = {"name": d.get("f58"), "industry": d.get("f127"),
            "total_shares": d.get("f84"), "float_shares": d.get("f85"),
            "mcap": d.get("f116"), "float_mcap": d.get("f117"),
            "list_date": d.get("f189"), "price": d.get("f43")}
    missing = [key for key, value in data.items()
               if value is None or isinstance(value, str) and value.strip() in ("", "-", "--", "None", "null")]
    for key in missing:
        data[key] = None
    if data["list_date"] is not None:
        data["list_date"] = str(data["list_date"])
    return {"code": d["f57"], **data, "missing_fields": missing}


def sina_financial_report(code: str, report_type: str = "lrb", num: int = 8) -> list:
    """新浪财报三表。report_type: fzb/lrb/llb"""
    prefix, digits = _cn_security(code)
    paper_code = f"{prefix}{digits}"
    url = "https://quotes.sina.cn/cn/api/openapi.php/CompanyFinanceService.getFinanceReport2022"
    params = {
        "paperCode": paper_code,
        "source": report_type,
        "type": "0",
        "page": "1",
        "num": str(num),
    }
    if shared_enabled("sina_public_financial_reports") or os.getenv("STOCK_DATA_SHARED_OPERATION_ID") is not None:
        source = workspace_module("stock_data_shared.sina_financial_reports")
        report_list = source.read_report_list(params)
    else:
        r = requests.get(url, params=params, headers={"User-Agent": UA}, timeout=15)
        r.raise_for_status()
        report_list = r.json().get("result", {}).get("data", {}).get("report_list", {}) or {}

    rows = []
    for period in sorted(report_list.keys(), reverse=True)[:num]:
        obj = report_list[period]
        rec = {"报告期": f"{period[:4]}-{period[4:6]}-{period[6:8]}"}
        for it in obj.get("data", []) or []:
            title = it.get("item_title", "")
            if not title or it.get("item_value") is None:
                continue
            rec[title] = it.get("item_value")
            tongbi = it.get("item_tongbi")
            if tongbi not in (None, ""):
                rec[title + "_同比"] = tongbi
        rows.append(rec)
    return rows


# =============================================================================
# Layer 7: 公告层
# =============================================================================

def _cninfo_ts_to_date(ts):
    """巨潮 announcementTime Unix毫秒转日期"""
    if isinstance(ts, (int, float)):
        return datetime.fromtimestamp(ts / 1000).strftime("%Y-%m-%d")
    return str(ts)[:10] if ts else ""


def cninfo_announcements(code: str, page_size: int = 30) -> list:
    """巨潮公告全文检索。"""
    url = "https://www.cninfo.com.cn/new/hisAnnouncement/query"
    if code.startswith("6"):
        org_id = f"gssh0{code}"
    elif code.startswith("8") or code.startswith("4"):
        org_id = f"gsbj0{code}"
    else:
        org_id = f"gssz0{code}"

    payload = {
        "stock": f"{code},{org_id}",
        "tabName": "fulltext",
        "pageSize": str(page_size),
        "pageNum": "1",
        "column": "",
        "category": "",
        "plate": "",
        "seDate": "",
        "searchkey": "",
        "secid": "",
        "sortName": "",
        "sortType": "",
        "isHLtitle": "true",
    }
    headers = {
        "User-Agent": UA,
        "Content-Type": "application/x-www-form-urlencoded",
        "Referer": "https://www.cninfo.com.cn/new/disclosure",
        "Origin": "https://www.cninfo.com.cn",
    }
    r = requests.post(url, data=payload, headers=headers, timeout=15)
    d = r.json()

    rows = []
    for item in d.get("announcements", []) or []:
        rows.append({
            "title": item.get("announcementTitle", ""),
            "type": item.get("announcementTypeName", ""),
            "date": _cninfo_ts_to_date(item.get("announcementTime")),
            "url": f"https://www.cninfo.com.cn/new/disclosure/detail?annoId={item.get('announcementId', '')}",
        })
    return rows


# =============================================================================
# 估值计算
# =============================================================================

def forward_pe(price: float, eps_forecast: float) -> float:
    """前向PE = 当前股价 / 未来年度一致预期EPS"""
    if eps_forecast <= 0:
        return float("inf")
    return price / eps_forecast


def pe_digestion(current_pe: float, cagr: float, target_pe: float = 30) -> float:
    """当前PE消化到目标PE需要多少年。"""
    if current_pe <= target_pe:
        return 0.0
    if cagr <= 0:
        return float("inf")
    return math.log(current_pe / target_pe) / math.log(1 + cagr)


def calc_peg(pe: float, cagr: float) -> float:
    """PEG = 前向PE / (CAGR * 100)"""
    if cagr <= 0:
        return float("inf")
    return pe / (cagr * 100)


# =============================================================================
# 完整调研流程
# =============================================================================

def full_valuation(code: str) -> dict:
    """单票完整估值分析"""
    _, digits = _cn_security(code)
    quote = tencent_quote([code]).get(digits)
    if quote is None:
        raise RuntimeError(f"腾讯未返回 {code} 的估值行情")
    price = quote["price"]

    df = ths_eps_forecast(digits)
    eps_cur = eps_next = None
    analyst_count = 0
    if not df.empty and len(df.columns) >= 3:
        try:
            for i, row in df.iterrows():
                if i == 0:
                    eps_cur = float(row.iloc[2]) if pd.notna(row.iloc[2]) else None
                    analyst_count = int(row.iloc[1]) if pd.notna(row.iloc[1]) else 0
                elif i == 1:
                    eps_next = float(row.iloc[2]) if pd.notna(row.iloc[2]) else None
        except (ValueError, IndexError):
            pass

    pe_fwd = price / eps_cur if eps_cur else float("inf")
    cagr = (eps_next / eps_cur - 1) if (eps_cur and eps_next) else 0
    peg = pe_fwd / (cagr * 100) if cagr > 0 else float("inf")
    digest = (
        math.log(pe_fwd / 30) / math.log(1 + cagr)
        if pe_fwd > 30 and cagr > 0 else 0
    )

    return {
        "name": quote["name"],
        "price": price,
        "mcap_yi": quote["mcap_yi"],
        "pe_ttm": quote["pe_ttm"],
        "pb": quote["pb"],
        "eps_cur": eps_cur,
        "eps_next": eps_next,
        "pe_fwd": round(pe_fwd, 1) if eps_cur else None,
        "cagr_pct": round(cagr * 100, 0) if cagr else None,
        "peg": round(peg, 2) if peg != float("inf") else None,
        "digest_years": round(digest, 1),
        "analyst_count": analyst_count,
    }


# =============================================================================
# 封装的适配器方法（供 fundamental_adapter.py 调用）
# =============================================================================

def get_realtime_quote(stock_code: str) -> Dict[str, Any]:
    """获取实时行情数据"""
    try:
        _, code = _cn_security(stock_code)
        quotes = tencent_quote([stock_code])
        if code in quotes:
            return {
                "status": "ok",
                "data": quotes[code],
                "source": "tencent",
            }
        return {"status": "no_data", "data": {}, "source": "tencent"}
    except Exception as e:
        logger.error(f"获取实时行情失败: {e}")
        if hasattr(e, "provenance"):
            provenance = e.provenance()
            if e.status == "cooldown":
                provenance.setdefault("request_count", 0)
            return {"status": e.status, "source": "tencent", "data": {}, "error": str(e),
                    "reason": e.reason, "provenance": provenance}
        return {"status": "error", "data": {}, "error": str(e)}


def get_margin_data(stock_code: str) -> Dict[str, Any]:
    """获取融资融券数据"""
    try:
        code = stock_code.replace("SH", "").replace("SZ", "").replace("BJ", "")
        data = margin_trading(code, page_size=30)
        if data:
            return {
                "status": "ok",
                "data": data,
                "source": "eastmoney_datacenter",
            }
        return {"status": "no_data", "data": [], "source": "eastmoney_datacenter"}
    except Exception as e:
        logger.error(f"获取融资融券数据失败: {e}")
        return _eastmoney_error(e, [])


def get_dragon_tiger_data(stock_code: str, trade_date: str = None) -> Dict[str, Any]:
    """获取龙虎榜数据"""
    try:
        code = stock_code.replace("SH", "").replace("SZ", "").replace("BJ", "")
        if trade_date is None:
            trade_date = datetime.now().strftime("%Y-%m-%d")
        data = dragon_tiger_board(code, trade_date)
        if data.get("records"):
            return {
                "status": "ok",
                "data": data,
                "source": "eastmoney_datacenter",
            }
        return {"status": "no_data", "data": data, "source": "eastmoney_datacenter"}
    except Exception as e:
        logger.error(f"获取龙虎榜数据失败: {e}")
        return _eastmoney_error(e, {})


def get_holder_data(stock_code: str) -> Dict[str, Any]:
    """获取股东户数数据"""
    try:
        code = stock_code.replace("SH", "").replace("SZ", "").replace("BJ", "")
        data = holder_num_change(code, page_size=10)
        if data:
            return {
                "status": "ok",
                "data": data,
                "source": "eastmoney_datacenter",
            }
        return {"status": "no_data", "data": [], "source": "eastmoney_datacenter"}
    except Exception as e:
        logger.error(f"获取股东户数数据失败: {e}")
        return _eastmoney_error(e, [])


def get_fund_flow(stock_code: str) -> Dict[str, Any]:
    """获取逐日资金流。仅在收到身份已校验的序列时附上证券及数据时点。"""
    try:
        data = stock_fund_flow_120d(stock_code)
        if data:
            market, code = _cn_security(stock_code)
            return {
                "status": "ok",
                "data": data,
                "source": "eastmoney_push2",
                "metadata": {
                    "security_code": code,
                    "market": market.upper(),
                    "market_code": int(market == "sh"),
                    "source": "eastmoney_push2his",
                    "source_url": STOCK_FLOW_HISTORY_URL,
                    "amount_unit": "CNY",
                    "trade_date": data[-1]["date"],
                    "as_of": data[-1]["date"],
                    "as_of_precision": "date",
                    "timezone": "Asia/Shanghai",
                    "data_mode": "historical",
                },
            }
        return {"status": "no_data", "data": [], "source": "eastmoney_push2"}
    except Exception as e:
        logger.error(f"获取资金流向数据失败: {e}")
        return _eastmoney_error(e, [])


def get_news(stock_code: str) -> Dict[str, Any]:
    """获取个股新闻"""
    try:
        code = stock_code.replace("SH", "").replace("SZ", "").replace("BJ", "")
        data = eastmoney_stock_news(code, page_size=20)
        if data:
            return {
                "status": "ok",
                "data": data,
                "source": "eastmoney_search",
            }
        return {"status": "no_data", "data": [], "source": "eastmoney_search"}
    except Exception as e:
        logger.error(f"获取个股新闻失败: {e}")
        return _eastmoney_error(e, [])


def get_announcements(stock_code: str) -> Dict[str, Any]:
    """获取公告数据"""
    try:
        code = stock_code.replace("SH", "").replace("SZ", "").replace("BJ", "")
        data = cninfo_announcements(code, page_size=30)
        if data:
            return {
                "status": "ok",
                "data": data,
                "source": "cninfo",
            }
        return {"status": "no_data", "data": [], "source": "cninfo"}
    except Exception as e:
        logger.error(f"获取公告数据失败: {e}")
        return {"status": "error", "data": [], "error": str(e)}


def get_financial_report(stock_code: str) -> Dict[str, Any]:
    """获取财报数据"""
    try:
        data = sina_financial_report(stock_code, report_type="lrb", num=8)
        if data:
            return {
                "status": "ok",
                "data": data,
                "source": "sina",
            }
        return {"status": "no_data", "data": [], "source": "sina"}
    except Exception as e:
        logger.error(f"获取财报数据失败: {e}")
        result = _eastmoney_error(e, [])
        reason = getattr(e, "reason", None)
        if reason:
            status = getattr(e, "status", None)
            result["error_kind"] = status if status in ("cooldown", "restricted") else reason
            details = getattr(e, "details", {})
            result.update({key: details[key] for key in ("request_count", "http_status") if key in details})
        return {**result, "source": "sina"}


def get_dividend_data(stock_code: str) -> Dict[str, Any]:
    """获取分红送转数据"""
    try:
        code = stock_code.replace("SH", "").replace("SZ", "").replace("BJ", "")
        data = dividend_history(code, page_size=20)
        if data:
            return {
                "status": "ok",
                "data": data,
                "source": "eastmoney_datacenter",
            }
        return {"status": "no_data", "data": [], "source": "eastmoney_datacenter"}
    except Exception as e:
        logger.error(f"获取分红送转数据失败: {e}")
        return _eastmoney_error(e, [])


def get_block_trade(stock_code: str) -> Dict[str, Any]:
    """获取大宗交易数据"""
    try:
        code = stock_code.replace("SH", "").replace("SZ", "").replace("BJ", "")
        data = block_trade(code, page_size=20)
        if data:
            return {
                "status": "ok",
                "data": data,
                "source": "eastmoney_datacenter",
            }
        return {"status": "no_data", "data": [], "source": "eastmoney_datacenter"}
    except Exception as e:
        logger.error(f"获取大宗交易数据失败: {e}")
        return _eastmoney_error(e, [])


def get_industry_comparison(top_n: int = 20) -> Dict[str, Any]:
    """获取行业板块排名"""
    try:
        data = industry_comparison(top_n)
        if data.get("top"):
            return {
                "status": "ok",
                "data": data,
                "source": "eastmoney_push2",
            }
        return {"status": "no_data", "data": data, "source": "eastmoney_push2"}
    except Exception as e:
        logger.error(f"获取行业板块排名失败: {e}")
        return _eastmoney_error(e, {})


def get_concept_blocks(stock_code: str) -> Dict[str, Any]:
    """获取概念板块归属"""
    try:
        data = eastmoney_concept_blocks(stock_code)
        return {"status": "ok" if data["boards"] else "no_data", "data": data,
                "source": "eastmoney"}
    except Exception as e:
        logger.error(f"获取概念板块归属失败: {e}")
        return _eastmoney_error(e, {})


def get_lockup_expiry(stock_code: str, trade_date: str = None) -> Dict[str, Any]:
    """获取限售解禁数据"""
    try:
        code = stock_code.replace("SH", "").replace("SZ", "").replace("BJ", "")
        if trade_date is None:
            trade_date = datetime.now().strftime("%Y-%m-%d")
        data = lockup_expiry(code, trade_date)
        if data.get("history") or data.get("upcoming"):
            return {
                "status": "ok",
                "data": data,
                "source": "eastmoney_datacenter",
            }
        return {"status": "no_data", "data": data, "source": "eastmoney_datacenter"}
    except Exception as e:
        logger.error(f"获取限售解禁数据失败: {e}")
        return _eastmoney_error(e, {})
