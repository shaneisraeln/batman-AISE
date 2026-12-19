"""Hosted BATMAN API — control plane + multi-tenant data plane.

Control plane (Bearer-token auth):
    POST /auth/signup, POST /auth/login
    GET/POST /projects
    GET/POST /models
    GET/POST /keys, DELETE /keys/{key_id}
    PUT /models/{model_id}/upstream
    GET /models/{model_id}/upstream, POST /models/{model_id}/upstream/test
    GET /v1/threats, GET /v1/activity, GET /v1/metrics   (tenant-scoped)
    GET/POST /auth/tokens, DELETE /auth/tokens/{token_id}

Control-plane credentials are either a login session (full access) or a scoped
access token (bm_pat_...) limited to "read" and/or "write". Access tokens can
never mint API keys or further tokens.

Data plane (API-key auth via x-api-key):
    POST /v1/predict
    POST /v1/feedback
    GET  /v1/health

Design notes preserving Phase 1:
  - Detection uses the SAME SecurityEngine (no detector duplication).
  - The engine runs detection with run_model=False; the resolved per-model
    upstream adapter is invoked ONLY when the decision allows, so blocked
    requests never reach the model — and this stays thread-safe under load.
  - The policy engine remains authoritative; the LLM stays advisory.
"""

from __future__ import annotations

import base64
import binascii
import os
import time
from datetime import datetime, timezone
from typing import Any, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware

from batman.adapters_http import MLServiceError
from batman.cloud.schemas import (
    CreateAccessTokenRequest,
    CreateKeyRequest,
    CreateProjectRequest,
    FeedbackRequest,
    LoginRequest,
    PredictRequest,
    RegisterModelRequest,
    SignupRequest,
    TokenResponse,
    UpstreamRequest,
    UpstreamTestRequest,
)
from batman.cloud.service import ACCESS_TOKEN_PREFIX, ControlPlaneService, ServiceError
from batman.cloud.ssrf import UpstreamURLError, validate_upstream_url
from batman.cloud.upstream import adapter_from_config
from batman.config import get_settings
from batman.db.database import Database
from batman.engine import SecurityEngine
from batman.gateway.auth import AuthError, hash_key, is_expired
from batman.gateway.rate_limit import SlidingWindowRateLimiter
from batman.telemetry.schema import VALID_FEEDBACK_LABELS, FeedbackRecord
from batman.telemetry.store import TelemetryStore
from batman.types import Action


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def create_cloud_app(database_url: str | None = None, enable_llm: bool = False) -> FastAPI:
    settings = get_settings()
    db = Database(database_url) if database_url else Database()
    service = ControlPlaneService(db)

    # Reuse the Phase 1 store (bound to the SAME database) + the Phase 1 engine
    # for detection. model=None: the data plane invokes per-model upstreams.
    store = TelemetryStore(url=db.url)
    detector_path = os.getenv("BATMAN_DETECTOR_PATH", "models/isolation_forest.joblib")
    engine = SecurityEngine(
        model=None, settings=settings, store=store,
        detector_path=detector_path, enable_llm=enable_llm,
    )

    # A dedicated limiter for control-plane auth endpoints (anti-bruteforce).
    from batman.config import RateLimitConfig

    control_limiter = SlidingWindowRateLimiter(RateLimitConfig(requests_per_minute=30, burst=8))

    app = FastAPI(title="BATMAN Cloud API", version="2.0.0")
    # CORS locked to explicit origins (never wildcard for a token-bearing API).
    # Configure via BATMAN_CORS_ORIGINS (comma-separated); dev default is localhost.
    raw_origins = os.getenv("BATMAN_CORS_ORIGINS")
    if not raw_origins:
        cors_origins = [
            "http://localhost:5173",
            "http://127.0.0.1:5173",
            "http://localhost:3100",
            "http://127.0.0.1:3100",
            "http://localhost:3000",
            "http://127.0.0.1:3000",
            "http://localhost:5500",
            "http://127.0.0.1:5500",
            "http://localhost:8000",
            "http://127.0.0.1:8000",
        ]
    elif raw_origins.strip() == "*":
        cors_origins = [
            "http://localhost:5173",
            "http://127.0.0.1:5173",
            "http://localhost:3100",
            "http://127.0.0.1:3100",
            "http://localhost:3000",
            "http://127.0.0.1:3000",
            "http://localhost:5500",
            "http://127.0.0.1:5500",
        ]
    else:
        cors_origins = [o.strip() for o in raw_origins.split(",") if o.strip() and o.strip() != "*"]

    # Preview deployments can be allowed with BATMAN_CORS_ORIGIN_REGEX. Keep it
    # specific to your project: "*.vercel.app" would admit anyone's site.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_origin_regex=os.getenv("BATMAN_CORS_ORIGIN_REGEX") or None,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.state.service = service
    app.state.engine = engine
    app.state.store = store

    # Advisory production-readiness checks (logged, never hard-fail here).
    from batman.cloud.prodcheck import config_warnings
    from batman.telemetry.logger import get_logger

    _startup_logger = get_logger("batman.cloud", settings.log_level)
    for _w in config_warnings():
        _startup_logger.warning(_w)

    # ---------------- auth dependencies ----------------
    def principal(scope: str | None):
        """Dependency resolving the caller. ``scope`` is what an access token must
        hold; ``None`` means only a login session is accepted."""

        def resolve(authorization: str | None = Header(default=None)):
            if not authorization or not authorization.lower().startswith("bearer "):
                raise HTTPException(status_code=401, detail="missing_bearer_token")
            token = authorization.split(" ", 1)[1].strip()
            if token.startswith(ACCESS_TOKEN_PREFIX):
                found = service.user_from_access_token(token)
                user, scopes = found if found else (None, [])
            else:
                user, scopes = service.user_from_token(token), None
            if not user or user.status != "active":
                raise HTTPException(status_code=401, detail="invalid_or_expired_token")
            if scopes is not None and scope not in scopes:
                raise HTTPException(
                    status_code=403,
                    detail=f"token_missing_scope:{scope}" if scope else "login_session_required",
                )
            return user

        return resolve

    reader, writer, session_user = principal("read"), principal("write"), principal(None)

    def authenticate_api_key(x_api_key: str | None = Header(default=None)):
        """Resolve an API key to its (project_id, model_id, key_id). Data plane."""
        if not x_api_key:
            raise HTTPException(status_code=401, detail="missing_api_key")
        record = service.keys.get_by_hash(hash_key(x_api_key))
        # Reject unknown, revoked, or (optionally) expired keys. Expiry is
        # enforced here as well as at status level so a key with a past
        # expires_at cannot be used even while still marked active.
        if record is None or record.status != "active" or is_expired(record):
            raise HTTPException(status_code=401, detail="invalid_or_revoked_key")
        # Update last-used (best effort).
        try:
            service.keys.touch_last_used(record.key_id, _now())
        except Exception:
            pass
        return record

    # ---------------- auth endpoints ----------------
    @app.get("/v1/db-health")
    def db_health():
        # Public endpoint: report status only, log the details.
        try:
            db.query_one("SELECT 1 AS ok")
        except Exception:
            _startup_logger.exception("db_health_failed")
            raise HTTPException(status_code=503, detail="database_unavailable")
        return {"status": "ok"}

    @app.post("/auth/signup", response_model=TokenResponse)
    def signup(req: SignupRequest):
        _throttle_control(control_limiter, "signup")
        try:
            user = service.signup(req.email, req.password, req.display_name)
        except ServiceError as e:
            raise HTTPException(status_code=400, detail=str(e))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        except Exception:
            _startup_logger.exception("signup_failed")
            raise HTTPException(status_code=500, detail="signup_error")
        try:
            token = service_login(service, req.email, req.password)
        except Exception:
            _startup_logger.exception("token_failed")
            raise HTTPException(status_code=500, detail="token_error")
        return TokenResponse(token=token)

    @app.post("/auth/login", response_model=TokenResponse)
    def login(req: LoginRequest):
        _throttle_control(control_limiter, f"login:{req.email.lower()}")
        try:
            token = service.login(req.email, req.password)
        except ServiceError:
            raise HTTPException(status_code=401, detail="invalid_credentials")
        except Exception:
            _startup_logger.exception("login_failed")
            raise HTTPException(status_code=500, detail="login_error")
        return TokenResponse(token=token)

    @app.post("/auth/tokens")
    def create_access_token(req: CreateAccessTokenRequest, user=Depends(session_user)):
        _throttle_control(control_limiter, f"tokengen:{user.user_id}")
        raw, token = service.create_access_token(
            user.user_id, req.name, req.scopes, req.expires_in_days
        )
        # Raw token returned exactly once.
        return {"access_token": raw, **_token_view(token)}

    @app.get("/auth/tokens")
    def list_access_tokens(user=Depends(session_user)):
        return {"access_tokens": [
            _token_view(t) for t in service.access_tokens.list_for_user(user.user_id)
        ]}

    @app.delete("/auth/tokens/{token_id}")
    def revoke_access_token(token_id: str, user=Depends(session_user)):
        if not service.access_tokens.revoke_owned(token_id, user.user_id):
            raise HTTPException(status_code=404, detail="token_not_found")
        return {"status": "revoked", "token_id": token_id}

    @app.get("/auth/me")
    def me(user=Depends(reader)):
        return {"user_id": user.user_id, "email": user.email, "display_name": user.display_name}

    # ---------------- projects ----------------
    @app.post("/projects")
    def create_project(req: CreateProjectRequest, user=Depends(writer)):
        try:
            p = service.create_project(user.user_id, req.name, req.environment)
        except ServiceError as e:
            raise HTTPException(status_code=400, detail=str(e))
        return {"project_id": p.project_id, "name": p.name, "environment": p.environment}

    @app.get("/projects")
    def list_projects(user=Depends(reader)):
        return {"projects": [
            {"project_id": p.project_id, "name": p.name, "environment": p.environment,
             "created_at": p.created_at}
            for p in service.list_projects(user.user_id)
        ]}

    # ---------------- models ----------------
    @app.post("/models")
    def register_model(req: RegisterModelRequest, user=Depends(writer)):
        try:
            m = service.register_model(user.user_id, req.project_id, req.name)
        except ServiceError as e:
            raise HTTPException(status_code=404, detail=str(e))
        return {"model_id": m.model_id, "project_id": m.project_id, "name": m.name}

    @app.get("/models")
    def list_models(project_id: str | None = None, user=Depends(reader)):
        try:
            models = service.list_models(user.user_id, project_id)
        except ServiceError as e:
            raise HTTPException(status_code=404, detail=str(e))
        return {"models": [
            {"model_id": m.model_id, "project_id": m.project_id, "name": m.name,
             "status": m.status, "created_at": m.created_at}
            for m in models
        ]}

    # ---------------- API keys ----------------
    @app.post("/keys")
    def create_key(req: CreateKeyRequest, user=Depends(session_user)):
        # Throttle key minting per user (anti key-farming). Requires a valid
        # bearer token already, so this is a modest per-account cap.
        _throttle_control(control_limiter, f"keygen:{user.user_id}")
        try:
            raw, meta = service.create_api_key(
                user.user_id, req.project_id, req.model_id, req.name, req.expires_at
            )
        except ServiceError as e:
            code = 400 if str(e) == "invalid_expires_at" else 404
            raise HTTPException(status_code=code, detail=str(e))
        # Raw key returned exactly once.
        return {"api_key": raw, **meta}

    @app.get("/keys")
    def list_keys(user=Depends(reader)):
        return {"api_keys": service.list_api_keys(user.user_id)}

    @app.delete("/keys/{key_id}")
    def revoke_key(key_id: str, user=Depends(writer)):
        ok = service.revoke_api_key(user.user_id, key_id)
        if not ok:
            raise HTTPException(status_code=404, detail="key_not_found")
        return {"status": "revoked", "key_id": key_id}

    # ---------------- upstream config (existing-ML-API protection) ----------------
    @app.put("/models/{model_id}/upstream")
    def set_upstream(model_id: str, req: UpstreamRequest, user=Depends(writer)):
        try:
            service.set_upstream(
                user.user_id, model_id, url=req.url, method=req.method,
                predict_path=req.predict_path, request_format=req.request_format,
                response_format=req.response_format, auth_type=req.auth_type,
                auth_secret=req.auth_secret, auth_header_name=req.auth_header_name,
                timeout_s=req.timeout_s,
            )
        except ServiceError as e:
            # A rejected/unsafe upstream URL is a client error (400); a
            # not-owned model is 404.
            msg = str(e)
            code = 400 if msg.startswith("upstream_") else 404
            raise HTTPException(status_code=code, detail=msg)
        except RuntimeError as e:
            # Encryption unavailable while an upstream secret was supplied.
            raise HTTPException(status_code=503, detail=str(e))
        # Never echo the secret back.
        return {"status": "configured", "model_id": model_id, "url": req.url,
                "auth_type": req.auth_type}

    def _owned_upstream(user, model_id: str):
        try:
            return service.get_owned_upstream(user.user_id, model_id)
        except ServiceError as e:
            raise HTTPException(status_code=404, detail=str(e))

    @app.get("/models/{model_id}/upstream")
    def get_upstream(model_id: str, user=Depends(reader)):
        cfg = _owned_upstream(user, model_id)
        return {
            "model_id": cfg.model_id, "url": cfg.url, "predict_path": cfg.predict_path,
            "request_format": cfg.request_format, "response_format": cfg.response_format,
            "auth_type": cfg.auth_type, "auth_header_name": cfg.auth_header_name,
            "has_auth_secret": bool(cfg.auth_secret_enc), "timeout_s": cfg.timeout_s,
            "updated_at": cfg.updated_at,
        }

    @app.post("/models/{model_id}/upstream/test")
    def test_upstream(model_id: str, req: UpstreamTestRequest, user=Depends(writer)):
        """Send sample rows straight to the upstream, bypassing detection."""
        _throttle_control(control_limiter, f"upstreamtest:{user.user_id}")
        cfg = _owned_upstream(user, model_id)
        started = time.perf_counter()
        result: dict[str, Any] = {"ok": False, "error": None, "prediction": None}
        try:
            validate_upstream_url(cfg.url)  # DNS may have changed since it was saved
            result["prediction"] = _get_adapter(cfg).predict(req.inputs)
            result["ok"] = True
        except UpstreamURLError as e:
            result["error"] = str(e)
        except MLServiceError as e:
            # Category only; upstream response bodies are not relayed.
            result["error"] = str(e).split(":", 1)[0]
        result["latency_ms"] = round((time.perf_counter() - started) * 1000, 1)
        return result

    # ---------------- tenant-scoped monitoring ----------------
    def telemetry_filters(
        project_id: str | None = None,
        model_id: str | None = None,
        session_id: str | None = None,
        key_id: str | None = None,
        threat_type: str | None = None,
        threat_level: str | None = None,
        action: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        user=Depends(reader),
    ) -> dict[str, Any]:
        """Shared filters. The result always carries the tenant boundary."""
        try:
            project_ids = service.project_scope(user.user_id, project_id)
        except ServiceError as e:
            raise HTTPException(status_code=404, detail=str(e))
        return {
            "project_ids": project_ids, "model_id": model_id, "session_id": session_id,
            "key_id": key_id, "threat_type": threat_type, "threat_level": threat_level,
            "action": action, "since": _utc_iso(since), "until": _utc_iso(until),
        }

    @app.get("/v1/threats")
    def threats(
        limit: int = Query(100, ge=1, le=500),
        cursor: str | None = None,
        filters: dict = Depends(telemetry_filters),
    ):
        # One extra row tells us whether another page exists.
        rows = store._telemetry.get_threats(
            limit=limit + 1, before=_decode_cursor(cursor), **filters
        )
        page = rows[:limit]
        return {
            "threats": page,
            "next_cursor": _encode_cursor(page[-1]) if len(rows) > limit else None,
        }

    @app.get("/v1/activity")
    def activity(
        group_by: Literal["session", "key"] = "session",
        limit: int = Query(50, ge=1, le=200),
        filters: dict = Depends(telemetry_filters),
    ):
        return {"group_by": group_by,
                "activity": store._telemetry.activity(group_by, limit=limit, **filters)}

    @app.get("/v1/threats/{request_id}")
    def threat_detail(request_id: str, user=Depends(reader)):
        event = store.get_telemetry(request_id)
        if not event:
            raise HTTPException(status_code=404, detail="not_found")
        # Tenant check: the row's project must belong to the user.
        if event.get("project_id") not in set(service.project_ids_for_user(user.user_id)):
            raise HTTPException(status_code=404, detail="not_found")
        event["feedback"] = store.get_feedback(request_id)
        return event

    @app.get("/v1/metrics")
    def metrics(filters: dict = Depends(telemetry_filters)):
        return store._telemetry.metrics_summary(**filters)

    # ---------------- data plane ----------------
    @app.get("/v1/health")
    def health():
        return {
            "status": "ok",
            "mode": engine.mode,
            "detector_ready": engine.anomaly_detector.ready,
            "llm_provider": engine.investigation_agent.llm.name,
        }

    # MVP request-size bounds for the data plane (defence against resource
    # exhaustion). Configurable via env; generous enough for normal batch
    # inference but not unbounded.
    max_rows = int(os.getenv("BATMAN_MAX_PREDICT_ROWS", "1000"))
    max_cols = int(os.getenv("BATMAN_MAX_PREDICT_COLS", "4096"))

    # Per-model upstream-adapter cache. Rebuilding an HTTPModelAdapter per
    # request opens a fresh TCP connection each time (hundreds of ms on some
    # platforms). We cache one adapter per (model_id, config-version) so the
    # httpx connection pool is reused; a changed upstream config (new
    # updated_at) transparently supersedes the cached adapter.
    import threading

    _adapter_cache: dict[str, tuple[str, Any]] = {}
    _adapter_lock = threading.Lock()

    def _get_adapter(cfg):
        version = getattr(cfg, "updated_at", "") or ""
        with _adapter_lock:
            cached = _adapter_cache.get(cfg.model_id)
            if cached and cached[0] == version:
                return cached[1]
            # Config is new or changed: build a fresh adapter, retire the old.
            if cached:
                try:
                    cached[1].close()
                except Exception:
                    pass
            adapter = adapter_from_config(cfg)
            _adapter_cache[cfg.model_id] = (version, adapter)
            return adapter

    @app.post("/v1/predict")
    def predict(req: PredictRequest, key=Depends(authenticate_api_key)):
        # 0) Bound the request size before any processing.
        _validate_predict_size(req.inputs, max_rows, max_cols)

        # 1) Detection + policy + telemetry (NO model call yet).
        decision, _out, event = engine.analyze_request(
            req.inputs,
            project_id=key.project_id,
            model_id=key.model_id,
            session_id=req.session_id,
            key_id=key.key_id,
            run_model=False,
        )

        if decision.action == Action.BLOCK and engine.mode == "enforce":
            raise HTTPException(status_code=403, detail={
                "message": "blocked", "request_id": event.request_id, **decision.to_dict()})

        # 2) Only if allowed (and not analyze-only) do we call the upstream model.
        prediction = None
        note = None
        if not req.analyze_only and decision.allowed():
            cfg = service.get_upstream(key.model_id)
            if cfg is None:
                note = "no_upstream_configured"
            else:
                # Reuse a pooled adapter (see _get_adapter) instead of building
                # a new HTTP connection per request.
                adapter = _get_adapter(cfg)
                try:
                    prediction = adapter.predict(req.inputs)
                except MLServiceError:
                    raise HTTPException(status_code=502, detail={"message": "upstream_error"})

        body = decision.to_dict()
        body["request_id"] = event.request_id
        body["latency_ms"] = event.latency_ms
        body["prediction"] = prediction
        if decision.action == Action.RATE_LIMIT and engine.mode == "enforce":
            note = "rate_limited"
        if note:
            body["note"] = note
        return body

    # ---------------- analyst feedback (dashboard, Bearer, tenant-scoped) ----------------
    @app.post("/v1/feedback")
    def submit_feedback(req: FeedbackRequest, user=Depends(writer)):
        try:
            service.submit_feedback(
                user.user_id, req.request_id, req.label, req.analyst_note
            )
        except ServiceError as e:
            code = 400 if str(e) == "invalid_label" else 404
            raise HTTPException(status_code=code, detail=str(e))
        return {"status": "recorded", "request_id": req.request_id}

    @app.get("/v1/feedback")
    def list_feedback(limit: int = Query(200, ge=1, le=500), user=Depends(reader)):
        return {"feedback": service.list_feedback(user.user_id, limit=limit)}

    # ---------------- data-plane feedback (SDK / API-key auth) ----------------
    @app.post("/v1/data/feedback")
    def data_feedback(
        request_id: str, label: str, analyst_note: str = "", key=Depends(authenticate_api_key)
    ):
        if label not in VALID_FEEDBACK_LABELS:
            raise HTTPException(status_code=400, detail="invalid_label")
        event = store.get_telemetry(request_id)
        if not event or event.get("project_id") != key.project_id:
            raise HTTPException(status_code=404, detail="not_found")
        store.record_feedback(FeedbackRecord(request_id=request_id, label=label, analyst_note=analyst_note))
        return {"status": "recorded", "request_id": request_id}

    return app


def _token_view(t) -> dict[str, Any]:
    return {
        "token_id": t.token_id, "name": t.name, "scopes": t.scopes, "status": t.status,
        "created_at": t.created_at, "expires_at": t.expires_at, "last_used_at": t.last_used_at,
    }


def _utc_iso(value: datetime | None) -> str | None:
    """Match the stored timestamp format (UTC ISO-8601), which sorts as text."""
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def _encode_cursor(row: dict) -> str:
    return base64.urlsafe_b64encode(f"{row['timestamp']}|{row['request_id']}".encode()).decode()


def _decode_cursor(cursor: str | None) -> tuple[str, str] | None:
    if not cursor:
        return None
    try:
        timestamp, sep, request_id = base64.urlsafe_b64decode(cursor).decode().partition("|")
    except (binascii.Error, ValueError):
        sep = ""
    if not sep:
        raise HTTPException(status_code=400, detail="invalid_cursor")
    return timestamp, request_id


def _throttle_control(limiter: SlidingWindowRateLimiter, key: str) -> None:
    if not limiter.check(key).allowed:
        raise HTTPException(status_code=429, detail="too_many_requests")


def _validate_predict_size(inputs: Any, max_rows: int, max_cols: int) -> None:
    """Reject oversized prediction payloads (MVP resource-exhaustion guard).

    Accepts a 2D-style structure (list of rows). We only bound the outer row
    count and, when rows look like sequences, the per-row length. Non-list
    inputs are passed through unchanged for the engine to validate.
    """
    if not isinstance(inputs, (list, tuple)):
        return
    if len(inputs) > max_rows:
        raise HTTPException(status_code=413, detail="request_too_large_rows")
    for row in inputs:
        if isinstance(row, (list, tuple)) and len(row) > max_cols:
            raise HTTPException(status_code=413, detail="request_too_large_cols")


def service_login(service: ControlPlaneService, email: str, password: str) -> str:
    """Issue a token right after signup without re-raising service errors."""
    return service.login(email, password)


# Default app instance (uses BATMAN_DATABASE_URL or sqlite default).
app = create_cloud_app(enable_llm=os.getenv("BATMAN_LLM_PROVIDER", "stub") != "stub")
