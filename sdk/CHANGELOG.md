# Changelog

## 0.2.0

**Changed behavior, please read before upgrading**

- `protect(...).predict()` now raises `RateLimitedError`, `EscalatedError` or
  `BlockedError` when BATMAN withholds a prediction. It used to return `None` silently.
- `protect(...).predict()` raises `BatmanError` if the model has no upstream configured.
- `analyze()` returns the decision for blocked requests instead of raising.
- A `predict()` that times out is no longer retried, since the model may have run.
- NaN and infinite inputs raise `ValidationError` instead of a raw `ValueError`.

**Added**

- `ManagementClient` for projects, models, upstreams, keys, threats and activity.
- `AsyncBatmanClient`.
- `feedback()`, `PredictionResult.reason`, `.evidence` and `.note`.
- `EscalatedError`, `NotFoundError`, `RateLimitedError.decision`.
- Per-call `session_id` on `protect(...).predict()`.
- Retry delays, pandas inputs, and type information for type checkers.

## 0.1.0

First release.
