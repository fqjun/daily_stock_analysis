"""Public disclosure metadata for opt-in personal research."""

import json
import os
import re
import sqlite3
import threading
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

import requests

from . import shared_workspace

SSE = "https://query.sse.com.cn/security/stock/queryCompanyBulletin.do"
SZSE = "https://www.szse.cn/api/disc/announcement/annList"
PBOC = "https://www.pbc.gov.cn/goutongjiaoliu/113456/2986536/index.html"
_EXCHANGE_ROUTES = {SSE: ("sse.cn", "GET"), SZSE: ("szse.cn", "POST")}
_CAPABILITY = "exchange_disclosures"
_INTERVAL = 15
_CHINA = timezone(timedelta(hours=8))
_MAX_BODY = 512 * 1024
_GATE = threading.Lock()
_NEXT_REQUEST = {}


class DisclosureError(ValueError):
    def __init__(self, status, detail, *, reason=None, **diagnostics):
        super().__init__(detail)
        self.status = status
        self.reason = reason or status
        self.diagnostics = diagnostics

    def as_dict(self):
        return {"status": self.status, "reason": self.reason, **self.diagnostics}


@dataclass(frozen=True)
class Disclosure:
    title: str
    url: str
    published_on: date


def enabled():
    return os.getenv("OFFICIAL_DISCLOSURE_INTEL", "").strip().lower() in {"1", "true", "yes", "on"}


def shanghai_stock(code):
    match = re.fullmatch(r"(?:SH)?((?:600|601|603|605|688)\d{3})(?:\.SH)?", code.strip().upper(), re.ASCII)
    return match.group(1) if match else None


def shenzhen_stock(code):
    match = re.fullmatch(r"(?:SZ)?((?:000|001|002|003|300|301)\d{3})(?:\.SZ)?", code.strip().upper(), re.ASCII)
    return match.group(1) if match else None


def issuer_source(code):
    if not enabled():
        return None
    if issuer := shanghai_stock(code):
        return issuer, "上海证券交易所", sse_announcements
    if issuer := shenzhen_stock(code):
        return issuer, "深圳证券交易所", szse_announcements
    return None


def issuer_enabled(code):
    return issuer_source(code) is not None


def _send(endpoint, method, diagnostics, record_restriction, **kwargs):
    try:
        # Skip implicit netrc authentication while retaining the current network settings.
        send = requests.post if method == "POST" else requests.get
        diagnostics["request_count"] = 1
        with send(endpoint, timeout=(3, 5), stream=True, allow_redirects=False,
                  auth=lambda prepared: prepared, **kwargs) as response:
            retry_after = response.headers.get("Retry-After")
            diagnostics["http_status"] = response.status_code
            if response.status_code in (401, 403, 429, 451) or retry_after:
                cooldown = record_restriction(retry_after)
                raise DisclosureError("restricted", f"HTTP {response.status_code}，上游要求暂停访问",
                                      reason="provider_restriction", **diagnostics, **cooldown)
            if response.status_code != 200:
                raise DisclosureError("http_error", f"HTTP {response.status_code}", **diagnostics)
            body = bytearray()
            deadline = time.monotonic() + 8
            for chunk in response.iter_content(8192):
                body.extend(chunk)
                if len(body) > _MAX_BODY or time.monotonic() > deadline:
                    raise DisclosureError("response_limit", "公告正文超过读取预算", **diagnostics)
            return bytes(body)
    except requests.RequestException as exc:
        raise DisclosureError("network_error", type(exc).__name__, **diagnostics) from exc


def _read_local(endpoint, method, diagnostics, **kwargs):
    with _GATE:
        now = time.monotonic()
        if now < _NEXT_REQUEST.get(endpoint, 0):
            raise DisclosureError("cooldown", "新闻源请求间隔或访问限制尚未到期", **diagnostics)
        _NEXT_REQUEST[endpoint] = now + _INTERVAL

    def remember(retry_after):
        delay = 1800
        if retry_after:
            try:
                requested = (int(retry_after) if retry_after.isascii() and retry_after.isdigit()
                             else parsedate_to_datetime(retry_after).timestamp() - time.time())
                delay = max(delay, requested)
            except (ValueError, TypeError, OverflowError, OSError):
                pass
        with _GATE:
            _NEXT_REQUEST[endpoint] = max(_NEXT_REQUEST[endpoint], time.monotonic() + delay)
        return {"cooldown_scope": "endpoint", "cooldown_until_epoch": time.time() + delay}

    return _send(endpoint, method, diagnostics, remember, **kwargs)


def _read(endpoint, *, method="GET", **kwargs):
    from .base import DataFetchError

    named_operation = os.getenv("STOCK_DATA_SHARED_OPERATION_ID") is not None
    if endpoint == PBOC and method == "GET":
        if named_operation:
            raise DisclosureError("unsupported", "命名共享任务未覆盖央行 RSS",
                                  reason="pboc_disclosures_not_supported_in_shared_operation", request_count=0)
        return _read_local(endpoint, method, {"request_count": 0}, **kwargs)
    route = _EXCHANGE_ROUTES.get(endpoint)
    if route is None or route[1] != method:
        raise DisclosureError("unsupported", "未验证的交易所公告地址或方法", request_count=0)

    parts = urlsplit(endpoint)
    diagnostics = _exchange_diagnostics(endpoint, request_count=0)
    if not shared_workspace.shared_enabled(_CAPABILITY):
        if named_operation:
            raise DisclosureError("error", "命名共享任务未启用交易所公告护栏",
                                  reason="exchange_disclosures_protection_not_enabled", **diagnostics)
        return _read_local(endpoint, method, diagnostics, **kwargs)

    try:
        protection = shared_workspace.workspace_module("stock_data_shared.protection")
    except DataFetchError as exc:
        raise DisclosureError("error", "交易所公告共享护栏不可用",
                              reason="shared_storage_error", **diagnostics) from exc

    try:
        cache, _ = shared_workspace.shared_cache_for(_CAPABILITY)
        guard = protection.ProviderGuard(cache, route[0])

        def remember(retry_after):
            now = time.time()
            until = max(now + 1800, protection.retry_until(retry_after, now))
            guard.record("host", parts.hostname, until, "provider_restriction")
            return {"cooldown_scope": "host", "cooldown_until_epoch": until}

        with guard.permit("http", protection.current_budget(1, _INTERVAL), host=parts.hostname,
                          endpoint=parts.path, interval=_INTERVAL):
            return _send(endpoint, method, diagnostics, remember, **kwargs)
    except protection.ShareError as exc:
        cooldown = {key: exc.details[key] for key in ("cooldown_scope", "cooldown_until_epoch") if key in exc.details}
        raise DisclosureError(exc.status, exc.reason, reason=exc.reason, **diagnostics, **cooldown) from exc
    except (OSError, sqlite3.Error, DataFetchError) as exc:
        raise DisclosureError("error", "交易所公告共享存储不可用",
                              reason="shared_storage_error", **diagnostics) from exc


def _exchange_diagnostics(endpoint, *, request_count):
    parts = urlsplit(endpoint)
    return {"provider": _EXCHANGE_ROUTES[endpoint][0], "host": parts.hostname,
            "endpoint": parts.path, "request_count": request_count}


def _parse_announcements(parser, endpoint, body, code):
    try:
        return parser(body, code)
    except DisclosureError as exc:
        exc.diagnostics.update(_exchange_diagnostics(endpoint, request_count=1), http_status=200)
        raise


def parse_sse(body, code):
    try:
        text = body.decode("utf-8-sig").strip()
        if not text.startswith("{"):
            match = re.fullmatch(r"issuerDisclosure\s*\((.*)\)\s*;?", text, re.DOTALL)
            if match is None:
                raise ValueError("unexpected JSONP callback")
            text = match.group(1)
        payload = json.loads(text)
        page = payload.get("pageHelp")
        if payload.get("productId") != code or not isinstance(page, dict):
            raise ValueError("missing issuer or page metadata")
        rows = page.get("data")
        total = page.get("total")
        if (not isinstance(rows, list) or type(total) is not int or total < len(rows)
                or (total and not rows)):
            raise ValueError("invalid announcement list")
        results = []
        for row in rows:
            if row.get("SECURITY_CODE") != code:
                raise ValueError("unexpected issuer code")
            title = row["TITLE"].strip()
            path = row["URL"]
            if not title or not re.fullmatch(
                r"/disclosure/listedinfo/announcement/[-A-Za-z0-9_/]+\.pdf", path
            ):
                raise ValueError("missing title or unexpected PDF URL")
            results.append(Disclosure(title, f"https://static.sse.com.cn{path}", date.fromisoformat(row["SSEDATE"])))
        return results
    except (KeyError, ValueError, AttributeError, TypeError) as exc:
        raise DisclosureError("parse_error", "上交所公告缺少有效结构、证券身份或日期") from exc


def parse_pboc(body):
    try:
        if b"\0" in body or re.search(rb"<!\s*(?:DOCTYPE|ENTITY)\b", body, re.IGNORECASE):
            raise ValueError("unexpected feed XML declaration")
        root = ET.fromstring(body)
        channel = root.find("channel")
        if root.tag != "rss" or channel is None:
            raise ValueError("missing RSS channel")
        results = []
        for row in channel.findall("item"):
            title = (row.findtext("title") or "").strip()
            link = (row.findtext("link") or "").strip()
            link = link.removeprefix("https://").removeprefix("http://")
            stamp = parsedate_to_datetime(row.findtext("pubDate") or "")
            if not title or stamp.tzinfo is None or not re.fullmatch(
                r"www\.pbc\.gov\.cn/goutongjiaoliu/[0-9/]+/index\.html", link
            ):
                raise ValueError("invalid official item date or link")
            results.append(Disclosure(title, f"https://{link}", stamp.astimezone(_CHINA).date()))
        return results
    except (ET.ParseError, ValueError, TypeError, OverflowError) as exc:
        raise DisclosureError("parse_error", "央行 RSS 缺少有效结构、链接或发布日期") from exc


def parse_szse(body, code):
    try:
        payload = json.loads(body)
        rows = payload.get("data")
        total = payload.get("announceCount")
        if (not isinstance(rows, list) or type(total) is not int or total < len(rows)
                or (total and not rows)):
            raise ValueError("invalid announcement list")
        results = []
        for row in rows:
            if row.get("secCode") != [code] or row.get("channelCode") not in (None, "listedNotice_disc"):
                raise ValueError("unexpected issuer or disclosure channel")
            title = row["title"].strip()
            path = row["attachPath"]
            if not title or not re.fullmatch(
                r"/(?:download/)?disc/disk03/finalpage/\d{4}-\d{2}-\d{2}/[-A-Za-z0-9]+\.pdf",
                path, re.IGNORECASE | re.ASCII,
            ):
                raise ValueError("missing title or unexpected PDF URL")
            stamp = datetime.fromisoformat(row["publishTime"])
            day = stamp.astimezone(_CHINA).date() if stamp.tzinfo else stamp.date()
            results.append(Disclosure(title, f"https://disc.static.szse.cn{path}", day))
        return results
    except (KeyError, ValueError, AttributeError, TypeError, OverflowError) as exc:
        raise DisclosureError("parse_error", "深交所公告缺少有效结构、证券身份或日期") from exc


def _recent(rows, days, limit):
    today = datetime.now(_CHINA).date()
    start = today - timedelta(days=max(1, min(days, 30)) - 1)
    unique = {}
    for row in sorted(rows, key=lambda item: item.published_on, reverse=True):
        if start <= row.published_on <= today:
            unique.setdefault(row.url, row)
    return list(unique.values())[:limit]


def sse_announcements(code, *, days, limit=3):
    if shanghai_stock(code) != code:
        raise DisclosureError("unsupported", "该公告入口只覆盖上交所 A 股")
    body = _read(
        SSE,
        params={
            "productId": code, "isPagination": "true", "reportType": "ALL",
            "securityType": "0101,120100,020100,020200,120200", "jsonCallBack": "issuerDisclosure",
            "pageHelp.pageSize": "10", "pageHelp.pageCount": "50", "pageHelp.pageNo": "1",
            "pageHelp.beginPage": "1", "pageHelp.endPage": "1",
        },
        headers={"Referer": f"https://www.sse.com.cn/assortment/stock/list/info/announcement/index.shtml?productId={code}"},
    )
    return _recent(_parse_announcements(parse_sse, SSE, body, code), days, limit)


def szse_announcements(code, *, days, limit=3):
    if shenzhen_stock(code) != code:
        raise DisclosureError("unsupported", "该公告入口只覆盖深交所 A 股")
    today = datetime.now(_CHINA).date()
    start = today - timedelta(days=max(1, min(days, 30)) - 1)
    body = _read(
        SZSE, method="POST",
        json={"stock": [code], "channelCode": ["listedNotice_disc"],
              "seDate": [start.isoformat(), today.isoformat()], "pageNum": 1, "pageSize": 10},
        headers={"Referer": "https://www.szse.cn/disclosure/listed/notice/index.html"},
    )
    return _recent(_parse_announcements(parse_szse, SZSE, body, code), days, limit)


def pboc_updates(*, days=3, limit=3):
    return _recent(parse_pboc(_read(PBOC)), days, limit)
