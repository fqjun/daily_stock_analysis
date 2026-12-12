"""Connect the DSA-owned Eastmoney boundaries to the opt-in workspace guard."""

from contextlib import contextmanager

from src.patches.eastmoney_patch import eastmoney_patch_active
from .request_budget import (
    ProviderRequestStopped, check_request_budget, named_operation_active, request_timeout, restriction_response,
)
from .shared_workspace import shared_cache_for


def require_named_eastmoney_guard(configured):
    if configured is None and named_operation_active():
        raise ProviderRequestStopped("unsupported", "eastmoney_protection_not_enabled")


def configured_eastmoney():
    configured = shared_cache_for("eastmoney_protection")
    require_named_eastmoney_guard(configured)
    return configured


@contextmanager
def _managed_attempt():
    from stock_data_shared.protection import ProtectionError

    if eastmoney_patch_active():
        raise ProviderRequestStopped("restricted", "incompatible_legacy_request_patch")
    try:
        yield
    except ProtectionError as exc:
        raise ProviderRequestStopped(exc.status, exc.reason, scope=exc.scope, until=exc.until) from exc


@contextmanager
def pagination_budget(configured, pages, seconds):
    if configured is None:
        yield
        return
    from stock_data_shared.protection import operation_budget

    with operation_budget(pages, request_timeout(seconds)):
        yield


def protected_request(send, url, configured, *, interval=1.0):
    from stock_data_shared.eastmoney import request

    with _managed_attempt():
        return request(send, url, configured[0], interval=interval, before_send=check_request_budget)


def protected_sdk_call(call, endpoint, **kwargs):
    configured = configured_eastmoney()
    if configured is None:
        return call(**kwargs)
    from stock_data_shared.eastmoney import sdk_query

    with _managed_attempt():
        return sdk_query(lambda: call(**kwargs), endpoint, configured[0], restriction_response=restriction_response,
                         before_send=check_request_budget)


def protected_paged_sdk_call(call, endpoint):
    """Reject legacy SDK pagination with unobservable per-page limits in managed mode."""
    require_observable_transport(endpoint, reason="sdk_pagination_unbounded")
    return call()


def require_observable_transport(endpoint, *, reason):
    """Reject an SDK whose HTTP status or transmissions cannot honor the shared boundary."""
    configured = configured_eastmoney()
    if configured is None:
        return
    from stock_data_shared.eastmoney import check_cooldown

    with _managed_attempt():
        check_cooldown(endpoint, configured[0])
        check_request_budget()
        raise ProviderRequestStopped("unsupported", reason)
