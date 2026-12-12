"""Cooperative deadline shared by the manager and its network workers."""

from contextvars import ContextVar
from os import getenv
from threading import Event
from time import monotonic

import requests


_current_budget = ContextVar("provider_request_budget", default=None)


def named_operation_active():
    return getenv("STOCK_DATA_SHARED_OPERATION_ID") is not None


class ProviderRequestStopped(RuntimeError):
    """The current attempt stopped before sending an upstream request."""
    def __init__(self, status, reason, *, scope=None, until=None):
        super().__init__(f"{status}: {reason}")
        self.status = status
        self.reason = reason
        self.scope = scope
        self.until = until
        self.request_count = 0


class RequestBudget:
    def __init__(self, seconds):
        self.deadline = monotonic() + max(0.0, seconds)
        self.parent = _current_budget.get()
        self.cancelled = Event()

    def remaining(self):
        if self.cancelled.is_set():
            return 0.0
        remaining = max(0.0, self.deadline - monotonic())
        if self.parent is not None:
            return min(remaining, self.parent.remaining())
        return remaining

    def run(self, task, *args, **kwargs):
        token = _current_budget.set(self)
        try:
            check_request_budget()
            return task(*args, **kwargs)
        finally:
            _current_budget.reset(token)


def check_request_budget():
    budget = _current_budget.get()
    if budget is not None and budget.remaining() <= 0:
        raise TimeoutError("provider request budget expired")


def request_timeout(timeout):
    """Check the budget at the request boundary and cap the transport timeout."""
    budget = _current_budget.get()
    if budget is None:
        return timeout
    remaining = budget.remaining()
    if remaining <= 0:
        raise TimeoutError("provider request budget expired")
    # Requests accepts positive values only. Each socket phase is bounded
    # separately. An in-flight read is still not cancelled by this helper.
    if isinstance(timeout, tuple):
        return tuple(min(value, remaining) if value is not None else remaining for value in timeout)
    return min(timeout, remaining) if timeout is not None else remaining


def _error_chain(error):
    seen, pending = set(), [error]
    while pending:
        error = pending.pop()
        if not isinstance(error, BaseException) or id(error) in seen:
            continue
        seen.add(id(error))
        yield error
        # SDKs may store the original exception as an argument or retry reason.
        pending.extend((*error.args, getattr(error, "reason", None), error.__cause__ or error.__context__))


def restriction_response(error):
    """Return a definite HTTP rejection exposed by the transport or SDK."""
    for error in _error_chain(error):
        if isinstance(error, requests.HTTPError) and error.response is not None:
            response = error.response
            if response.status_code in (401, 403, 429, 451) or (
                response.status_code == 503 and response.headers.get("Retry-After")
            ):
                return response
    return None


def http_restricted(error):
    return restriction_response(error) is not None or any(
        isinstance(cause, ProviderRequestStopped) and cause.status in ("cooldown", "restricted")
        for cause in _error_chain(error)
    )


def request_timed_out(error):
    """Recognize both a caller deadline and a Requests transport timeout."""
    return isinstance(error, (TimeoutError, requests.Timeout)) or any(
        isinstance(cause, ProviderRequestStopped) and cause.status == "timeout"
        for cause in _error_chain(error)
    )


def request_budget_exhausted(error):
    return any(isinstance(cause, ProviderRequestStopped) and cause.reason == "request_budget_exhausted"
               for cause in _error_chain(error))
