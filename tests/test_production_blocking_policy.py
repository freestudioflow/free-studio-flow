import pytest

from fsf.production.blocking_policy import resolve_blocking_policy
from fsf.production.contracts import ProductionError


def test_event_blocking_keeps_spatial_obligations_without_proxy_overlap_gate():
    profile = resolve_blocking_policy({"checks": ["blocking"]}, dense_generation_supported=False)
    assert not profile["pixel_overlap_required"]
    assert "timestamped" in profile["semantic_obligation"]
    assert "unknown" in profile["semantic_obligation"]


def test_exact_trajectory_requires_explicit_backend_support():
    shot = {"checks": ["blocking"], "blocking_policy": "exact"}
    with pytest.raises(ProductionError, match="CAPABILITY_GAP_DENSE_ACTOR_CONTROL"):
        resolve_blocking_policy(shot, dense_generation_supported=False)
    assert resolve_blocking_policy(shot, dense_generation_supported=True)["pixel_overlap_required"]
