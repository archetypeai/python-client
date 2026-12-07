"""When to send a request again, and how long to wait first."""

import random
from collections.abc import Mapping

import requests
from urllib3.exceptions import MaxRetryError, NewConnectionError

# Statuses an idempotent request is sent again for.
RETRYABLE_STATUSES = frozenset({408, 429, 500, 502, 503, 504})
# Statuses any request is sent again for when the server gives a Retry-After: the
# platform sets it only when it refused the request before doing any work.
RETRY_AFTER_STATUSES = frozenset({429, 503})
# Upper bound on one wait between attempts, whatever Retry-After asks for.
MAX_RETRY_DELAY_SEC = 30.0
# Wait before the first retry without a Retry-After; it doubles on each retry.
BASE_RETRY_DELAY_SEC = 1.0


def parse_retry_after(headers: Mapping[str, str] | None) -> float | None:
    """Reads a Retry-After header given in seconds. Returns None when absent or not a number."""
    if not headers:
        return None
    value = headers.get("Retry-After")
    if value is None:
        return None
    try:
        return min(max(float(value), 0.0), MAX_RETRY_DELAY_SEC)
    except (TypeError, ValueError):
        return None


def retry_delay_sec(attempt: int, retry_after_sec: float | None = None) -> float:
    """How long to wait before retry number attempt + 1.

    Retry-After wins when given. Otherwise 1s, 2s, 4s, ... plus up to 25% jitter, capped at 30s.
    """
    if retry_after_sec is not None:
        return retry_after_sec
    backoff = min(BASE_RETRY_DELAY_SEC * 2**attempt, MAX_RETRY_DELAY_SEC)
    return min(backoff + random.uniform(0, backoff * 0.25), MAX_RETRY_DELAY_SEC)


def was_never_sent(error: requests.RequestException) -> bool:
    """True when the request failed before reaching the server: a connect timeout or a refused connection."""
    if isinstance(error, requests.ConnectTimeout):
        return True
    if isinstance(error, (requests.exceptions.SSLError, requests.exceptions.ProxyError)):
        return False
    if isinstance(error, requests.ConnectionError) and error.args:
        reason = error.args[0]
        if isinstance(reason, MaxRetryError):
            reason = reason.reason
        return isinstance(reason, NewConnectionError)
    return False


def is_retryable_network_error(error: requests.RequestException, idempotent: bool) -> bool:
    """Whether a request that raised error can be sent again.

    A request that never reached the server is always safe to resend. One that may
    have reached it (read timeout, dropped connection) is resent only when idempotent.
    TLS and proxy errors are not transient.
    """
    if isinstance(error, (requests.exceptions.SSLError, requests.exceptions.ProxyError)):
        return False
    if was_never_sent(error):
        return True
    return idempotent and isinstance(
        error, (requests.ReadTimeout, requests.ConnectionError, requests.exceptions.ChunkedEncodingError)
    )
