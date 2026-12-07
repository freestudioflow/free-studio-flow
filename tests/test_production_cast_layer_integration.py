import pytest

from fsf.production.cast_layer_repair import qualify_visible_actor
from fsf.production.contracts import ProductionError
from fsf.production.identity_gate import bind_cast_layer_failures
from fsf.production.repair_scope import RepairScopePolicy


def test_expected_foreground_occlusion_does_not_fail_visible_actor():
    np = pytest.importorskip("numpy")
    matte = np.ones((1, 10), dtype=bool)
    occluder = np.array([[1] * 6 + [0] * 4], dtype=bool)
    target = ~occluder
    assert np.array_equal(qualify_visible_actor(matte, target, target, occluder), target)

    shifted = np.array([[1] * 6 + [0, 0, 0, 1]], dtype=bool)
    with pytest.raises(ProductionError, match="CAST_ALIGNMENT_CONFLICT"):
        qualify_visible_actor(shifted, target, target, occluder)


def test_layer_failure_enters_frame_based_scope_even_when_tracking_is_clean():
    rows = [{"frame": frame, "defects": [], "subjects": []} for frame in range(8)]
    failure = {"frame": 3, "code": "CAST_ALIGNMENT_CONFLICT", "identity": "operator"}
    bind_cast_layer_failures(rows, [failure])
    assert rows[3]["defects"] == ["CAST_ALIGNMENT_CONFLICT"]
    scope = RepairScopePolicy().route(rows[3]["actor_layer_defects"], frame_count=len(rows))
    assert scope["kind"] == "local"
    assert scope["intervals"][0]["identity"] == "operator"
