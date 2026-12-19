"""Client for the BATMAN control plane: projects, models, keys and threats.

Authenticates with an access token (``bm_pat_...``), which is scoped to ``read``
and/or ``write``, expires, and can be revoked. Create one once per machine::

    raw = ManagementClient.create_access_token(base_url, email, password, "laptop")

Access tokens cannot create API keys or further tokens; do that in the dashboard.
"""

from __future__ import annotations

import os
from datetime import datetime
from typing import Any, Iterator
from urllib.parse import quote

import httpx

from batman_ml import _transport as t
from batman_ml.client import send
from batman_ml.errors import AuthenticationError, ValidationError

TOKEN_PREFIX = "bm_pat_"


class ManagementClient:
    """Synchronous control-plane client. Safe to share between threads.

    Telemetry methods accept these optional filters: ``project_id``,
    ``model_id``, ``session_id``, ``key_id``, ``threat_type``, ``threat_level``,
    ``action``, ``since`` and ``until`` (ISO-8601 strings or datetimes).

    Args:
        access_token: ``bm_pat_...`` token, or set ``BATMAN_ACCESS_TOKEN``.
        base_url: BATMAN cloud API URL, or set ``BATMAN_BASE_URL``.
    """

    def __init__(
        self,
        access_token: str | None = None,
        base_url: str | None = None,
        timeout: float = 30.0,
        max_retries: int = 2,
    ):
        token = access_token or os.getenv("BATMAN_ACCESS_TOKEN")
        if not token:
            raise AuthenticationError(
                "No access token provided. Pass access_token= or set BATMAN_ACCESS_TOKEN."
            )
        if not token.startswith(TOKEN_PREFIX):
            raise AuthenticationError(f"Access token must start with {TOKEN_PREFIX!r}.")
        self.base_url = _require_base_url(base_url)
        self.timeout = timeout
        self.max_retries = max(0, int(max_retries))
        self._client = httpx.Client(
            base_url=self.base_url,
            timeout=timeout,
            headers={"authorization": f"Bearer {token}", "user-agent": t.USER_AGENT},
        )

    @staticmethod
    def create_access_token(
        base_url: str,
        email: str,
        password: str,
        name: str,
        scopes: tuple[str, ...] = ("read",),
        expires_in_days: int = 90,
    ) -> str:
        """Log in and return a new access token. It cannot be shown again."""
        with httpx.Client(base_url=_require_base_url(base_url), timeout=30.0) as http:
            try:
                login = t.parse_response(
                    http.post("/auth/login", json={"email": email, "password": password})
                )
                created = t.parse_response(http.post(
                    "/auth/tokens",
                    json={"name": name, "scopes": list(scopes), "expires_in_days": expires_in_days},
                    headers={"authorization": f"Bearer {login['token']}"},
                ))
            except httpx.HTTPError as exc:
                raise t.map_exception(exc, base_url, 30.0) from exc
        return created["access_token"]

    # --- account, projects, models ---
    def me(self) -> dict:
        return self._request("GET", "/auth/me")

    def projects(self) -> list[dict]:
        return self._request("GET", "/projects")["projects"]

    def create_project(self, name: str, environment: str = "development") -> dict:
        return self._request("POST", "/projects", json={"name": name, "environment": environment})

    def models(self, project_id: str | None = None) -> list[dict]:
        return self._request("GET", "/models", params=_clean(project_id=project_id))["models"]

    def register_model(self, project_id: str, name: str) -> dict:
        return self._request("POST", "/models", json={"project_id": project_id, "name": name})

    # --- upstream (where BATMAN forwards allowed requests) ---
    def upstream(self, model_id: str) -> dict:
        """Current configuration. The stored credential is never returned."""
        return self._request("GET", f"/models/{_seg(model_id)}/upstream")

    def set_upstream(self, model_id: str, url: str, **options: Any) -> dict:
        """Set the model's URL. Options: ``predict_path``, ``request_format``,
        ``response_format``, ``auth_type``, ``auth_secret``, ``auth_header_name``
        and ``timeout_s``. Omitted options return to their defaults."""
        return self._request(
            "PUT", f"/models/{_seg(model_id)}/upstream", json={"url": url, **options}
        )

    def test_upstream(self, model_id: str, inputs: Any) -> dict:
        """Send up to 10 sample rows directly to the model."""
        return self._request(
            "POST", f"/models/{_seg(model_id)}/upstream/test", json={"inputs": t.to_jsonable(inputs)}
        )

    # --- API keys ---
    def keys(self) -> list[dict]:
        return self._request("GET", "/keys")["api_keys"]

    def revoke_key(self, key_id: str) -> dict:
        """Permanently disable an API key."""
        return self._request("DELETE", f"/keys/{_seg(key_id)}")

    # --- telemetry ---
    def metrics(self, **filters: Any) -> dict:
        return self._request("GET", "/v1/metrics", params=_clean(**filters))

    def threats(self, limit: int = 100, cursor: str | None = None, **filters: Any) -> dict:
        """One page: ``{"threats": [...], "next_cursor": str | None}``."""
        return self._request(
            "GET", "/v1/threats", params=_clean(limit=limit, cursor=cursor, **filters)
        )

    def iter_threats(self, **filters: Any) -> Iterator[dict]:
        """Every matching threat, newest first, fetching pages as needed."""
        cursor = None
        while True:
            page = self.threats(limit=500, cursor=cursor, **filters)
            yield from page["threats"]
            cursor = page.get("next_cursor")
            if not cursor:
                return

    def threat(self, request_id: str) -> dict:
        """Full detail, including evidence, explanation and analyst feedback."""
        return self._request("GET", f"/v1/threats/{_seg(request_id)}")

    def activity(self, group_by: str = "session", limit: int = 50, **filters: Any) -> list[dict]:
        """Traffic totals per ``session`` or API ``key``, most suspicious first."""
        params = _clean(group_by=group_by, limit=limit, **filters)
        return self._request("GET", "/v1/activity", params=params)["activity"]

    def label(self, request_id: str, label: str, note: str = "") -> dict:
        """Record an analyst verdict, e.g. ``FALSE_POSITIVE``."""
        body = {"request_id": request_id, "label": label, "analyst_note": note}
        return self._request("POST", "/v1/feedback", json=body)

    def feedback(self, limit: int = 200) -> list[dict]:
        return self._request("GET", "/v1/feedback", params={"limit": limit})["feedback"]

    # --- lifecycle ---
    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> ManagementClient:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def __repr__(self) -> str:
        return f"ManagementClient(base_url={self.base_url!r})"

    def _request(self, method: str, path: str, **kwargs: Any) -> dict:
        return send(self._client, self, method, path, **kwargs)


def _require_base_url(base_url: str | None) -> str:
    url = base_url or os.getenv("BATMAN_BASE_URL")
    if not url:
        raise ValidationError("No API URL provided. Pass base_url= or set BATMAN_BASE_URL.")
    return url.rstrip("/")


def _clean(**params: Any) -> dict[str, Any]:
    return {
        k: v.isoformat() if isinstance(v, datetime) else v
        for k, v in params.items() if v is not None
    }


def _seg(value: str) -> str:
    """Escape an id for use as one path segment."""
    if not value or value in (".", ".."):
        raise ValidationError("An id is required.")
    return quote(value, safe="")
