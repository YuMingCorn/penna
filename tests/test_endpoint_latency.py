"""Deterministic boundary and recovery tests for Endpoint.record_latency."""

from __future__ import annotations

import math

import pytest

from penna.model.endpoint import Endpoint

_OVERFLOW_DURATION_S = 1.797693134862316e+305


def test_record_latency_rejects_ms_overflow_without_poisoning() -> None:
    assert math.isfinite(_OVERFLOW_DURATION_S)
    assert not math.isfinite(_OVERFLOW_DURATION_S * 1000.0)

    # First sample overflows duration_s * 1000.0 -> rejected cleanly, remains None.
    ep_fresh = Endpoint()
    ep_fresh.record_latency(_OVERFLOW_DURATION_S, alpha=0.3)
    assert ep_fresh.estimated_latency_ms() is None
    assert ep_fresh._ewma_latency_ms is None

    # Subsequent valid sample still records cleanly.
    ep_fresh.record_latency(0.1, alpha=0.3)
    assert ep_fresh.estimated_latency_ms() == pytest.approx(100.0)

    # Overflow sample after a healthy EWMA leaves the existing estimate untouched.
    ep_warm = Endpoint()
    ep_warm.record_latency(0.1, alpha=0.3)
    ep_warm.record_latency(_OVERFLOW_DURATION_S, alpha=0.3)
    assert ep_warm.estimated_latency_ms() == pytest.approx(100.0)


@pytest.mark.parametrize("poison", [float("inf"), float("-inf"), float("nan"), 0.0, -5.0])
@pytest.mark.parametrize("alpha", [0.3, 1.0])
def test_record_latency_recovers_from_corrupted_ewma_state(poison: float, alpha: float) -> None:
    ep = Endpoint()
    ep._ewma_latency_ms = poison
    assert ep.estimated_latency_ms() is None

    ep.record_latency(0.1, alpha=alpha)
    est = ep.estimated_latency_ms()
    assert est == pytest.approx(100.0)
    assert math.isfinite(est)


@pytest.mark.parametrize("bad_alpha", [float("nan"), float("inf"), float("-inf"), 0.0, -0.5, 1.5])
def test_record_latency_rejects_invalid_alpha(bad_alpha: float) -> None:
    ep = Endpoint()
    ep.record_latency(0.1, alpha=0.3)
    ep.record_latency(0.5, alpha=bad_alpha)
    assert ep.estimated_latency_ms() == pytest.approx(100.0)


def test_record_latency_alpha_one_replaces_finite_state() -> None:
    ep = Endpoint()
    ep.record_latency(0.2, alpha=0.3)
    ep.record_latency(0.05, alpha=1.0)
    assert ep.estimated_latency_ms() == pytest.approx(50.0)
