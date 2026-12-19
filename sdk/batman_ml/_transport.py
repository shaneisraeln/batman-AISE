"""Shared HTTP behavior: input encoding, retry policy, and error mapping.

Kept free of I/O so the sync and async clients behave identically.
"""

from __future__ import annotations

import math
import random
from typing import Any

import httpx

from batman_ml._version import __version__
from batman_ml.errors import (
    AuthenticationError,
    AuthorizationError,
    BatmanError,
    BlockedError,
    ConnectionError,
    NotFoundError,
    RateLimitedError,
    ServerError,
    TimeoutError,
    UpstreamError,
    ValidationError,
)

USER_AGENT = f"batman-ml/{__version__}"
_RETRY_STATUS = {500, 502, 503, 504}


def to_jsonable(x: Any) -> Any:
    """Convert arrays, dataframes and nested sequences to plain JSON values.

    numpy and pandas are supported without being imported or required.
    """
    if hasattr(x, "to_numpy"):  # pandas DataFrame / Series
        x = x.to_numpy()
    if hasattr(x, "tolist"):  # numpy array or scalar
        x = x.tolist()
    if isinstance(x, (list, tuple)):
        return [to_jsonable(v) for v in x]
    if isinstance(x, float) and not math.isfinite(x):
        raise ValidationError("Inputs contain NaN or infinity, which cannot be sent as JSON.")
    return x


def backoff(attempt: int) -> float:
    """Exponential delay with jitter: about 0.25s, 0.5s, 1s ... capped at 4s."""
    return min(4.0, 0.25 * 2**attempt) * (0.5 + random.random() / 2)


def should_retry_status(resp: httpx.Response) -> bool:
    if resp.status_code not in _RETRY_STATUS:
        return False
    # BATMAN already reached the protected model, so retrying would query it again.
    return not _is_upstream_failure(_detail(resp))


def should_retry_error(exc: httpx.HTTPError, idempotent: bool) -> bool:
    """After a read timeout the request may have been processed, so only
    idempotent requests are repeated. Failed connections are always safe."""
    return idempotent or isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout))


def map_exception(exc: httpx.HTTPError, base_url: str, timeout: float) -> BatmanError:
    if isinstance(exc, httpx.TimeoutException):
        return TimeoutError(f"BATMAN request timed out after {timeout}s")
    return ConnectionError(f"Could not reach BATMAN at {base_url}")


def parse_response(resp: httpx.Response) -> dict:
    """Return the JSON body, or raise the matching ``BatmanError``."""
    code = resp.status_code
    if 200 <= code < 300:
        try:
            return resp.json()
        except ValueError:
            raise ServerError("BATMAN returned a response that is not JSON. Check base_url.") from None

    detail = _detail(resp)
    if code == 401:
        raise AuthenticationError("Invalid, expired or missing BATMAN credential.")
    if code == 403:
        if isinstance(detail, dict) and detail.get("message") == "blocked":
            raise BlockedError("Request blocked by BATMAN policy.", detail)
        raise AuthorizationError(f"Not authorized: {detail}")
    if code == 404:
        raise NotFoundError(f"Not found: {detail}")
    if code == 429:
        raise RateLimitedError("Rate limited by BATMAN.", _retry_after(resp))
    if code in (400, 413, 422):
        raise ValidationError(f"Invalid request: {detail}")
    if code in (502, 504):
        if _is_upstream_failure(detail):
            raise UpstreamError("The protected model failed or is unreachable.")
        raise UpstreamError(f"Gateway error (HTTP {code}).")
    if code >= 500:
        raise ServerError(f"BATMAN server error (HTTP {code}).")
    raise BatmanError(f"Unexpected BATMAN response (HTTP {code}): {detail}")


def _is_upstream_failure(detail: Any) -> bool:
    return isinstance(detail, dict) and detail.get("message") == "upstream_error"


def _retry_after(resp: httpx.Response) -> float | None:
    try:
        return float(resp.headers["retry-after"])
    except (KeyError, ValueError):
        return None


def _detail(resp: httpx.Response) -> Any:
    try:
        data = resp.json()
    except ValueError:
        return resp.text[:200]
    return data.get("detail", data) if isinstance(data, dict) else data
