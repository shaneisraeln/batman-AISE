"""Behavior added in 0.2.0. No live server: httpx MockTransport throughout."""

import asyncio
import json

import httpx
import pytest

import batman_ml.client as client_module
from batman_ml import (
    AsyncBatmanClient,
    BatmanClient,
    BatmanError,
    BlockedError,
    EscalatedError,
    ManagementClient,
    NotFoundError,
    ProtectedModel,
    RateLimitedError,
    UpstreamError,
    ValidationError,
)
from batman_ml import AuthenticationError, AuthorizationError, ServerError
from batman_ml import TimeoutError as BatmanTimeout

KEY = "bm_live_testtokentokentoken"
TOKEN = "bm_pat_testtokentokentoken"
BLOCKED = {"detail": {"message": "blocked", "action": "BLOCK", "request_id": "req_b",
                      "threat_type": "MODEL_EXTRACTION",
                      "evidence": {"evidence": ["high request rate"]}}}


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr(client_module.t, "backoff", lambda attempt: 0)


def _mock(c, handler, cls=httpx.Client):
    c._client = cls(base_url="http://b.test", transport=httpx.MockTransport(handler),
                    headers=dict(c._client.headers))
    return c


def sync(handler, **kw):
    return _mock(BatmanClient(api_key=KEY, base_url="http://b.test", **kw), handler)


def mgmt(handler):
    return _mock(ManagementClient(access_token=TOKEN, base_url="http://b.test"), handler)


def reply(body, status=200):
    return lambda request: httpx.Response(status, json=body)


# --- protect(): a withheld prediction must never look like a real one ---
@pytest.mark.parametrize("action,error", [
    ("RATE_LIMIT", RateLimitedError), ("ESCALATE", EscalatedError), ("BLOCK", BlockedError),
])
def test_protected_model_raises_when_prediction_is_withheld(action, error):
    model = ProtectedModel(sync(reply({"action": action, "prediction": None, "request_id": "r"})))
    with pytest.raises(error) as exc:
        model.predict([[1.0]])
    assert exc.value.decision["request_id"] == "r"


def test_protected_model_reports_missing_upstream():
    body = {"action": "ALLOW", "prediction": None, "note": "no_upstream_configured"}
    with pytest.raises(BatmanError, match="no upstream URL"):
        ProtectedModel(sync(reply(body))).predict([[1.0]])


def test_analyze_returns_block_instead_of_raising():
    result = sync(reply(BLOCKED, 403)).analyze([[1.0]])
    assert (result.allowed, result.action, result.request_id) == (False, "BLOCK", "req_b")
    assert result.evidence == ["high request rate"]


# --- retries ---
def _counting(handler):
    calls = []

    def wrapped(request):
        calls.append(request)
        return handler(request)

    return calls, wrapped


def test_predict_is_not_repeated_after_read_timeout():
    def slow(request):
        raise httpx.ReadTimeout("slow")

    calls, handler = _counting(slow)
    c = sync(handler)
    with pytest.raises(BatmanTimeout):
        c.predict([[1.0]])
    assert len(calls) == 1
    with pytest.raises(BatmanTimeout):
        c.health()
    assert len(calls) == 1 + 3


def test_connect_error_is_retried():
    def flaky(request):
        if len(calls) < 3:
            raise httpx.ConnectError("refused")
        return httpx.Response(200, json={"action": "ALLOW", "prediction": [1]})

    calls, handler = _counting(flaky)
    assert sync(handler).predict([[1.0]]).prediction == [1]


def test_upstream_failure_is_not_retried():
    calls, handler = _counting(reply({"detail": {"message": "upstream_error"}}, 502))
    with pytest.raises(UpstreamError):
        sync(handler).predict([[1.0]])
    assert len(calls) == 1


# --- inputs and responses ---
def test_nan_is_rejected_before_sending():
    calls, handler = _counting(reply({}))
    with pytest.raises(ValidationError, match="NaN"):
        sync(handler).predict([[float("nan")]])
    assert not calls


def test_dataframe_like_inputs():
    class Frame:
        def to_numpy(self):
            class Array:
                def tolist(self):
                    return [[1.0, 2.0]]
            return Array()

    calls, handler = _counting(reply({"action": "ALLOW"}))
    sync(handler).predict(Frame())
    assert json.loads(calls[0].content)["inputs"] == [[1.0, 2.0]]


def test_html_response_is_a_clear_error():
    with pytest.raises(ServerError, match="base_url"):
        sync(lambda r: httpx.Response(200, text="<html>")).health()


def test_feedback():
    calls, handler = _counting(reply({"status": "recorded"}))
    sync(handler).feedback("req_1", "FALSE_POSITIVE", "batch job")
    assert calls[0].url.path == "/v1/data/feedback"
    assert calls[0].url.params["label"] == "FALSE_POSITIVE"


# --- async ---
def test_async_client():
    async def run():
        c = AsyncBatmanClient(api_key=KEY, base_url="http://b.test")
        responses = iter([
            httpx.Response(503, json={}),
            httpx.Response(200, json={"action": "ALLOW", "prediction": [1]}),
            httpx.Response(403, json=BLOCKED),
            httpx.Response(403, json=BLOCKED),
        ])
        async with _mock(c, lambda r: next(responses), httpx.AsyncClient):
            assert (await c.predict([[1.0]])).prediction == [1]
            assert (await c.analyze([[1.0]])).action == "BLOCK"
            with pytest.raises(BlockedError):
                await c.predict([[1.0]])

    asyncio.run(run())


# --- management ---
def test_management_requires_token_and_url(monkeypatch):
    for name in ("BATMAN_ACCESS_TOKEN", "BATMAN_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(AuthenticationError):
        ManagementClient(base_url="http://b.test")
    with pytest.raises(AuthenticationError):
        ManagementClient(access_token=KEY, base_url="http://b.test")
    with pytest.raises(ValidationError):
        ManagementClient(access_token=TOKEN)


def test_iter_threats_follows_pages_and_keeps_filters():
    def handler(request):
        assert request.url.params["threat_type"] == "API_ABUSE"
        assert "model_id" not in request.url.params
        if "cursor" in request.url.params:
            return httpx.Response(200, json={"threats": [{"request_id": "c"}], "next_cursor": None})
        return httpx.Response(200, json={
            "threats": [{"request_id": "a"}, {"request_id": "b"}], "next_cursor": "n"})

    found = mgmt(handler).iter_threats(threat_type="API_ABUSE", model_id=None)
    assert [t["request_id"] for t in found] == ["a", "b", "c"]


def test_ids_cannot_escape_the_path():
    calls, handler = _counting(reply({}))
    mgmt(handler).threat("../../keys?x=1")
    assert calls[0].url.raw_path == b"/v1/threats/..%2F..%2Fkeys%3Fx%3D1"
    with pytest.raises(ValidationError):
        mgmt(handler).revoke_key("")


def test_management_errors():
    with pytest.raises(AuthorizationError, match="token_missing_scope:write"):
        mgmt(reply({"detail": "token_missing_scope:write"}, 403)).create_project("x")
    with pytest.raises(NotFoundError):
        mgmt(reply({"detail": "not_found"}, 404)).threat("req_x")


def test_secrets_not_in_repr():
    assert TOKEN not in repr(mgmt(reply({})))
    assert KEY not in repr(sync(reply({})))
