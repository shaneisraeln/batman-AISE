"""Query-level behavior: what a caller asks of the model, row by row.

The per-request session state treats a request as one query. That misses two
ways of hiding model extraction: packing many queries into one request, and
spreading them over many session ids. This module tracks individual rows per
session and per API key, and runs the same extraction detector over them.
"""

from __future__ import annotations

import threading
from collections import deque

import numpy as np

from batman.config import QueryVolumeConfig
from batman.detection.extraction import ExtractionDetector, ExtractionResult
from batman.features import behavioral as bh
from batman.features.session import MAX_REQUESTS, TIME_HORIZON_S, SessionState, SessionStore

# A row this many times larger than the batch's median row is an outlier.
ROW_OUTLIER_RATIO = 100.0

# Rotation: at least this many requests, with this share of distinct sessions.
# Ordinary applications reuse a session for several requests.
MIN_REQUESTS_FOR_ROTATION = 20
ROTATION_RATIO = 0.5


def row_outlier_index(rows: np.ndarray) -> int | None:
    """Index of a row whose magnitude dwarfs the rest of its batch, if any."""
    if len(rows) < 2:
        return None
    norms = np.linalg.norm(rows, axis=1)
    worst = int(np.argmax(norms))
    # Median of the *other* rows, so a two-row batch is judged correctly.
    typical = float(np.median(np.delete(norms, worst)))
    return worst if typical > 0 and norms[worst] > ROW_OUTLIER_RATIO * typical else None


class QueryTracker:
    def __init__(
        self,
        config: QueryVolumeConfig | None = None,
        detector: ExtractionDetector | None = None,
    ):
        self.config = config or QueryVolumeConfig()
        self.detector = detector or ExtractionDetector()
        self._states = SessionStore()
        self._row_windows: dict[str, deque[tuple[float, int]]] = {}
        self._batched: dict[str, float] = {}  # session scope -> last batch time
        self._key_sessions: dict[str, deque[str]] = {}
        self._lock = threading.Lock()

    def admit_rows(self, caller: str, n: int, now: float) -> bool:
        """Charge ``n`` rows to the caller's rolling-minute quota."""
        with self._lock:
            window = self._row_windows.setdefault(caller, deque())
            while window and window[0][0] <= now - 60.0:
                window.popleft()
            # A single oversized request is always admitted on an empty window;
            # otherwise a quota below the batch limit would lock the caller out.
            if window and sum(c for _, c in window) + n > self.config.rows_per_minute:
                return False
            window.append((now, n))
            return True

    def strongest(
        self,
        base: ExtractionResult,
        rows: np.ndarray,
        session_scope: str,
        key_id: str | None,
        now: float,
    ) -> ExtractionResult:
        """Record the rows and return the strongest extraction evidence."""
        best = base
        with self._lock:
            session_state = self._record(f"s:{session_scope}", rows, now)
            if len(rows) > 1:
                self._batched[session_scope] = now
                self._prune_batched(now)
            # Sessions that only send single rows are fully covered by ``base``.
            if session_scope in self._batched:
                cap = 1.0 if session_state.request_count > self.config.batch_row_allowance else 0.5
                best = _stronger(best, self._detect(session_state, now), cap, "batched queries")

            if key_id:
                key_state = self._record(f"k:{key_id}", rows, now)
                recent = self._key_sessions.setdefault(key_id, deque(maxlen=MAX_REQUESTS))
                recent.append(session_scope)
                sessions = len(set(recent))
                rotating = (
                    len(recent) >= MIN_REQUESTS_FOR_ROTATION
                    and sessions / len(recent) >= ROTATION_RATIO
                )
                heavy = key_state.recent_request_rate(now) >= self.detector.rate_threshold
                if sessions > 1 and (rotating or heavy):
                    best = _stronger(
                        best, self._detect(key_state, now), self.config.key_signal_cap,
                        f"{sessions} sessions on one API key",
                    )
        return best

    def _record(self, key: str, rows: np.ndarray, now: float) -> SessionState:
        state = self._states.get(key)
        # Start over after an idle gap, so a steady daily job never accumulates
        # into an "abnormally long session".
        if state.timestamps and state.timestamps[-1] < now - TIME_HORIZON_S:
            self._states.reset(key)
            state = self._states.get(key)
        state.request_count += len(rows)
        tail = rows[-MAX_REQUESTS:]
        state.timestamps.extend([now] * len(tail))
        state.recent_inputs.extend(np.array(tail, dtype=float))
        return state

    def _detect(self, state: SessionState, now: float) -> ExtractionResult:
        *previous, current = state.recent_inputs
        duplicate, unique = bh.duplicate_and_unique_ratios(current, previous)
        return self.detector.detect(
            {
                "request_rate": state.recent_request_rate(now),
                "session_request_count": float(state.request_count),
                "unique_input_ratio": unique,
                "duplicate_ratio": duplicate,
                "query_similarity": bh.query_similarity(current, previous),
            },
            state,
        )

    def _prune_batched(self, now: float) -> None:
        if len(self._batched) > 10000:
            self._batched = {k: t for k, t in self._batched.items() if t > now - TIME_HORIZON_S}


def _stronger(
    best: ExtractionResult, other: ExtractionResult, cap: float, how: str
) -> ExtractionResult:
    score = min(other.score, cap)
    if score <= best.score:
        return best
    return ExtractionResult(
        threat_type=other.threat_type,
        score=score,
        evidence=[*other.evidence, f"pattern seen over {how}"],
    )
