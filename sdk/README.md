# batman-ml

Python client for **BATMAN**, runtime security for machine-learning inference APIs.

BATMAN sits in front of your model, detects abusive traffic, anomalous inputs and
attempts to copy the model by querying it, and allows, rate-limits or blocks requests.
Detection runs on the server. This package is a small client whose only dependency is
`httpx`.

```bash
pip install batman-ml
```

## Protect a model

Register your model and create an API key in the dashboard, then:

```python
from batman_ml import protect

model = protect(api_key="bm_live_...", base_url="https://your-batman-api.example")
prediction = model.predict([[5.1, 3.5, 1.4, 0.2]], session_id="user-42")
```

`predict` returns your model's output. If BATMAN withholds it, `predict` raises, so you
never mistake a missing prediction for a real one.

**Pass a stable `session_id` per end user.** BATMAN judges behavior across a session. If
all your users share one, they look like a single very busy caller.

## See the full decision

```python
from batman_ml import BatmanClient

with BatmanClient(api_key="bm_live_...", base_url="https://your-batman-api.example") as client:
    result = client.predict(X, session_id="user-42")
    result.allowed      # False if rate-limited or held for review
    result.action       # ALLOW | LOG | RATE_LIMIT | BLOCK | ESCALATE
    result.threat_type  # NONE | MODEL_EXTRACTION | API_ABUSE | ANOMALOUS_INPUT | ...
    result.evidence     # ["high request rate (120/min)", ...]
    result.request_id   # look it up in the dashboard

    client.analyze(X)   # decision only; does not call your model
    client.feedback(result.request_id, "FALSE_POSITIVE", "nightly batch job")
```

`AsyncBatmanClient` has the same methods for use with `async`/`await`.

## Review threats and manage models

`ManagementClient` uses an **access token** (`bm_pat_...`), which is limited to `read`
and/or `write`, expires, and can be revoked. It cannot create API keys.

```python
from getpass import getpass
from batman_ml import ManagementClient

url = "https://your-batman-api.example"
token = ManagementClient.create_access_token(url, "you@example.com", getpass(), "laptop")

with ManagementClient(token, url) as admin:
    for threat in admin.iter_threats(threat_type="MODEL_EXTRACTION", since="2026-01-01"):
        print(threat["timestamp"], threat["session_id"], threat["reason"])
    admin.activity(group_by="key")  # which API keys cause the most detections
```

This needs a BATMAN server that includes access tokens (`/auth/tokens`).

## Configuration

| Argument | Environment variable | Default |
|---|---|---|
| `api_key` | `BATMAN_API_KEY` | required for inference |
| `access_token` | `BATMAN_ACCESS_TOKEN` | required for `ManagementClient` |
| `base_url` | `BATMAN_BASE_URL` | `http://127.0.0.1:8000` for inference; required for `ManagementClient` |
| `timeout` | | 30 seconds |
| `max_retries` | | 2 |

Failed connections and temporary server errors are retried with increasing delays. A
prediction that times out is not retried, because your model may already have run it.

## Errors

All errors derive from `BatmanError`.

| Error | Meaning |
|---|---|
| `BlockedError` | Blocked by policy. Details in `.decision` |
| `RateLimitedError` | Too many requests. See `.retry_after` and `.decision` |
| `EscalatedError` | Held for human review. Details in `.decision` |
| `AuthenticationError` | Credential missing, invalid, expired or revoked |
| `AuthorizationError` | Credential valid but not allowed to do this |
| `NotFoundError` | No such resource in your account |
| `ValidationError` | Bad input, including NaN or infinity |
| `UpstreamError` | Your model failed or could not be reached |
| `ConnectionError`, `TimeoutError` | BATMAN could not be reached |
| `ServerError` | BATMAN failed |

`protect(...).predict` raises the first three. `BatmanClient.predict` raises only
`BlockedError`, and returns `allowed=False` for rate-limited and escalated requests.

## License

MIT
