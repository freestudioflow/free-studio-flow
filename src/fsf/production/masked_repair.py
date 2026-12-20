"""Candidate-bound, mask-scoped visual repairs from an aligned donor clip."""
from collections import deque
from fractions import Fraction
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import time

from PIL import Image, ImageChops

from fsf.conformance.media import ensure_media_tools_on_path
from fsf.core.edit_store import edit_lock
from fsf.production.contracts import ProductionError, digest, integer, seal
from fsf.production.control import file_identity
from fsf.production.feature_delivery import _tool
from fsf.production.reference_coverage import _probe
from fsf.production.repair_appearance import locate_layer_anchor, measure_appearance, measure_layer_shape
from fsf.production.repair_seams import measure_seam, reconcile_seam
from fsf.production.take_guidance import guide_window


def _require(value, code="MASKED_REPAIR_INVALID"):
    if not value:
        raise ProductionError(code)


def _mask(root, spec, size):
    _require(isinstance(spec, dict) and set(spec) == {"file", "sha256"})
    name = spec["file"]
    _require(isinstance(name, str) and name == Path(name).name and name.endswith(".png"))
    path = root / name
    _require(file_identity(path)["sha256"] == spec["sha256"], "MASKED_REPAIR_INPUT_CHANGED")
    with Image.open(path) as image:
        _require(image.format == "PNG" and image.mode == "L" and image.size == size)
        _require(not any(image.histogram()[1:255]), "MASKED_REPAIR_NON_BINARY")
        mask = image.copy()
    _require(file_identity(path)["sha256"] == spec["sha256"], "MASKED_REPAIR_INPUT_CHANGED")
    return mask


def _expected_frame(root, spec, size):
    _require(isinstance(spec, dict) and set(spec) == {"file", "sha256"})
    name = spec["file"]
    _require(isinstance(name, str) and name == Path(name).name and name.endswith(".png"))
    path = root / name
    _require(file_identity(path)["sha256"] == spec["sha256"], "MASKED_REPAIR_INPUT_CHANGED")
    with Image.open(path) as image:
        _require(image.format == "PNG" and image.size == size)
        result = image.convert("RGB")
    _require(file_identity(path)["sha256"] == spec["sha256"], "MASKED_REPAIR_INPUT_CHANGED")
    return result


def inpaint_registered_background(frame, mask):
    """Extend nearby known color into a hole, smoothing only the reconstructed region."""
    width, height = frame.size
    known = bytearray(ImageChops.invert(mask).tobytes())
    image = bytearray(frame.tobytes())
    pending = deque()

    def neighbors(index):
        if index % width:
            yield index - 1
        if index % width < width - 1:
            yield index + 1
        if index >= width:
            yield index - width
        if index < width * (height - 1):
            yield index + width

    for index, occupied in enumerate(known):
        if not occupied and any(known[neighbor] == 255 for neighbor in neighbors(index)):
            pending.append(index)
            known[index] = 1
    while pending:
        index = pending.popleft()
        adjacent = tuple(neighbors(index))
        samples = [neighbor for neighbor in adjacent if known[neighbor] == 255]
        for channel in range(3):
            image[index * 3 + channel] = round(sum(image[neighbor * 3 + channel] for neighbor in samples) / len(samples))
        known[index] = 255
        for neighbor in adjacent:
            if not known[neighbor]:
                known[neighbor] = 1
                pending.append(neighbor)
    repaired = Image.frombytes("RGB", frame.size, bytes(image))
    from PIL import ImageFilter
    return Image.composite(repaired.filter(ImageFilter.GaussianBlur(1.2)), frame, mask)


def _part_measurements(frame, rules):
    """Measure a declared color feature inside and outside its geometry mask."""
    rows = []
    channels = frame.split()
    for rule, allowed, watched in rules:
        lead, other = rule["channels"]
        matched = ImageChops.subtract(channels[lead], channels[other]).point(
            lambda value: 255 if value >= rule["contrast"] else 0)
        inside = ImageChops.multiply(matched, allowed)
        escaped = ImageChops.multiply(matched, ImageChops.subtract(watched, allowed))
        count = inside.histogram()[255]
        outside = escaped.histogram()[255]
        bounds = inside.getbbox()
        row = {"id": rule["id"], "inside": count, "outside": outside, "bounds": bounds}
        row["pass"] = count >= rule["min_inside"] and outside <= rule["max_outside"]
        if "top_row" in rule:
            low, high = rule["top_row"]
            row["pass"] = row["pass"] and bounds is not None and low <= bounds[1] <= high
        rows.append(row)
    return rows

def repair_video(brief, report, specification, mask_root, candidate, donor, output, *, visual_guard=None):
    """Recompute repair permission, apply bound masks and verify a lossless result."""
    candidate, output = Path(candidate).absolute(), Path(output).absolute()
    donor = Path(donor).absolute() if donor is not None else None
    _require(isinstance(specification, dict))
    source_id = file_identity(candidate)
    donor_id = file_identity(donor) if donor is not None else None
    _require(specification.get("donor_sha256") == (donor_id["sha256"] if donor_id else None)
             and specification.get("candidate_sha256") == source_id["sha256"]
             and specification.get("contract_sha256") == digest(brief), "MASKED_REPAIR_INPUT_CHANGED")
    permission = guide_window(brief, source_id["sha256"], report, {"replace-region": "interval"})
    _require(permission["action"] == "repair", "MASKED_REPAIR_NOT_AUTHORIZED")
    count = integer(brief["frames"], 1, 240)
    dimensions = specification.get("resolution")
    _require(isinstance(dimensions, list) and len(dimensions) == 2)
    size = tuple(integer(value, 1, 1920) for value in dimensions)
    limit = integer(specification.get("max_mask_percent"), 1, 25)
    rate = specification.get("clock")
    _require(isinstance(rate, dict) and set(rate) == {"num", "den"})
    fps = Fraction(integer(rate["num"], 1, 120000), integer(rate["den"], 1, 10000))
    _require(fps <= 120 and output.suffix.lower() == ".mkv"
             and output.resolve() != candidate.resolve() and (donor is None or output.resolve() != donor.resolve()))
    seam_policy = specification.get("seam_policy")
    if seam_policy is not None:
        _require(isinstance(seam_policy, dict) and set(seam_policy) == {"gradient_limit", "max_excess_permille"})
        integer(seam_policy["gradient_limit"], 1, 254)
        integer(seam_policy["max_excess_permille"], 0, 1000)
    contours = specification.get("seam_reference")
    if contours is not None:
        _require(seam_policy is not None and isinstance(contours, list) and len(contours) == count)
    regions = specification.get("regions")
    _require(isinstance(regions, list) and 0 < len(regions) <= count * 4)
    by_frame = {}
    for row in regions:
        _require(isinstance(row, dict) and set(row) - {"retain", "lock_donor"} == {"frame", "check", "target", "edit", "protect"})
        index = integer(row["frame"], 0, count - 1)
        _require(any(span["code"] == row["check"] and span["identity"] == row["target"]
                     and span["start"] <= index < span["stop"] for span in permission["route"]["intervals"]),
                 "MASKED_REPAIR_OUTSIDE_SCOPE")
        by_frame.setdefault(index, []).append(row)

    part_rules = {}
    declared = specification.get("part_checks", [])
    _require(isinstance(declared, list) and len(declared) <= count * 8)
    for rule in declared:
        _require(isinstance(rule, dict) and set(rule) - {"top_row"} == {
            "id", "frame", "channels", "contrast", "min_inside", "max_outside", "allowed", "watch"})
        index = integer(rule["frame"], 0, count - 1)
        _require(isinstance(rule["id"], str) and rule["id"]
                 and isinstance(rule["channels"], list) and len(rule["channels"]) == 2)
        for channel in rule["channels"]:
            integer(channel, 0, 2)
        _require(rule["channels"][0] != rule["channels"][1])
        integer(rule["contrast"], 1, 255)
        for name in ("min_inside", "max_outside"):
            integer(rule[name], 0, size[0] * size[1])
        allowed = _mask(Path(mask_root), rule["allowed"], size)
        watched = _mask(Path(mask_root), rule["watch"], size)
        _require(watched.getbbox() and not ImageChops.subtract(allowed, watched).getbbox()
                 and allowed.histogram()[255] >= rule["min_inside"])
        if "top_row" in rule:
            top = rule["top_row"]
            _require(isinstance(top, list) and len(top) == 2)
            integer(top[0], 0, size[1] - 1)
            integer(top[1], top[0], size[1] - 1)
        part_rules.setdefault(index, []).append((rule, allowed, watched))
    appearance_rules = {}
    appearance = specification.get("appearance_checks", [])
    _require(isinstance(appearance, list) and len(appearance) <= count * 8)
    for rule in appearance:
        required = {"id", "frame", "reference", "watch", "limit", "max_excess"}
        _require(isinstance(rule, dict) and set(rule) - {"previous_reference"} == required)
        index = integer(rule["frame"], int("previous_reference" in rule), count - 1)
        _require(isinstance(rule["id"], str) and bool(rule["id"]))
        mask = _mask(Path(mask_root), rule["watch"], size)
        coverage = mask.histogram()[255]
        _require(coverage > 0)
        integer(rule["limit"], 0, 254)
        integer(rule["max_excess"], 0, coverage - 1)
        reference = _expected_frame(Path(mask_root), rule["reference"], size)
        prior = (_expected_frame(Path(mask_root), rule["previous_reference"], size)
                 if "previous_reference" in rule else None)
        appearance_rules.setdefault(index, []).append((rule, reference, mask, prior))

    layer_rules = {}
    layer_ranges = {}
    layers = specification.get("layer_checks", [])
    _require(isinstance(layers, list) and len(layers) <= count * 8)
    for rule in layers:
        _require(isinstance(rule, dict) and set(rule) - {"exclusion_palette", "channel_bounds", "verified_mask", "verified_reference", "trajectory"} == {
            "id", "frame", "watch", "visible", "occluded", "palette", "tolerance",
            "max_missing", "max_extra", "max_occluded", "max_step",
        })
        index = integer(rule["frame"], 0, count - 1)
        _require(isinstance(rule["id"], str) and bool(rule["id"]))
        palettes = [rule["palette"]]
        if "exclusion_palette" in rule:
            palettes.append(rule["exclusion_palette"])
        for palette in palettes:
            _require(isinstance(palette, list) and 0 < len(palette) <= 16)
            for color in palette:
                _require(isinstance(color, list) and len(color) == 3)
                for channel in color:
                    integer(channel, 0, 255)
        constraints = rule.get("channel_bounds", [])
        _require(isinstance(constraints, list) and len(constraints) <= 6)
        for constraint in constraints:
            _require(isinstance(constraint, list) and len(constraint) == 4)
            first, second, minimum, maximum = constraint
            integer(first, 0, 2)
            integer(second, 0, 2)
            _require(first != second)
            integer(minimum, -255, 255)
            integer(maximum, minimum, 255)
        integer(rule["tolerance"], 0, 254)
        integer(rule["max_step"], 0, max(size))
        watch, visible, occluded = (_mask(Path(mask_root), rule[key], size)
                                     for key in ("watch", "visible", "occluded"))
        _require(visible.getbbox() and not ImageChops.multiply(visible, occluded).getbbox()
                 and not ImageChops.subtract(ImageChops.lighter(visible, occluded), watch).getbbox())
        integer(rule["max_missing"], 0, visible.histogram()[255] - 1)
        integer(rule["max_extra"], 0, watch.histogram()[255])
        integer(rule["max_occluded"], 0, occluded.histogram()[255])
        names = layer_rules.setdefault(index, {})
        _require(rule["id"] not in names, "MASKED_REPAIR_DUPLICATE_LAYER_CHECK")
        anchored = None
        _require(("verified_mask" in rule) == ("verified_reference" in rule))
        if "verified_mask" in rule:
            mask = _mask(Path(mask_root), rule["verified_mask"], size)
            _require(mask.getbbox() and not ImageChops.subtract(mask, visible).getbbox())
            evidence = _expected_frame(Path(mask_root), rule["verified_reference"], size)
            anchored = (mask, evidence)
        trajectory = rule.get("trajectory")
        track = None
        if "trajectory" in rule:
            _require(isinstance(trajectory, dict) and set(trajectory) == {
                "mask", "reference", "point", "search_radius", "max_error",
            })
            support = _mask(Path(mask_root), trajectory["mask"], size)
            _require(support.getbbox() and not ImageChops.subtract(support, visible).getbbox())
            reference = _expected_frame(Path(mask_root), trajectory["reference"], size)
            point = trajectory["point"]
            _require(isinstance(point, list) and len(point) == 2)
            for coordinate, extent in zip(point, size, strict=True):
                integer(coordinate, 0, extent - 1)
            _require(support.getpixel(tuple(point)) == 255)
            radius = integer(trajectory["search_radius"], 0, 12)
            error = integer(trajectory["max_error"], 0, 254)
            track = (reference, support, point, radius, error)
        names[rule["id"]] = (rule, watch, visible, occluded, anchored, track)
        layer_ranges.setdefault(rule["id"], []).append(index)
    for indices in layer_ranges.values():
        _require(sorted(indices) == list(range(min(indices), max(indices) + 1)),
                 "MASKED_REPAIR_LAYER_CHECK_GAP")
    for label, indices in layer_ranges.items():
        _require(len({layer_rules[index][label][-1] is not None for index in indices}) == 1,
                 "MASKED_REPAIR_LAYER_TRACK_CHANGED")

    def layer_shape(image, entry, center=None):
        rule, watch, visible, occluded, anchored, track = entry
        budgets = {key: rule[key] for key in ("max_missing", "max_extra", "max_occluded", "max_step")}
        result = measure_layer_shape(image, watch, visible, occluded, rule["palette"], rule["tolerance"],
                                   center if track is None else None, exclusion_palette=rule.get("exclusion_palette", ()),
                                   channel_bounds=rule.get("channel_bounds", ()), verified=anchored, **budgets)
        if track is not None:
            point = locate_layer_anchor(image, *track)
            step = (sum((a - b) ** 2 for a, b in zip(point, center, strict=True)) ** .5
                    if point is not None and center is not None else None)
            result.update(silhouette_center=result["center"], center=point, step=step,
                          tracking="registered_anchor",
                          **{"pass": result["pass"] and point is not None
                                     and (step is None or step <= rule["max_step"])})
        return result

    def check_appearance(index, image, folder):
        results = []
        for rule, reference, mask, prior in appearance_rules.get(index, ()):
            previous = None
            if prior is not None:
                with Image.open(folder / f"{index - 1:06d}.png") as item:
                    previous = item.convert("RGB")
            result = measure_appearance(image, reference, mask, rule["limit"], rule["max_excess"],
                                        previous=previous, previous_reference=prior)
            results.append({"id": rule["id"], **result})
        for name, entry in layer_rules.get(index, {}).items():
            prior = layer_rules.get(index - 1, {}).get(name)
            center = None
            if prior is not None:
                with Image.open(folder / f"{index - 1:06d}.png") as item:
                    center = layer_shape(item, prior)["center"]
            result = layer_shape(image, entry, center)
            if prior is not None and center is None:
                result["pass"] = False
            results.append({"id": name, **result})
        return results

    ffmpeg, ffprobe = ensure_media_tools_on_path()
    _require(ffmpeg and ffprobe, "MASKED_REPAIR_TOOLS")
    deadline = time.monotonic() + 120
    with edit_lock(output):
        _require(not output.exists() and not output.is_symlink(), "MASKED_REPAIR_OUTPUT_EXISTS")
        with TemporaryDirectory(dir=output.parent, prefix=".masked-repair-") as temporary:
            root = Path(temporary)
            base = [ffmpeg, "-nostdin", "-v", "error", "-protocol_whitelist", "file"]

            def decode(path, label):
                pts, clock = _probe(path, ffprobe, deadline)
                # MKV often quantizes PTS to millisecond ticks. Require each
                # frame to be on the nearest native tick of the declared clock.
                _require(len(pts) == count and all(abs(tick * clock - index / fps) <= clock / 2
                         for index, (tick, _) in enumerate(pts)), "MASKED_REPAIR_CLOCK")
                folder = root / label
                folder.mkdir()
                _tool([*base, "-i", str(path), "-map", "0:v:0", "-fps_mode", "passthrough",
                       "-pix_fmt", "rgb24", "-start_number", "0", str(folder / "%06d.png")], deadline)
                return folder

            src = decode(candidate, "source")
            ref = decode(donor, "donor") if donor is not None else src
            composed = root / "composed"
            composed.mkdir()
            rows = []
            seam_masks = {}
            interface_masks = {}
            for index in range(count):
                name = f"{index:06d}.png"
                with Image.open(src / name) as a, Image.open(ref / name) as b:
                    _require(a.size == b.size == size and a.mode == b.mode == "RGB")
                    edit = Image.new("L", size)
                    protected = Image.new("L", size)
                    retained = Image.new("L", size)
                    locked = Image.new("L", size)
                    for region in by_frame.get(index, []):
                        edit = ImageChops.lighter(edit, _mask(Path(mask_root), region["edit"], size))
                        protected = ImageChops.lighter(protected, _mask(Path(mask_root), region["protect"], size))
                        if "retain" in region:
                            retained = ImageChops.lighter(retained, _mask(Path(mask_root), region["retain"], size))
                        if "lock_donor" in region:
                            locked = ImageChops.lighter(locked, _mask(Path(mask_root), region["lock_donor"], size))
                    _require(not ImageChops.subtract(locked, ImageChops.subtract(edit, retained)).getbbox(),
                             "MASKED_REPAIR_LOCK_OUTSIDE_SCOPE")
                    if not locked.getbbox():
                        locked = None
                    pixels = edit.histogram()[255]
                    _require(pixels * 100 <= size[0] * size[1] * limit, "MASKED_REPAIR_AREA")
                    _require(not ImageChops.multiply(edit, protected).getbbox(), "MASKED_REPAIR_PROTECTED")
                    frame = (Image.composite(b, a, edit) if donor is not None
                             else inpaint_registered_background(a, edit) if pixels else a.copy())
                    frame = Image.composite(a, frame, retained)
                    retained_inside = ImageChops.multiply(retained, edit)
                    seam = None
                    if seam_policy is not None and pixels:
                        # A fixed successor is part of the repair boundary. Its
                        # position is available before choosing a local trial.
                        following = {}
                        if index + 1 not in by_frame and index + 1 in layer_rules:
                            with Image.open(src / f"{index + 1:06d}.png") as successor:
                                for label in layer_rules.get(index, {}).keys() & layer_rules[index + 1].keys():
                                    entry = layer_rules[index + 1][label]
                                    following[label] = (layer_shape(successor, entry)["center"], entry[0]["max_step"])
                        eligible = None
                        if (visual_guard is not None or index in part_rules or index in appearance_rules or index in layer_rules
                                or retained_inside.getbbox() or locked is not None):
                            def eligible(trial):
                                check = (visual_guard(index, frame, trial) if visual_guard is not None
                                         else {"accepted": True})
                                parts = _part_measurements(trial, part_rules.get(index, ()))
                                fixed = retained_inside if locked is None else ImageChops.lighter(retained_inside, locked)
                                intact = not any(ImageChops.multiply(band, fixed).getbbox()
                                                 for band in ImageChops.difference(frame, trial).split())
                                visual = check_appearance(index, trial, composed)
                                boundary = []
                                for item in visual:
                                    if "center" not in item or item["id"] not in following:
                                        continue
                                    other, limit = following[item["id"]]
                                    center = item["center"]
                                    step = (sum((a - b) ** 2 for a, b in zip(center, other, strict=True)) ** .5
                                            if center is not None and other is not None else None)
                                    boundary.append({"id": item["id"], "step": step,
                                                     "pass": step is not None and step <= limit})
                                return {**check, "accepted": check["accepted"] and intact
                                        and all(p["pass"] for p in parts + visual + boundary),
                                        **({"fixed_successor": boundary} if boundary else {}),
                                        "parts": parts, **({"appearance": visual} if visual else {})}
                        expected = _expected_frame(Path(mask_root), contours[index], size) if contours else None
                        writable = ImageChops.subtract(edit, retained_inside)
                        fit_mask = writable if retained_inside.getbbox() and writable.getbbox() else edit
                        frame, seam = reconcile_seam(a, frame, fit_mask, seam_policy, eligible=eligible, expected=expected,
                                                     guide=b if donor is not None else None, locked=locked)
                        if fit_mask is not edit:
                            seam["fit_interface"] = seam["final"]
                            seam["final"] = measure_seam(a, frame, edit, seam_policy["gradient_limit"], expected)
                            outer = seam["final"]
                            budget = seam_policy["max_excess_permille"]
                            if (outer["excess_pairs"] * 1000 > outer["boundary_pairs"] * budget
                                    or outer["inward_excess_pairs"] * 1000 > outer["inward_pairs"] * budget):
                                seam["status"] = "fail"
                        mask_path = composed / f"{index:06d}-mask.png"
                        edit.save(mask_path)
                        seam_masks[index] = mask_path
                    retained_count = retained_inside.histogram()[255]
                    if retained_count:
                        _require(not any(ImageChops.multiply(band, retained_inside).getbbox()
                                         for band in ImageChops.difference(a, frame).split()),
                                 "MASKED_REPAIR_RETAINED_CHANGED")
                    outside = ImageChops.invert(edit)
                    outside_before = Image.composite(a, Image.new("RGB", size), outside)
                    outside_after = Image.composite(frame, Image.new("RGB", size), outside)
                    _require(outside_before.tobytes() == outside_after.tobytes(), "MASKED_REPAIR_OUTSIDE_CHANGED")
                    interface = None
                    if seam is not None and retained_inside.getbbox():
                        writable = ImageChops.subtract(edit, retained_inside)
                        if writable.getbbox():
                            interface = measure_seam(a, frame, writable, seam_policy["gradient_limit"], expected)
                            interface_path = composed / f"{index:06d}-interface.png"
                            writable.save(interface_path)
                            interface_masks[index] = interface_path
                            budget = seam_policy["max_excess_permille"]
                            if (interface["excess_pairs"] * 1000 > interface["boundary_pairs"] * budget
                                    or interface["inward_excess_pairs"] * 1000 > interface["inward_pairs"] * budget):
                                seam["status"] = "fail"
                            seam["retained_interface"] = interface
                    appearance_result = check_appearance(index, frame, composed)
                    frame.save(composed / name)
                    rows.append({"frame": index, "editable_pixels": pixels,
                                 **({"retained_pixels": retained_count} if retained_count else {}),
                                 "changed": frame.tobytes() != a.tobytes(),
                                 "outside_sha256": sha256(outside_after.tobytes()).hexdigest(),
                                 "frame_sha256": sha256(frame.tobytes()).hexdigest(), "seam": seam,
                                 **({"appearance": appearance_result} if appearance_result else {})})
            _require(any(row["changed"] for row in rows), "MASKED_REPAIR_NO_CHANGE")
            # Give encoding and decoded verification their own media-tool budget.
            deadline = time.monotonic() + 120
            staged = root / "output.mkv"
            _tool([*base, "-framerate", str(fps), "-start_number", "0", "-i", str(composed / "%06d.png"),
                   "-an", "-c:v", "ffv1", "-pix_fmt", "bgr0", str(staged)], deadline)
            decoded = decode(staged, "decoded")
            for row in rows:
                with Image.open(decoded / f"{row['frame']:06d}.png") as image:
                    _require(sha256(image.tobytes()).hexdigest() == row["frame_sha256"],
                             "MASKED_REPAIR_ENCODE_CHANGED")
                    if row["frame"] in appearance_rules or row["frame"] in layer_rules:
                        _require(check_appearance(row["frame"], image, decoded) == row["appearance"],
                                 "MASKED_REPAIR_APPEARANCE_RECHECK")
                    if row["frame"] in part_rules:
                        row["part_checks"] = _part_measurements(image, part_rules[row["frame"]])
                    if row["frame"] in seam_masks:
                        with Image.open(src / f"{row['frame']:06d}.png") as original, Image.open(seam_masks[row["frame"]]) as mask:
                            expected = _expected_frame(Path(mask_root), contours[row["frame"]], size) if contours else None
                            repeated = measure_seam(original, image, mask, seam_policy["gradient_limit"], expected)
                        _require(repeated == row["seam"]["final"], "MASKED_REPAIR_SEAM_RECHECK")
                        row["seam"]["decoded_recheck"] = repeated
                        if row["frame"] in interface_masks:
                            with Image.open(src / f"{row['frame']:06d}.png") as original, Image.open(interface_masks[row["frame"]]) as mask:
                                repeated_interface = measure_seam(original, image, mask,
                                                                  seam_policy["gradient_limit"], expected)
                            _require(repeated_interface == row["seam"]["retained_interface"],
                                     "MASKED_REPAIR_SEAM_RECHECK")
                            row["seam"]["decoded_retained_interface"] = repeated_interface
            _require(file_identity(candidate) == source_id and (donor is None or file_identity(donor) == donor_id),
                     "MASKED_REPAIR_INPUT_CHANGED")
            output_id = file_identity(staged)
            staged.rename(output)
    return seal({"schema_version": "fsf_masked_repair_receipt_v1", "state": "awaiting_independent_review",
                 "candidate": source_id, "donor": donor_id, "output": output_id,
                 "method": "aligned_donor" if donor is not None else "boundary_inpaint",
                 "seam_status": ("fail" if any(row["seam"] and row["seam"]["status"] == "fail" for row in rows)
                                 else "pass") if seam_policy is not None else "not_requested",
                 **({"part_status": "pass" if all(part["pass"] for row in rows
                                                 for part in row.get("part_checks", [])) else "fail"}
                    if part_rules else {}),
                 **({"appearance_status": "pass" if all(item["pass"] for row in rows
                                                       for item in row.get("appearance", [])) else "fail"}
                    if appearance_rules or layer_rules else {}),
                 "contract_sha256": digest(brief), "review_sha256": digest(report),
                 "specification_sha256": digest(specification), "permission": permission,
                 "frames": rows}, "receipt_digest")
