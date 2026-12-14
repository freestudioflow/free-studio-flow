import pytest

from fsf.production.contracts import ProductionError
from fsf.production.draft_take import bind_draft_controls, bind_photographic_opening


def test_draft_windows_share_boundary_evidence_without_overlapping_delivery(tmp_path):
    plan = {"frames": 3, "windows": [
        {"index": 1, "deliver": [0, 2], "first": {"frame": 0}, "last": {"frame": 2}},
        {"index": 2, "deliver": [2, 3], "first": {"frame": 2}, "last": {"frame": 2}},
    ]}
    frames = [tmp_path / f"{index:06d}.npz" for index in range(3)]
    for path in frames:
        path.touch()
    assert bind_draft_controls(plan, tmp_path) == {1: frames, 2: [frames[-1]]}
    plan["windows"][1]["deliver"] = [1, 3]
    with pytest.raises(ProductionError, match="DRAFT_TIMELINE_INVALID"):
        bind_draft_controls(plan, tmp_path)


def test_draft_controls_follow_only_admitted_aliases(tmp_path):
    controls = tmp_path / "controls"
    controls.mkdir()
    tail = tmp_path / "tail"
    tail.mkdir()
    frame = tail / "000000.npz"
    frame.touch()
    try:
        (controls / frame.name).symlink_to(frame)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation unavailable")
    plan = {"frames": 1, "windows": [
        {"index": 1, "deliver": [0, 1], "first": {"frame": 0}, "last": {"frame": 0}},
    ]}
    with pytest.raises(ProductionError, match="DRAFT_CONTROL_SOURCE_OUTSIDE_ROOT"):
        bind_draft_controls(plan, controls)
    assert bind_draft_controls(plan, controls, admitted_roots=[tail]) == {1: [frame]}


def test_photographic_opening_rejects_missing_and_nonrigid_candidates(tmp_path):
    binding = {"frame": 20, "geometry_sha256": "geometry", "visibility_sha256": "depth"}
    with pytest.raises(ProductionError, match="PHOTOGRAPHIC_OPENING_MISSING"):
        bind_photographic_opening(tmp_path, None, **binding)
    candidate = {"frame": 20, "whitebox_sha256": "geometry", "visibility_sha256": "depth",
                 "method": "piecewise_affine"}
    with pytest.raises(ProductionError, match="PHOTOGRAPHIC_OPENING_METHOD_UNQUALIFIED"):
        bind_photographic_opening(tmp_path, candidate, **binding)
