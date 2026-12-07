from PIL import Image

from fsf.production.frame_quality import (
    DecodedFrameChecks, LandmarkObligation, OverlapContinuity, PixelObligation,
    composition_obligations, composite_visible_patch,
)
from fsf.production.window_quality import WindowQuality


def test_equipment_and_composition_share_measured_landmark_points():
    expected = {"a": (.2, .2), "b": (.8, .2), "c": (.2, .8)}
    observed = dict(expected)
    checks = composition_obligations(expected, point_tolerance=.04, scale_tolerance=.05)
    evaluate = DecodedFrameChecks(lambda _: [checks], lambda _, check: observed.get(check.identity))
    frame = Image.new("RGB", (16, 16))
    assert evaluate([frame], {}) == []

    observed["b"] = (.6, .2)
    observed.pop("c")
    defects = evaluate([frame], {})
    assert {(row["code"], row["reason"]) for row in defects} == {
        ("EQUIPMENT_LANDMARK_MISMATCH", "out_of_tolerance"),
        ("EQUIPMENT_LANDMARK_MISMATCH", "unmeasured"),
        ("CAMERA_COMPOSITION_MISMATCH", "out_of_tolerance"),
        ("CAMERA_COMPOSITION_MISMATCH", "unmeasured"),
    }


def test_decoded_equipment_patch_repairs_only_visible_pixels():
    box = (1, 1, 3, 3)
    frame = Image.new("RGB", (4, 4))
    expected = Image.new("RGB", (2, 2), "white")
    mask = Image.new("L", (2, 2))
    mask.putpixel((0, 0), 255)
    obligation = PixelObligation("DISPLAY_STATE", "instrument", box, expected, 2, mask)
    checker = DecodedFrameChecks(lambda _: [(obligation,)], lambda *_: None)

    def patch(frames, _, scope, __):
        return [composite_visible_patch(frames[scope.start], expected, box, mask)]

    quality = WindowQuality({"equipment": checker}, {("equipment", "DISPLAY_STATE"): patch})
    failed = quality.verify([frame], {})
    assert len(failed) == 1
    repaired = quality.repair([frame], {}, failed, 0)
    assert repaired[0].getpixel((1, 1)) == (255, 255, 255)
    assert repaired[0].getpixel((1, 2)) == (0, 0, 0)
    assert quality.verify(repaired, {}) == []


def test_missing_contact_and_wrong_heading_are_rejected_from_candidate():
    frame = Image.new("RGB", (4, 4), "white")
    turn = LandmarkObligation("HEADING", "operator", (350,), (15,), (0,))
    hand = LandmarkObligation("CONTACT", "tool", (1, 2), (.2, .2))
    checker = DecodedFrameChecks(lambda _: [(turn, hand)],
                                lambda image, check: (180,) if check is turn else None)
    assert [(v["code"], v["reason"]) for v in checker([frame], {})] == [
        ("HEADING", "out_of_tolerance"), ("CONTACT", "unmeasured")
    ]
    wrapped = DecodedFrameChecks(lambda _: [(turn,)], lambda *_: (0,))
    assert wrapped([frame], {}) == []


def test_overlap_uses_accepted_same_time_pixels():
    black = Image.new("RGB", (4, 4))
    white = Image.new("RGB", (4, 4), "white")
    segment = {"core": [8, 16], "context": [7, 16]}
    check = OverlapContinuity(14)
    assert check([black, white], segment, [black]) == []
    assert check([white, white], segment, [black])[0]["code"] == "SEAM_OVERLAP_MISMATCH"
