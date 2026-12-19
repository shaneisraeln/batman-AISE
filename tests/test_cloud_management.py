"""Access tokens, threat search, activity, upstream inspection and hardening."""

from __future__ import annotations

import sqlite3

import httpx
import pytest
from fastapi.testclient import TestClient

from batman.adapters_http import HTTPModelAdapter, MLServiceError
from batman.cloud import crypto
from batman.cloud.app import create_cloud_app


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("BATMAN_SECRET_KEY", "mgmt-test-secret")
    monkeypatch.setenv("BATMAN_ENCRYPTION_KEY", crypto.generate_encryption_key())
    monkeypatch.setenv("BATMAN_ALLOW_PRIVATE_UPSTREAM", "1")


@pytest.fixture
def client(tmp_db):
    return TestClient(create_cloud_app(f"sqlite:///{tmp_db}", enable_llm=False))


class Tenant:
    def __init__(self, client, email):
        self.c = client
        token = client.post("/auth/signup", json={"email": email, "password": "password123"})
        self.h = {"Authorization": f"Bearer {token.json()['token']}"}
        self.project = self.post("/projects", {"name": "p"}).json()["project_id"]
        self.model = self.post("/models", {"project_id": self.project, "name": "m"}).json()["model_id"]
        key = self.post("/keys", {"project_id": self.project, "model_id": self.model}).json()
        self.key, self.key_id = key["api_key"], key["key_id"]

    def post(self, path, body):
        return self.c.post(path, json=body, headers=self.h)

    def get(self, path, **params):
        return self.c.get(path, params=params, headers=self.h)

    def token(self, *scopes):
        body = self.post("/auth/tokens", {"name": "t", "scopes": list(scopes)}).json()
        return body["token_id"], {"Authorization": f"Bearer {body['access_token']}"}

    def flag(self, n=1, session="s"):
        """Record n flagged requests (NaN-like malformed input is always flagged)."""
        for _ in range(n):
            r = self.c.post("/v1/predict", json={"inputs": [["x"]], "session_id": session},
                            headers={"x-api-key": self.key})
        return r.json()


@pytest.fixture
def tenant(client):
    return Tenant(client, "a@x.co")


# ---------------------------------------------------------------- access tokens
def test_read_token_cannot_write(client, tenant):
    _, h = tenant.token("read")
    assert client.get("/projects", headers=h).status_code == 200
    r = client.post("/projects", json={"name": "x"}, headers=h)
    assert r.status_code == 403
    assert r.json()["detail"] == "token_missing_scope:write"


def test_access_token_cannot_mint_credentials(client, tenant):
    _, h = tenant.token("read", "write")
    assert client.post("/projects", json={"name": "x"}, headers=h).status_code == 200
    body = {"project_id": tenant.project, "model_id": tenant.model}
    assert client.post("/keys", json=body, headers=h).status_code == 403
    assert client.post("/auth/tokens", json={"name": "x"}, headers=h).status_code == 403
    assert client.get("/auth/tokens", headers=h).status_code == 403


def test_access_token_revocation_and_expiry(client, tenant):
    token_id, h = tenant.token("read")
    other = Tenant(client, "b@x.co")
    assert client.delete(f"/auth/tokens/{token_id}", headers=other.h).status_code == 404
    assert client.delete(f"/auth/tokens/{token_id}", headers=tenant.h).status_code == 200
    assert client.get("/projects", headers=h).status_code == 401

    token_id, h = tenant.token("read")
    client.app.state.service.db.execute(
        "UPDATE access_tokens SET expires_at = '2020-01-01T00:00:00+00:00' WHERE token_id = ?",
        (token_id,),
    )
    assert client.get("/projects", headers=h).status_code == 401


def test_access_token_stored_hashed_and_listed_without_secret(client, tenant):
    raw = tenant.post("/auth/tokens", {"name": "t"}).json()["access_token"]
    rows = client.app.state.service.db.query("SELECT * FROM access_tokens")
    assert raw not in str(rows)
    listing = tenant.get("/auth/tokens")
    assert raw not in listing.text and "token_hash" not in listing.text
    assert listing.json()["access_tokens"][0]["scopes"] == ["read"]


# ---------------------------------------------------------------- search
def test_threat_pagination_is_complete_and_ordered(tenant):
    tenant.flag(5)
    seen, cursor = [], None
    for _ in range(5):
        page = tenant.get("/v1/threats", limit=2, **({"cursor": cursor} if cursor else {})).json()
        seen += page["threats"]
        cursor = page["next_cursor"]
        if not cursor:
            break
    assert len(seen) == len({t["request_id"] for t in seen}) == 5
    assert [t["timestamp"] for t in seen] == sorted((t["timestamp"] for t in seen), reverse=True)


def test_threat_filters(tenant):
    tenant.flag(2, "one")
    tenant.flag(1, "two")
    count = lambda **p: len(tenant.get("/v1/threats", **p).json()["threats"])
    assert count(session_id="one") == 2
    assert count(key_id=tenant.key_id) == 3
    assert count(model_id="nope") == 0
    assert count(since="2099-01-01T00:00:00Z") == 0
    assert count(until="2099-01-01T00:00:00Z") == 3
    assert tenant.get("/v1/threats", limit=-1).status_code == 422
    assert tenant.get("/v1/threats", cursor="garbage").status_code == 400
    assert tenant.get("/v1/metrics", since="2099-01-01T00:00:00Z").json()["total_requests"] == 0


def test_search_respects_tenant_boundary(client, tenant):
    tenant.flag(2)
    other = Tenant(client, "b@x.co")
    assert other.get("/v1/threats", model_id=tenant.model).json()["threats"] == []
    assert other.get("/v1/activity", model_id=tenant.model).json()["activity"] == []
    assert other.get("/v1/threats", project_id=tenant.project).status_code == 404
    assert other.get("/v1/metrics", project_id=tenant.project).status_code == 404


def test_activity_groups(tenant):
    tenant.flag(3, "noisy")
    tenant.flag(1, "quiet")
    sessions = tenant.get("/v1/activity").json()["activity"]
    assert [(s["session_id"], s["threats"]) for s in sessions] == [("noisy", 3), ("quiet", 1)]
    (key,) = tenant.get("/v1/activity", group_by="key").json()["activity"]
    assert (key["key_id"], key["requests"], key["sessions"]) == (tenant.key_id, 4, 2)


def test_detail_explains_the_decision(tenant):
    rid = tenant.flag()["request_id"]
    detail = tenant.get(f"/v1/threats/{rid}").json()
    assert detail["evidence"]["rule_events"][0]["name"] == "malformed_input"


def test_blocked_response_is_traceable(client, tenant):
    client.app.state.engine.rules.max_input_norm = None
    client.app.state.engine.rules.hard_rate_limit_rpm = 0  # every request is now "high"
    r = client.post("/v1/predict", json={"inputs": [[1.0]]}, headers={"x-api-key": tenant.key})
    assert r.status_code == 403
    assert tenant.get(f"/v1/threats/{r.json()['detail']['request_id']}").status_code == 200


# ---------------------------------------------------------------- upstream
def test_upstream_view_and_credential_retention(tenant):
    path = f"/models/{tenant.model}/upstream"
    assert tenant.get(path).status_code == 404
    put = lambda **b: tenant.c.put(path, json=b, headers=tenant.h)
    bearer = {"auth_type": "bearer"}
    assert put(url="https://a.example/predict", **bearer).json()["detail"] == "upstream_auth_secret_required"
    assert put(url="https://a.example/predict", auth_secret="s3cret", **bearer).status_code == 200
    view = tenant.get(path)
    assert view.json()["has_auth_secret"] is True and "s3cret" not in view.text
    # Same origin: credential kept. New origin: must be supplied again.
    assert put(url="https://a.example/predict", timeout_s=5, **bearer).status_code == 200
    assert tenant.get(path).json()["has_auth_secret"] is True
    assert put(url="https://evil.example/predict", **bearer).status_code == 400


def test_upstream_test(tenant, monkeypatch):
    path = f"/models/{tenant.model}/upstream"
    tenant.c.put(path, json={"url": "https://a.example/predict"}, headers=tenant.h)
    monkeypatch.setattr(HTTPModelAdapter, "predict", lambda self, x: [1])
    assert tenant.post(f"{path}/test", {"inputs": [[1.0]]}).json()["prediction"] == [1]

    def fail(self, x):
        raise MLServiceError("upstream_status_500: internal secret detail")

    monkeypatch.setattr(HTTPModelAdapter, "predict", fail)
    r = tenant.post(f"{path}/test", {"inputs": [[1.0]]})
    assert r.json()["error"] == "upstream_status_500" and "secret" not in r.text


def test_non_json_upstream_is_an_upstream_error():
    adapter = HTTPModelAdapter("http://m.test")
    adapter._client = httpx.Client(
        base_url="http://m.test",
        transport=httpx.MockTransport(lambda r: httpx.Response(200, text="<html>")),
    )
    with pytest.raises(MLServiceError, match="upstream_invalid_json"):
        adapter.predict([[1.0]])


def test_predict_without_upstream_says_so(client, tenant):
    r = client.post("/v1/predict", json={"inputs": [[1.0, 2.0]]}, headers={"x-api-key": tenant.key})
    assert r.json()["note"] == "no_upstream_configured"


# ---------------------------------------------------------------- hardening
def test_key_must_match_project_and_have_valid_expiry(tenant):
    second = tenant.post("/projects", {"name": "p2"}).json()["project_id"]
    assert tenant.post("/keys", {"project_id": second, "model_id": tenant.model}).status_code == 404
    bad = {"project_id": tenant.project, "model_id": tenant.model, "expires_at": "next tuesday"}
    assert tenant.post("/keys", bad).status_code == 400


def test_db_health_reveals_nothing(client, monkeypatch):
    assert client.get("/v1/db-health").json() == {"status": "ok"}

    def boom(*a, **k):
        raise RuntimeError("postgresql://user:pw@host/db")

    monkeypatch.setattr(client.app.state.service.db, "query_one", boom)
    r = client.get("/v1/db-health")
    assert r.status_code == 503 and "postgresql" not in r.text


def test_cors_does_not_admit_arbitrary_vercel_sites(client):
    r = client.get("/v1/health", headers={"Origin": "https://someone-else.vercel.app"})
    assert "access-control-allow-origin" not in r.headers


def test_old_database_is_upgraded_in_place(tmp_db):
    conn = sqlite3.connect(tmp_db)
    conn.executescript("""
        CREATE TABLE telemetry (request_id TEXT PRIMARY KEY, timestamp TEXT NOT NULL,
            project_id TEXT, model_id TEXT, session_id TEXT, detector_version TEXT,
            features TEXT, anomaly_score REAL, extraction_score REAL, threat_type TEXT,
            threat_level TEXT, action TEXT, latency_ms REAL, reason TEXT);
        INSERT INTO telemetry VALUES ('old', '2025-01-01T00:00:00+00:00', 'px', 'm', 's', '1.0',
            '{}', 0, 0, 'API_ABUSE', 'HIGH', 'BLOCK', 1.0, '');
    """)
    conn.close()
    client = TestClient(create_cloud_app(f"sqlite:///{tmp_db}", enable_llm=False))
    telemetry = client.app.state.store._telemetry
    (row,) = telemetry.get_threats(project_ids=["px"])
    assert row["explanation"] is None
    assert telemetry.activity("session", project_ids=["px"])[0]["input_rows"] == 1
