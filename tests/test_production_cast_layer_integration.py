import pytest

from fsf.production.cast_layer_repair import (
    actor_patch_ranges, place_segmented_actor, qualify_visible_actor, visible_actor_band_coverage,
)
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


def test_large_relocation_discards_competing_subject_pixels(monkeypatch):
    np = pytest.importorskip("numpy")
    cv = pytest.importorskip("cv2")
    frame = np.zeros((100, 100, 3), dtype=np.uint8)
    frame[20:80, 10:25] = (255, 0, 0)
    frame[20:80, 25:30] = (0, 255, 0)
    ids = np.zeros((100, 100), dtype=np.uint8)
    ids[20:80, 60:75] = 1
    depth = np.ones_like(ids, dtype=float)
    output = np.zeros_like(frame)

    def segment(_frame, result, *_args):
        result[20:80, 10:30] = cv.GC_FGD

    monkeypatch.setattr(cv, "grabCut", segment)
    box = (.10, .20, .30, .80)
    with pytest.raises(ProductionError, match="CAST_ALIGNMENT_SHIFT_UNSUPPORTED"):
        place_segmented_actor(frame, output, box, ids, depth, 1, equipment_id=9)
    matte = place_segmented_actor(
        frame, output, box, ids, depth, 1, equipment_id=9,
        competing_boxes=[(.25, .20, .30, .80)],
    )
    assert matte.any()
    assert not output[:, :, 1].any()
    assert not output[~matte].any()


def test_actor_patch_ranges_preserve_gaps_and_limit_ambiguous_repairs():
    rows = [
        {"frame": 4, "identity": "first"},
        {"frame": 3, "identity": "first"},
        {"frame": 5, "identity": None},
        {"frame": 7, "identity": "second"},
        {"frame": 5, "identity": None},
    ]
    assert list(actor_patch_ranges(rows, ["first", "second"], max_frames=2)) == [
        ("first", 3, 5), ("first", 5, 6), ("second", 5, 6), ("second", 7, 8),
    ]


def test_visible_body_bands_detect_missing_legs_and_ignore_authored_occlusion():
    np = pytest.importorskip("numpy")
    plate = np.zeros((60, 30, 3), dtype=np.uint8)
    body = np.zeros((60, 30), dtype=bool)
    body[10:50, 10:20] = True
    image = plate.copy()
    image[10:40, 10:20] = 127
    bands = visible_actor_band_coverage(image, plate, body)
    assert [band["filled_pixels"] for band in bands] == [100, 100, 100, 0]
    body[40:50] = False
    assert all(band["filled_pixels"] == band["expected_pixels"]
               for band in visible_actor_band_coverage(image, plate, body))
