"""Clients for the BATMAN inference API.

``BatmanClient`` and ``AsyncBatmanClient`` send inputs through BATMAN to your
protected model. ``protect()`` wraps a client so it can stand in for a model
object. To manage projects and review threats, see ``batman_ml.management``.

The API key is sent only in the ``x-api-key`` header and never appears in
``repr()`` or exception messages.
"""

from __future__ import annotations

import asyncio
import os
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

from batman_ml import _transport as t
from batman_ml.errors import (
    AuthenticationError,
    BatmanError,
    BlockedError,
    EscalatedError,
    RateLimitedError,
)

DEFAULT_BASE_URL = "http://127.0.0.1:8000"
KEY_PREFIX = "bm_live_"


@dataclass
class PredictionResult:
    """A security decision, plus the model's prediction when it was allowed."""

    allowed: bool
    action: str
    threat_type: str
    threat_level: str
    prediction: Any = field(repr=False)
    request_id: str
    latency_ms: float
    raw: dict = field(default_factory=dict, repr=False)

    @property
    def reason(self) -> str:
        return self.raw.get("reason") or ""

    @property
    def evidence(self) -> list[str]:
        """Human-readable signals behind the decision."""
        return list((self.raw.get("evidence") or {}).get("evidence") or [])

    @property
    def note(self) -> str | None:
        """Extra context, e.g. ``rate_limited`` or ``no_upstream_configured``."""
        return self.raw.get("note")


class _ClientBase:
    """Configuration and request building shared by the sync and async clients."""

    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        timeout: float = 30.0,
        max_retries: int = 2,
        raise_on_block: bool = False,
    ):
        key = api_key or os.getenv("BATMAN_API_KEY")
        if not key:
            raise AuthenticationError("No API key provided. Pass api_key= or set BATMAN_API_KEY.")
        if not key.startswith(KEY_PREFIX):
            raise AuthenticationError(f"API key must start with {KEY_PREFIX!r}.")
        self.base_url = (base_url or os.getenv("BATMAN_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")
        self.timeout = timeout
        self.max_retries = max(0, int(max_retries))
        self.raise_on_block = raise_on_block
        self._http_options = {
            "base_url": self.base_url,
            "timeout": timeout,
            "headers": {"x-api-key": key, "user-agent": t.USER_AGENT},
        }

    def __repr__(self) -> str:
        return f"{type(self).__name__}(base_url={self.base_url!r})"

    @staticmethod
    def _predict_body(inputs: Any, session_id: str | None, analyze_only: bool) -> dict:
        body: dict[str, Any] = {"inputs": t.to_jsonable(inputs)}
        if session_id:
            body["session_id"] = session_id
        if analyze_only:
            body["analyze_only"] = True
        return body

    @staticmethod
    def _feedback_params(request_id: str, label: str, note: str) -> dict:
        return {"request_id": request_id, "label": label, "analyst_note": note}

    def _finish_predict(self, data: dict) -> PredictionResult:
        result = _parse(data)
        if self.raise_on_block and result.action == "BLOCK":
            raise BlockedError("Request blocked by BATMAN policy.", data)
        return result


class BatmanClient(_ClientBase):
    """Synchronous client. Safe to share between threads.

    Args:
        api_key: BATMAN key (``bm_live_...``), or set ``BATMAN_API_KEY``.
        base_url: BATMAN API URL, or set ``BATMAN_BASE_URL``.
        timeout: per-request timeout in seconds.
        max_retries: retries for failed connections and transient 5xx errors.
        raise_on_block: also raise when a server reports BLOCK in a normal
            response. A hosted server in enforce mode rejects blocked requests
            outright, which raises ``BlockedError`` regardless.
    """

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self._client = httpx.Client(**self._http_options)

    def predict(self, inputs: Any, session_id: str | None = None) -> PredictionResult:
        """Send inputs through BATMAN to the protected model.

        Pass a stable ``session_id`` per end user: detection looks at behavior
        across a session, and unrelated users should not share one.

        Raises ``BlockedError`` if policy blocks the request. Rate-limited and
        escalated requests return a result with ``allowed=False``.
        """
        return self._finish_predict(
            self._request("POST", "/v1/predict", json=self._predict_body(inputs, session_id, False))
        )

    def analyze(self, inputs: Any, session_id: str | None = None) -> PredictionResult:
        """Return the decision without calling the model. Never raises on BLOCK."""
        try:
            data = self._request(
                "POST", "/v1/predict", json=self._predict_body(inputs, session_id, True)
            )
        except BlockedError as exc:
            data = exc.decision
        return _parse(data)

    def feedback(self, request_id: str, label: str, note: str = "") -> None:
        """Label a decision: TRUE_POSITIVE, FALSE_POSITIVE, TRUE_NEGATIVE,
        FALSE_NEGATIVE or UNCERTAIN."""
        self._request(
            "POST", "/v1/data/feedback", params=self._feedback_params(request_id, label, note)
        )

    def health(self) -> dict:
        return self._request("GET", "/v1/health")

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> BatmanClient:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def _request(self, method: str, path: str, **kwargs: Any) -> dict:
        return send(self._client, self, method, path, **kwargs)


class AsyncBatmanClient(_ClientBase):
    """Asynchronous counterpart of :class:`BatmanClient` with the same behavior."""

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self._client = httpx.AsyncClient(**self._http_options)

    async def predict(self, inputs: Any, session_id: str | None = None) -> PredictionResult:
        body = self._predict_body(inputs, session_id, False)
        return self._finish_predict(await self._request("POST", "/v1/predict", json=body))

    async def analyze(self, inputs: Any, session_id: str | None = None) -> PredictionResult:
        body = self._predict_body(inputs, session_id, True)
        try:
            data = await self._request("POST", "/v1/predict", json=body)
        except BlockedError as exc:
            data = exc.decision
        return _parse(data)

    async def feedback(self, request_id: str, label: str, note: str = "") -> None:
        params = self._feedback_params(request_id, label, note)
        await self._request("POST", "/v1/data/feedback", params=params)

    async def health(self) -> dict:
        return await self._request("GET", "/v1/health")

    async def close(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> AsyncBatmanClient:
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.close()

    async def _request(self, method: str, path: str, **kwargs: Any) -> dict:
        for attempt in range(self.max_retries + 1):
            last = attempt == self.max_retries
            try:
                resp = await self._client.request(method, path, **kwargs)
            except httpx.HTTPError as exc:
                if last or not t.should_retry_error(exc, method == "GET"):
                    raise t.map_exception(exc, self.base_url, self.timeout) from exc
            else:
                if last or not t.should_retry_status(resp):
                    return t.parse_response(resp)
            await asyncio.sleep(t.backoff(attempt))
        raise AssertionError("unreachable")


def send(client: httpx.Client, config: Any, method: str, path: str, **kwargs: Any) -> dict:
    """Synchronous request loop, shared with the management client."""
    for attempt in range(config.max_retries + 1):
        last = attempt == config.max_retries
        try:
            resp = client.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            if last or not t.should_retry_error(exc, method == "GET"):
                raise t.map_exception(exc, config.base_url, config.timeout) from exc
        else:
            if last or not t.should_retry_status(resp):
                return t.parse_response(resp)
        time.sleep(t.backoff(attempt))
    raise AssertionError("unreachable")


def _parse(data: dict) -> PredictionResult:
    return PredictionResult(
        allowed=data.get("action") in ("ALLOW", "LOG"),
        action=data.get("action", "UNKNOWN"),
        threat_type=data.get("threat_type", "NONE"),
        threat_level=data.get("threat_level", "NONE"),
        prediction=data.get("prediction"),
        request_id=data.get("request_id", ""),
        latency_ms=float(data.get("latency_ms") or 0.0),
        raw=data,
    )


class ProtectedModel:
    """Stand-in for a model object; created by :func:`protect`.

    ``predict`` returns the model's output and raises when there is none, so a
    withheld prediction can never be mistaken for a real one.
    """

    def __init__(self, client: BatmanClient, session_id: str | None = None):
        self._client = client
        self._session_id = session_id

    def predict(self, X: Any, session_id: str | None = None) -> Any:
        """Return the prediction, or raise ``BlockedError``, ``RateLimitedError``
        or ``EscalatedError`` if BATMAN withheld it."""
        result = self.predict_secure(X, session_id)
        if result.action == "RATE_LIMIT":
            raise RateLimitedError("Rate limited by BATMAN.", decision=result.raw)
        if result.action == "ESCALATE":
            raise EscalatedError("Held for review by BATMAN.", result.raw)
        if not result.allowed:
            raise BlockedError("Request blocked by BATMAN policy.", result.raw)
        if result.note == "no_upstream_configured":
            raise BatmanError(
                "BATMAN allowed the request, but this model has no upstream URL configured."
            )
        return result.prediction

    def predict_secure(self, X: Any, session_id: str | None = None) -> PredictionResult:
        """Return the full BATMAN result (decision and prediction)."""
        return self._client.predict(X, session_id=session_id or self._session_id)

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> ProtectedModel:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


def protect(
    model: Any = None,
    api_key: str | None = None,
    base_url: str | None = None,
    session_id: str | None = None,
    timeout: float = 30.0,
    raise_on_block: bool = False,
) -> ProtectedModel:
    """Route inference for a model registered with BATMAN.

    The model itself runs behind the BATMAN API, so ``model`` is accepted only
    for call-site symmetry; it is ignored and never sent anywhere::

        protected = protect(api_key="bm_live_xxx", base_url="https://api.batman.example")
        prediction = protected.predict(X)
    """
    client = BatmanClient(
        api_key=api_key, base_url=base_url, timeout=timeout, raise_on_block=raise_on_block
    )
    return ProtectedModel(client, session_id=session_id)
