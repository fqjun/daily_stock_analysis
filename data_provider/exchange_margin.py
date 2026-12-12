"""Use the workspace exchange adapters for an explicitly dated margin request."""

from datetime import date
from math import isfinite
import re
import time

from .shared_workspace import shared_enabled, workspace_module


_ROUTES = {
    "SH": ("sse_margin", "sse.cn", ("60", "68"),
           ("510", "511", "512", "513", "515", "516", "517", "518", "560", "561", "562", "563", "588", "589")),
    "SZ": ("szse_margin", "szse.cn", ("00", "30"), ("159",)),
}
_FIELDS = {
    "rzye": "rz_balance", "rqye": "rq_balance", "rzrqye": "rzrq_balance",
    "rzmre": "rz_buy", "rqmcl": "rq_sell_volume", "rzche": "rz_repay",
    "rqyl": "rq_volume", "rqchl": "rq_repay_volume",
}


def dated_margin_context(manager, stock_code, trade_date, timeout):
    def result(status, *, source=None, reason=None, count=0, payload=None, duration=0,
               observation=None, diagnostics=None):
        data = {"requested_date": trade_date, "request_count": count}
        if source:
            data["source"] = source
        if reason:
            data["reason"] = reason
        if diagnostics:
            data.update({key: diagnostics[key] for key in ("http_status", "exception_type", "cooldown_until_epoch", "shared_failure_replayed")
                         if key in diagnostics})
        if payload is not None:
            data.update(market=market, mode=payload["mode"], fetched_at=payload["fetched_at"],
                        source_url=payload["source_url"],
                        units={"amount": payload["unit_amount"], "volume": payload["unit_quantity"]})
            if "shared_cache" in payload:
                data.update(shared_cache=payload["shared_cache"], workbook_sha256=payload["workbook_sha256"])
        if observation is not None:
            data.update(trade_date=observation["date"], security_type=security_type,
                        margin={key: observation.get(field) for key, field in _FIELDS.items()})
        chain = [{"provider": source, "result": status, "duration_ms": duration}] if source else []
        errors = [reason] if status not in ("ok", "partial", "no_data") and reason else []
        return manager._build_fundamental_block(status, data, chain, errors)

    try:
        if not isinstance(trade_date, str) or date.fromisoformat(trade_date).isoformat() != trade_date:
            raise ValueError
    except ValueError:
        return result("error", reason="invalid_trade_date")
    match = re.fullmatch(r"([0-9]{6})\.(SH|SZ)", stock_code.strip().upper()) if isinstance(stock_code, str) else None
    if not match:
        return result("not_supported", reason="exchange_qualified_sh_or_sz_required")
    code, market = match.groups()
    capability, source, stock_prefixes, etf_prefixes = _ROUTES[market]
    if code.startswith(stock_prefixes):
        security_type = "a_share"
    elif code.startswith(etf_prefixes):
        security_type = "etf"
    else:
        return result("not_supported", reason="unsupported_exchange_margin_security")
    if not shared_enabled(capability):
        return result("not_enabled", source=source, reason="exchange_margin_not_enabled")
    if not isfinite(timeout) or timeout <= 0:
        return result("timeout", source=source, reason="margin_deadline_exhausted")

    deadline = time.monotonic() + timeout

    def fetch():
        exchange = workspace_module("\u6295\u7814\u4f1a.\u53d6\u6570.astock.margin_" + ("sse" if market == "SH" else "szse"))
        protection = workspace_module("stock_data_shared.protection")
        cache = workspace_module("stock_data_shared.cache")
        route = exchange.stock_session if market == "SH" else exchange.cross_section
        try:
            with protection.operation_budget(1 if market == "SH" else 2, max(0, deadline - time.monotonic())):
                return route(trade_date, f"{code}.{market}"), None
        except exchange.net.DataSourceError as exc:
            return None, exc.as_dict()
        except cache.ShareError as exc:
            return None, {"status": "error", "reason": exc.reason, "request_count": 0}
        except ValueError:
            return None, {"status": "error", "reason": "invalid_exchange_margin_request", "request_count": 0}

    value, error, elapsed = manager._run_with_timeout(fetch, timeout, "dated_exchange_margin")
    if error is not None:
        timed_out = "timeout" in error
        return result("timeout" if timed_out else "error", source=source,
                      reason="margin_deadline_exhausted" if timed_out else "margin_worker_failed",
                      count=None, duration=elapsed)
    payload, failure = value
    if failure is not None:
        return result(failure["status"], source=source, reason=failure["reason"],
                      count=failure.get("request_count"), duration=elapsed, diagnostics=failure)

    count = payload["request_count"]
    rows = payload["rows"]
    if payload["status"] == "no_data" and not rows:
        return result("no_data", source=source, reason=payload["reason"], count=count, payload=payload, duration=elapsed)
    if (payload["status"] != "ok" or len(rows) != 1 or
            (rows[0]["code"], rows[0]["market"], rows[0]["date"]) != (code, market, trade_date)):
        return result("error", source=source, reason="exchange_margin_observation_mismatch",
                      count=count, duration=elapsed)
    core_fields = ("rz_balance", "rq_balance", "rzrq_balance", "rz_buy", "rq_sell_volume")
    status = "ok" if all(rows[0].get(field) is not None for field in core_fields) else "partial"
    return result(status, source=source, count=count, payload=payload, duration=elapsed, observation=rows[0])
