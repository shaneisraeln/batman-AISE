"""The published SDK against the real cloud API: both sides must agree."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).parent.parent / "sdk"))

from batman_ml import AuthorizationError, BatmanClient, ManagementClient, NotFoundError  # noqa: E402

from batman.adapters_http import HTTPModelAdapter  # noqa: E402
from batman.cloud.app import create_cloud_app  # noqa: E402


@pytest.fixture
def env(tmp_db, monkeypatch):
    monkeypatch.setenv("BATMAN_SECRET_KEY", "contract-secret")
    monkeypatch.setenv("BATMAN_ALLOW_PRIVATE_UPSTREAM", "1")
    monkeypatch.setattr(HTTPModelAdapter, "predict", lambda self, x: [1] * len(x))
    http = TestClient(create_cloud_app(f"sqlite:///{tmp_db}", enable_llm=False))
    login = http.post("/auth/signup", json={"email": "a@x.co", "password": "password123"}).json()
    session = {"Authorization": f"Bearer {login['token']}"}

    def management(*scopes):
        raw = http.post("/auth/tokens", json={"name": "t", "scopes": scopes}, headers=session).json()
        c = ManagementClient(raw["access_token"], "http://testserver")
        c._client = _bind(http, c._client)
        return c

    def data_plane(project_id, model_id):
        body = {"project_id": project_id, "model_id": model_id}
        c = BatmanClient(http.post("/keys", json=body, headers=session).json()["api_key"])
        c._client = _bind(http, c._client)
        return c

    return management, data_plane


def _bind(http, original):
    """Route an SDK client's requests into the in-process app."""
    bound = TestClient(http.app)
    bound.headers = original.headers
    return bound


def test_full_flow(env):
    management, data_plane = env
    admin = management("read", "write")
    project = admin.create_project("fraud", "production")["project_id"]
    model = admin.register_model(project, "v1")["model_id"]
    with pytest.raises(NotFoundError):
        admin.upstream(model)
    admin.set_upstream(model, "http://model.test/predict")
    assert admin.upstream(model)["has_auth_secret"] is False
    assert admin.test_upstream(model, [[1.0]])["ok"] is True

    sdk = data_plane(project, model)
    assert sdk.predict([[1.0, 2.0]], session_id="alice").prediction == [1]
    flagged = sdk.analyze([["not a number"]], session_id="mallory")
    assert flagged.threat_type == "ANOMALOUS_INPUT"
    sdk.feedback(flagged.request_id, "TRUE_POSITIVE", "from sdk")
    admin.label(flagged.request_id, "FALSE_POSITIVE", "from analyst")

    assert [t["request_id"] for t in admin.iter_threats(project_id=project)] == [flagged.request_id]
    assert len(admin.threat(flagged.request_id)["feedback"]) == len(admin.feedback()) == 2
    assert admin.metrics(model_id=model)["total_requests"] == 2
    assert admin.activity()[0]["session_id"] == "mallory"
    (key,) = admin.keys()
    assert admin.activity("key")[0]["key_id"] == key["key_id"]
    assert admin.revoke_key(key["key_id"])["status"] == "revoked"
    assert admin.me()["email"] == "a@x.co"


def test_read_only_token(env):
    management, _ = env
    reader = management("read")
    assert reader.projects() == []
    with pytest.raises(AuthorizationError, match="write"):
        reader.create_project("x")
