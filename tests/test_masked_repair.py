"""Regression for decoded-pixel preservation and protected-mask rejection."""

import subprocess

from PIL import Image
import pytest

from fsf.conformance.media import ensure_media_tools_on_path
from fsf.production.contracts import ProductionError, digest
from fsf.production.control import file_identity
from fsf.production.masked_repair import repair_video


def test_masked_repair_only_changes_authorized_pixels(tmp_path):
    ffmpeg, _ = ensure_media_tools_on_path()
    src, donor = tmp_path / "candidate.mkv", tmp_path / "donor.mkv"
    for output, color in ((src, "blue"), (donor, "red")):
        subprocess.run([ffmpeg, "-v", "error", "-f", "lavfi", "-i", f"color={color}:s=32x32:r=8:d=0.5",
                        "-c:v", "ffv1", str(output)], check=True, timeout=30)

    def mask(name, box=None):
        path = tmp_path / name
        image = Image.new("L", (32, 32))
        if box:
            image.paste(255, box)
        image.save(path)
        return {"file": name, "sha256": file_identity(path)["sha256"]}

    brief = {"frames": 4, "checks": {"component-count": {
        "target": "actor", "range": [0, 4], "bounds": {"min": 0, "max": 0},
    }}}
    candidate_sha = file_identity(src)["sha256"]
    report = {"candidate_sha256": candidate_sha, "contract_sha256": digest(brief),
              "checks": {"component-count": {
                  "target": "actor", "evidence": "Test observations.",
                  "observations": [{"frame": index, "value": int(index == 1)} for index in range(4)],
              }}}
    area = mask("edit.png", (2, 2, 10, 10))
    row = {"frame": 1, "check": "component-count", "target": "actor",
           "edit": area, "protect": area}
    spec = {"candidate_sha256": candidate_sha, "contract_sha256": digest(brief),
            "donor_sha256": file_identity(donor)["sha256"], "clock": {"num": 8, "den": 1},
            "resolution": [32, 32], "max_mask_percent": 10, "regions": [row]}
    output = tmp_path / "result.mkv"
    with pytest.raises(ProductionError, match="MASKED_REPAIR_PROTECTED"):
        repair_video(brief, report, spec, tmp_path, src, donor, output)
    assert not output.exists()
    row["protect"] = mask("protect.png")
    row["frame"] = 2
    with pytest.raises(ProductionError, match="MASKED_REPAIR_OUTSIDE_SCOPE"):
        repair_video(brief, report, spec, tmp_path, src, donor, output)
    row["frame"] = 1
    spec["part_checks"] = [{"id": "visible-part", "frame": 1, "channels": [0, 2],
                            "contrast": 40, "min_inside": 64, "max_outside": 0,
                            "allowed": area, "watch": mask("watch.png", (0, 0, 32, 32))}]
    receipt = repair_video(brief, report, spec, tmp_path, src, donor, output)
    assert receipt["state"] == "awaiting_independent_review"
    assert [row["frame"] for row in receipt["frames"] if row["changed"]] == [1]
    assert receipt["frames"][1]["editable_pixels"] == 64
    assert receipt["output"] == file_identity(output)
    assert receipt["part_status"] == "pass"
    assert receipt["frames"][1]["part_checks"][0]["inside"] == 64
    spec["part_checks"][0]["allowed"] = mask("expected-elsewhere.png", (12, 2, 20, 10))
    rejected = repair_video(brief, report, spec, tmp_path, src, donor, tmp_path / "wrong-part.mkv")
    assert rejected["part_status"] == "fail"
    assert rejected["frames"][1]["part_checks"][0]["outside"] == 64
    row["retain"] = mask("retain.png", (2, 2, 6, 10))
    spec["part_checks"][0].update(allowed=area, min_inside=32)
    retained = repair_video(brief, report, spec, tmp_path, src, donor, tmp_path / "retained.mkv")
    assert retained["part_status"] == "pass"
    assert retained["frames"][1]["part_checks"][0]["inside"] == 32

    reference = tmp_path / "reference.png"
    Image.new("RGB", (32, 32), (0, 0, 255)).save(reference)
    reference_spec = {"file": reference.name, "sha256": file_identity(reference)["sha256"]}
    spec["appearance_checks"] = [{"id": "unplanned-motion", "frame": 1,
                                  "reference": reference_spec, "previous_reference": reference_spec,
                                  "watch": area, "limit": 20, "max_excess": 0}]
    moving = repair_video(brief, report, spec, tmp_path, src, donor, tmp_path / "moving.mkv")
    assert moving["part_status"] == "pass"
    assert moving["appearance_status"] == "fail"
    assert moving["frames"][1]["appearance"][0]["excess_pixels"] == 32
    spec["appearance_checks"][0]["watch"] = row["retain"]
    still = repair_video(brief, report, spec, tmp_path, src, donor, tmp_path / "still.mkv")
    assert still["appearance_status"] == "pass"



def test_boundary_inpaint_requires_no_donor_and_preserves_surroundings():
    from fsf.production.masked_repair import inpaint_registered_background

    source = Image.new("RGB", (12, 12), (27, 49, 75))
    source.paste((250, 10, 5), (4, 4, 8, 8))
    mask = Image.new("L", source.size)
    mask.paste(255, (4, 4, 8, 8))
    repaired = inpaint_registered_background(source, mask)
    protected = Image.new("RGB", source.size, (27, 49, 75))
    assert repaired.tobytes() == protected.tobytes()
    assert source.getpixel((5, 5)) == (250, 10, 5)


def test_seam_reconciliation_reduces_added_edges_and_preserves_outside():
    from PIL import ImageChops

    from fsf.production.repair_seams import measure_seam, reconcile_seam

    original = Image.new("RGB", (32, 24), (50, 50, 50))
    candidate = original.copy()
    candidate.paste((90, 90, 90), (8, 6, 24, 18))
    mask = Image.new("L", original.size)
    mask.paste(255, (8, 6, 24, 18))
    corrected, receipt = reconcile_seam(original, candidate, mask,
                                        {"gradient_limit": 7, "max_excess_permille": 10})
    assert receipt["final"] == measure_seam(original, corrected, mask, 7)
    assert receipt["final"]["peak_added_gradient"] < receipt["initial"]["peak_added_gradient"]
    black = Image.new("RGB", original.size)
    outside = ImageChops.invert(mask)
    assert Image.composite(corrected, black, outside).tobytes() == Image.composite(original, black, outside).tobytes()


def test_seam_candidate_cannot_regress_a_visual_check():
    from fsf.production.repair_seams import reconcile_seam

    source = Image.new("RGB", (32, 24), (50, 50, 50))
    accepted = source.copy()
    accepted.paste((90, 90, 90), (8, 6, 24, 18))
    mask = Image.new("L", source.size)
    mask.paste(255, (8, 6, 24, 18))
    checked = []

    def visual_guard(candidate):
        checked.append(candidate.tobytes())
        return {"accepted": False, "checks": {"landmark": {"allowed": False}}}

    result, receipt = reconcile_seam(source, accepted, mask,
                                     {"gradient_limit": 7, "max_excess_permille": 10},
                                     eligible=visual_guard)
    assert checked and result.tobytes() == accepted.tobytes()
    assert receipt["status"] == "fail"
    assert all(not trial["visual_guard"]["accepted"] for trial in receipt["trials"])


def test_observed_actor_protection_does_not_include_disconnected_components():
    from fsf.production.temporal_repair import _extend_actor_protection

    frame = Image.new("RGB", (60, 40), (50, 50, 60))
    frame.paste((12, 45, 98), (5, 12, 36, 24))
    frame.paste((12, 45, 98), (38, 12, 46, 24))
    matte = Image.new("L", frame.size)
    matte.paste(255, (6, 14, 11, 21))
    protected = _extend_actor_protection(frame, matte, {
        "channel": 2, "comparisons": [[0, 28], [1, 10]], "padding": 1, "max_extension": 8,
    })
    assert protected.getpixel((15, 17)) == 255
    assert protected.getpixel((24, 17)) == 0  # Connected, but outside the authored tolerance.
    assert protected.getpixel((40, 17)) == 0


def test_authored_contour_only_explains_matching_contrast_direction():
    from fsf.production.repair_seams import measure_seam

    baseline = Image.new("RGB", (20, 20), (64, 64, 64))
    desired = baseline.copy()
    desired.paste((128, 128, 128), (8, 6, 14, 13))
    opposite = baseline.copy()
    opposite.paste((0, 0, 0), (8, 6, 14, 13))
    mask = Image.new("L", baseline.size)
    mask.paste(255, (8, 6, 14, 13))
    allowed = measure_seam(baseline, desired, mask, 7, expected=desired)
    wrong = measure_seam(baseline, opposite, mask, 7, expected=desired)
    assert allowed["expected_contour_pairs"] > 0 and allowed["excess_pairs"] == 0
    assert wrong["expected_contour_pairs"] == 0 and wrong["excess_pairs"] > 0


def test_rebuilds_every_frame_without_a_donor(tmp_path):
    ffmpeg, _ = ensure_media_tools_on_path()
    source = tmp_path / "source.mkv"
    color = (27, 49, 75)
    for index in range(4):
        frame = Image.new("RGB", (32, 32), color)
        frame.paste((250, index * 15, 5), (8, 8, 16, 16))
        frame.save(tmp_path / f"{index}.png")
    subprocess.run([ffmpeg, "-v", "error", "-framerate", "8", "-i", str(tmp_path / "%d.png"),
                    "-c:v", "ffv1", "-pix_fmt", "bgr0", str(source)], check=True, timeout=30)
    area = Image.new("L", (32, 32))
    area.save(tmp_path / "protected.png")
    area.paste(255, (8, 8, 16, 16))
    area.save(tmp_path / "edit.png")
    check = "unexpected-overlay"
    target = "visible-background"
    brief = {"frames": 4, "checks": {check: {"target": target, "range": [0, 4],
                                             "bounds": {"min": 0, "max": 0}}}}
    binding = {"candidate_sha256": file_identity(source)["sha256"], "contract_sha256": digest(brief)}
    report = {**binding, "checks": {check: {"target": target, "evidence": "Overlay in every input frame.",
               "observations": [{"frame": index, "value": 1} for index in range(4)]}}}
    edit = {"file": "edit.png", "sha256": file_identity(tmp_path / "edit.png")["sha256"]}
    protect = {"file": "protected.png", "sha256": file_identity(tmp_path / "protected.png")["sha256"]}
    spec = {**binding, "clock": {"num": 8, "den": 1}, "resolution": [32, 32], "max_mask_percent": 10,
            "seam_policy": {"gradient_limit": 7, "max_excess_permille": 10},
            "regions": [{"frame": index, "check": check, "target": target,
                         "edit": edit, "protect": protect} for index in range(4)]}
    output = tmp_path / "repaired.mkv"
    receipt = repair_video(brief, report, spec, tmp_path, source, None, output)
    assert receipt["method"] == "boundary_inpaint"
    assert receipt["seam_status"] == "pass"
    assert all(row["changed"] and row["seam"]["decoded_recheck"] == row["seam"]["final"]
               for row in receipt["frames"])
    pixels = subprocess.check_output([ffmpeg, "-v", "error", "-i", str(output), "-f", "rawvideo",
                                      "-pix_fmt", "rgb24", "pipe:1"], timeout=30)
    assert pixels == bytes(color) * (4 * 32 * 32)


def test_gradient_patch_retains_donor_detail_and_fits_boundary():
    from fsf.production.repair_seams import _gradient_patch

    original = Image.new("RGB", (24, 24), (100, 100, 100))
    guide = Image.new("RGB", original.size, (80, 80, 80))
    guide.paste((140, 140, 140), (10, 10, 14, 14))
    edit = Image.new("L", original.size)
    edit.paste(255, (4, 4, 20, 20))
    original.paste((210, 0, 0), (8, 8, 16, 16))
    patch = _gradient_patch(original, guide, guide, edit, 80)
    assert patch.getpixel((0, 0)) == original.getpixel((0, 0))
    assert patch.getpixel((4, 12))[0] >= 94
    assert patch.getpixel((11, 11))[0] - patch.getpixel((9, 11))[0] == 60
    assert patch.getpixel((11, 11))[0] == patch.getpixel((11, 11))[1]


def test_edge_projection_keeps_exterior_and_reconstructed_core():
    from fsf.production.repair_seams import _project_edge_gradients, measure_seam

    original = Image.new("RGB", (40, 40), (100, 100, 100))
    mask = Image.new("L", original.size)
    mask.paste(255, (6, 6, 34, 34))
    candidate = original.copy()
    candidate.paste((130, 130, 130), mask=mask)
    result = _project_edge_gradients(original, candidate, mask, 7)
    assert result.getpixel((5, 20)) == original.getpixel((5, 20))
    assert result.getpixel((20, 20)) == candidate.getpixel((20, 20))
    assert measure_seam(original, result, mask, 7)["excess_pairs"] == 0


def test_foreground_registration_tracks_source_without_moving_other_protection():
    from fsf.production.temporal_repair import _register_foreground

    source = Image.new("RGB", (32, 24), (80, 80, 80))
    source.paste((15, 40, 190), (12, 8, 19, 15))
    authored = Image.new("L", source.size)
    authored.paste(255, (9, 7, 16, 14))
    authored.paste(255, (1, 1, 3, 3))
    config = {"roi": [6, 4, 26, 22], "axis": 2, "comparison": 0,
              "threshold": 40, "radius": 5, "min_gain": 30}
    mask, fit = _register_foreground(source, authored, config)
    assert fit["status"] == "registered"
    assert fit["shift"] == [3, 1]
    assert mask.getpixel((1, 1)) == 255
    assert mask.getpixel((9, 7)) == 0
    assert mask.getpixel((18, 14)) == 255
    unchanged, absent = _register_foreground(Image.new("RGB", source.size), authored, config)
    assert absent["status"] == "unknown"
    assert unchanged.tobytes() == authored.tobytes()


def test_foreground_contour_changes_only_the_authorized_band():
    from fsf.production.temporal_repair import _register_foreground

    source = Image.new("RGB", (32, 24), (80, 80, 80))
    source.paste((15, 40, 190), (10, 6, 19, 16))
    source.paste((15, 40, 190), (20, 6, 21, 16))
    authored = Image.new("L", source.size)
    authored.paste(255, (8, 6, 18, 16))
    config = {"roi": [4, 3, 25, 20], "axis": 2, "comparison": 0, "threshold": 40,
              "radius": 4, "min_gain": 30, "contour_band_px": 3}
    mask, fit = _register_foreground(source, authored, config)
    assert fit["status"] == "contour_registered"
    assert mask.getpixel((12, 10)) == 255
    assert mask.getpixel((8, 10)) == 0
    assert mask.getpixel((18, 10)) == 255
    assert mask.getpixel((20, 10)) == 0


def test_surface_reconstruction_keeps_landmark_and_foreground():
    from fsf.production.temporal_repair import _layered_surface

    frame = Image.new("RGB", (40, 40), (100, 100, 100))
    frame.paste((12, 35, 170), (18, 17, 30, 23))
    plate = Image.new("RGB", frame.size, (90, 90, 90))
    plate.paste((190, 20, 20), (15, 16, 22, 24))
    surface = Image.new("L", frame.size)
    surface.paste(255, (7, 7, 34, 34))
    foreground = Image.new("L", frame.size)
    foreground.paste(255, (18, 17, 30, 23))
    core = Image.new("L", frame.size)
    core.paste(255, (15, 16, 22, 24))
    repaired = _layered_surface(frame, plate, surface, foreground, core, 4)
    assert repaired.getpixel((16, 19)) == (190, 20, 20)
    assert repaired.getpixel((20, 19)) == (12, 35, 170)
    assert repaired.getpixel((7, 12)) == frame.getpixel((7, 12))
    assert repaired.getpixel((0, 0)) == frame.getpixel((0, 0))


def test_foreground_calibration_window_is_half_open():
    from fsf.production.temporal_repair import _foreground_profile

    ordinary, contact = {"radius": 4}, {"radius": 2}
    profile = {"foreground_registration": ordinary,
               "foreground_registration_windows": [{"range": [7, 9], "registration": contact}]}
    assert [_foreground_profile(profile, index) for index in (6, 7, 8, 9)] == [
        ordinary, contact, contact, ordinary]


def test_local_foreground_reprojection_can_reveal_plate():
    from fsf.production.temporal_repair import _reproject_surface_foreground

    plate = Image.new("RGB", (64, 64), (90, 90, 90))
    plate.paste((195, 15, 12), (28, 23, 36, 26))
    source = plate.copy()
    source.paste((15, 45, 160), (25, 22, 39, 45))
    result = _reproject_surface_foreground(source, plate, (12, 10, 52, 54), 10, 18)
    assert result.getpixel((31, 24)) == plate.getpixel((31, 24))
    assert result.getpixel((31, 35)) == source.getpixel((31, 35))
    assert result.crop((0, 0, 12, 64)).tobytes() == source.crop((0, 0, 12, 64)).tobytes()


def test_projected_finger_attachment_rejects_a_detached_feature():
    from fsf.production.rigged_take import projected_attachment_pixels

    tip = Image.new("L", (12, 12))
    tip.paste(255, (4, 4, 7, 7))
    parent = Image.new("L", tip.size)
    parent.paste(255, (8, 4, 11, 7))
    assert projected_attachment_pixels(tip, parent) == 0
    parent.paste(255, (7, 4, 8, 7))
    assert projected_attachment_pixels(tip, parent) == 3


def test_actuated_projection_binds_geometry_to_visible_pixels(tmp_path):
    import json
    from fsf.production.rigged_take import verify_actuated_contact, verify_projected_contact

    brief = {"frames": 3, "contact_range": [1, 2], "release_frame": 2,
             "tolerance_m": .002, "minimum_travel_m": .012}
    samples = {"rows": [{"frame": i, "tip_point_m": [0, 0, tip],
                         "surface_point_m": [0, 0, surface], "device_travel_m": travel}
                        for i, (tip, surface, travel) in enumerate(
                            [(1.02, 1, 0), (.988, .988, .012), (1.02, 1, 0)])]}
    evidence = tmp_path / "geometry.json"
    evidence.write_text(json.dumps(samples))
    assert verify_actuated_contact(brief, evidence)["peak_travel_m"] == .012
    render, decoded, mask = [tmp_path / f"{name}.png" for name in ("render", "decoded", "mask")]
    Image.new("RGB", (3, 3), "red").save(render)
    Image.new("RGB", (3, 3), "red").save(decoded)
    Image.new("L", (3, 3), 255).save(mask)
    frame = {"frame": 1, "decoded_frame": decoded, "render_frame": render, "visible_mask": mask,
             "render_identity": file_identity(render), "mask_identity": file_identity(mask)}
    assert verify_projected_contact(brief, evidence, [frame])["projected_frames"][0]["pixels"] == 9
    Image.new("RGB", (3, 3), "blue").save(decoded)
    with pytest.raises(ProductionError, match="RIGGED_CONTACT_PROJECTION_MISMATCH"):
        verify_projected_contact(brief, evidence, [frame])
    samples["rows"][1]["tip_point_m"][2] += .01
    evidence.write_text(json.dumps(samples))
    with pytest.raises(ProductionError, match="RIGGED_FINGERTIP_CONTACT_INVALID"):
        verify_actuated_contact(brief, evidence)

def test_rebase_layer_removes_donor_plate_and_preserves_foreground():
    from PIL import Image
    from fsf.production.repair_seams import rebase_layer

    layer = Image.new("RGB", (3, 1))
    layer.putdata([(90, 90, 90), (100, 75, 95), (245, 120, 20)])
    source_plate = Image.new("RGB", layer.size, (90, 90, 90))
    target_plate = Image.new("RGB", layer.size, (40, 50, 60))
    matte = Image.new("L", layer.size)
    matte.putpixel((2, 0), 255)

    result = rebase_layer(layer, source_plate, target_plate, matte)
    assert [result.getpixel((x, 0)) for x in range(result.width)] == [(40, 50, 60), (50, 35, 65), (245, 120, 20)]


def test_layer_shape_checks_visible_occlusion_and_step():
    from fsf.production.repair_appearance import measure_layer_shape

    size = (12, 8)
    color = (27, 64, 124)
    watch = Image.new("L", size, 255)
    visible = Image.new("L", size)
    visible.paste(255, (2, 2, 6, 6))
    occluded = Image.new("L", size)
    occluded.paste(255, (7, 2, 11, 6))
    frame = Image.new("RGB", size)
    frame.paste(color, (2, 2, 6, 6))

    def check(previous):
        return measure_layer_shape(frame, watch, visible, occluded, [color], 0, previous,
                                   max_missing=0, max_extra=0, max_occluded=0, max_step=2)

    assert check((3, 4))["pass"]
    assert not check((9, 4))["pass"]
    frame.putpixel((8, 3), color)
    assert check((3, 4))["occluded"] == 1
    assert not check((3, 4))["pass"]


def test_layer_shape_accepts_only_unchanged_verified_pixels():
    from fsf.production.repair_appearance import measure_layer_shape

    size = (8, 6)
    hold = Image.new("L", size)
    hold.paste(255, (2, 2, 4, 4))
    reference = Image.new("RGB", size, (51, 61, 71))
    frame = reference.copy()
    watch = Image.new("L", size, 255)
    blocked = Image.new("L", size)

    def check():
        return measure_layer_shape(frame, watch, hold, blocked, [(120, 96, 70)], 10, None,
                                   max_missing=0, max_extra=0, max_occluded=0, max_step=1,
                                   verified=(hold, reference))

    assert check()["pass"]
    frame.putpixel((2, 2), (51, 61, 72))
    assert check()["missing"] == 1
    assert not check()["pass"]


def test_layer_anchor_tracks_material_patch_and_rejects_ambiguity():
    from fsf.production.repair_appearance import locate_layer_anchor

    size = (16, 12)
    pattern = Image.new("RGB", (3, 3), (12, 50, 100))
    pattern.putpixel((1, 0), (220, 40, 18))
    pattern.putpixel((2, 2), (5, 140, 220))
    reference = Image.new("RGB", size)
    reference.paste(pattern, (4, 4))
    support = Image.new("L", size)
    support.paste(255, (4, 4, 7, 7))
    frame = Image.new("RGB", size)
    frame.paste(pattern, (6, 3))
    assert locate_layer_anchor(frame, reference, support, (5, 5), 4, 0) == [7, 4]
    frame.paste(pattern, (2, 6))
    assert locate_layer_anchor(frame, reference, support, (5, 5), 4, 0) is None
