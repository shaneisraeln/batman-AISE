"""Extraction detection must not depend on how the caller packages its queries."""

from __future__ import annotations

import numpy as np
import pytest

from batman.config import QueryVolumeConfig, RateLimitConfig, Settings
from batman.engine import SecurityEngine
from batman.features.queries import row_outlier_index
from batman.types import Action, ThreatType


def _engine(path, **volume):
    settings = Settings(
        db_path=path,
        rate_limit=RateLimitConfig(requests_per_minute=10**6, burst=10**6),
        query_volume=QueryVolumeConfig(**volume),
    )
    return SecurityEngine(settings=settings, enable_llm=False)


def _send(engine, rows, session="default", project="p1", key="k1"):
    decision, _, event = engine.analyze_request(
        rows, project_id=project, model_id=f"{project}-m", session_id=session, key_id=key
    )
    return decision, event


@pytest.fixture
def engine(tmp_db):
    return _engine(tmp_db)


def test_same_session_id_is_not_shared_between_tenants(engine, reference):
    for row in reference[:150]:
        attacker, _ = _send(engine, [row], project="a", key="ka")
    assert attacker.action == Action.BLOCK
    victim, _ = _send(engine, [reference[0]], project="b", key="kb")
    assert victim.allowed()
    assert victim.threat_type == ThreatType.NONE


def test_first_large_batch_is_flagged_but_not_blocked(engine, reference):
    decision, event = _send(engine, reference)
    assert decision.action == Action.LOG
    assert decision.threat_type == ThreatType.MODEL_EXTRACTION
    assert event.row_count == len(reference)


def test_sustained_batches_are_enforced(tmp_db, reference):
    engine = _engine(tmp_db, batch_row_allowance=300)
    actions = [_send(engine, reference)[0].action for _ in range(4)]
    assert actions[0] == Action.LOG
    assert actions[-1] in (Action.RATE_LIMIT, Action.BLOCK)


def test_rotating_sessions_is_flagged(engine, reference):
    decisions = [_send(engine, [row], session=f"s{i}")[0] for i, row in enumerate(reference)]
    assert decisions[-1].threat_type == ThreatType.MODEL_EXTRACTION
    assert decisions[-1].action == Action.LOG  # shared keys look similar: not blocked


def test_rotating_sessions_can_be_enforced(tmp_db, reference):
    engine = _engine(tmp_db, key_signal_cap=1.0)
    decisions = [_send(engine, [row], session=f"s{i}")[0] for i, row in enumerate(reference)]
    assert not decisions[-1].allowed()


def test_app_with_many_ordinary_users_is_not_flagged(engine, reference):
    """Ten requests per user, sixty in total: below any extraction threshold."""
    decisions = [
        _send(engine, [row], session=f"user{i % 6}")[0] for i, row in enumerate(reference[:60])
    ]
    assert all(d.threat_type != ThreatType.MODEL_EXTRACTION for d in decisions)


def test_row_quota(tmp_db, reference):
    engine = _engine(tmp_db, rows_per_minute=250)
    assert _send(engine, reference)[0].allowed()
    assert _send(engine, reference, session="other")[0].action == Action.RATE_LIMIT


def test_outlier_hidden_in_batch_is_reported(engine, reference):
    rows = reference[:20].copy()
    rows[13] *= 1e6
    decision, _ = _send(engine, rows)
    assert decision.threat_type == ThreatType.ANOMALOUS_INPUT
    assert any("row 13" in r.message for r in decision.evidence.rule_events)


def test_row_outlier_index(reference):
    assert row_outlier_index(reference) is None
    assert row_outlier_index(reference[:1]) is None
    assert row_outlier_index(np.array([[1.0, 1.0], [1e6, 1.0]])) == 1
    assert row_outlier_index(np.zeros((3, 2))) is None


def test_flagged_request_keeps_its_explanation(engine, reference):
    _, event = _send(engine, reference)
    stored = engine.store.get_telemetry(event.request_id)
    assert stored["key_id"] == "k1"
    assert stored["evidence"]["evidence"]
    assert stored["explanation"]["summary"]
    assert "rag_context" not in stored["explanation"]
