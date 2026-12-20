"""Independent ROI measurements and self-temporal repair for fixed-view media."""
from collections import deque
from fractions import Fraction
import shutil
from pathlib import Path
import time

from PIL import Image, ImageChops, ImageFilter, ImageStat

from fsf.conformance.media import ensure_media_tools_on_path
from fsf.production.contracts import digest, integer, key, publish, seal
from fsf.production.control import file_identity
from fsf.production.feature_delivery import _tool
from fsf.production.repair_appearance import appearance_residual
from fsf.production.masked_repair import _expected_frame, _mask, _require, repair_video
from fsf.production.reference_coverage import _probe
from fsf.production.take_guidance import guide_window


def _delta(a, b):
    r, g, b = ImageChops.difference(a, b).split()
    return ImageChops.lighter(ImageChops.lighter(r, g), b)


def _threshold(image, threshold):
    return image.point(lambda value: 255 if value > threshold else 0)


def _box(value, size):
    _require(isinstance(value, list) and len(value) == 4
             and all(type(coordinate) is int for coordinate in value))
    left, top, right, bottom = value
    _require(0 <= left < right <= size[0] and 0 <= top < bottom <= size[1])
    return tuple(value)


def _expand(mask, size, box):
    result = Image.new("L", size)
    result.paste(mask, box[:2])
    return result


def _core(reference, frame, configuration, protected):
    box = _box(configuration["roi"], frame.size)
    threshold = integer(configuration["threshold"], 1, 254)
    delta = _threshold(_delta(reference.crop(box), frame.crop(box)), threshold)
    if configuration["kind"] == "background-residual":
        return ImageChops.multiply(_expand(delta, frame.size, box), ImageChops.invert(protected))
    _require(configuration["kind"] == "landmark-residual")
    r, g, b = reference.crop(box).split()
    chroma = ImageChops.subtract(ImageChops.lighter(ImageChops.lighter(r, g), b),
                                  ImageChops.darker(ImageChops.darker(r, g), b))
    target = _threshold(chroma, integer(configuration["minimum_chroma"], 1, 254))
    _require(target.getbbox(), "TEMPORAL_REPAIR_LANDMARK_UNKNOWN")
    return ImageChops.multiply(_expand(ImageChops.multiply(target, delta), frame.size, box),
                              ImageChops.invert(protected))


def _frame(folder, index):
    with Image.open(folder / f"{index:06d}.png") as image:
        return image.convert("RGB")


def _write_mask(folder, name, image):
    path = folder / name
    image.save(path)
    return {"file": name, "sha256": file_identity(path)["sha256"]}


def _references(brief, profile, frames, mask_root):
    references = {}
    for name, configuration in profile["checks"].items():
        key(name)
        if configuration["kind"] == "registered-appearance":
            continue
        index = integer(configuration["reference_frame"], 0, brief["frames"] - 1)
        _require(index < brief["checks"][name]["range"][0], "TEMPORAL_REPAIR_REFERENCE_OVERLAP")
        reference = _frame(frames, index)
        if "registered_background" in configuration:
            clean = configuration["registered_background"]
            _require(configuration["kind"] == "background-residual"
                     and isinstance(clean, dict) and set(clean) == {"image", "roi"})
            roi = _box(clean["roi"], reference.size)
            outer = _box(configuration["roi"], reference.size)
            _require(outer[0] <= roi[0] < roi[2] <= outer[2]
                     and outer[1] <= roi[1] < roi[3] <= outer[3])
            plate = _expected_frame(mask_root, clean["image"], reference.size)
            reference.paste(plate.crop(roi), roi[:2])
        references[name] = reference
    return references


def _visual_guard(brief, profile, mask_root, frames):
    references = _references(brief, profile, frames, mask_root)
    size = _frame(frames, 0).size
    authored = [_mask(mask_root, item, size) for item in profile["protect"]]
    observed = [_extend_actor_protection(_frame(frames, index), mask, profile.get("actor_protection"))
                for index, mask in enumerate(authored)]

    def compare(index, baseline, trial):
        measurements = {}
        for name, obligation in brief["checks"].items():
            start, stop = obligation["range"]
            if not start <= index < stop:
                continue
            config = profile["checks"][name]
            if config["kind"] == "registered-appearance":
                # Declarative appearance checks remeasure sequenced trial frames.
                continue
            anchor = references[name]
            protected = observed[index] if config["kind"] == "background-residual" else authored[index]
            before = _core(anchor, baseline, config, protected).histogram()[255]
            after = _core(anchor, trial, config, protected).histogram()[255]
            # A passing metric must stay within the original budget; a
            # failing one cannot get worse while treating another defect.
            upper = max(before, obligation["bounds"]["max"])
            lower = min(before, obligation["bounds"]["min"])
            measurements[name] = {"baseline": before, "candidate": after, "allowed": lower <= after <= upper}
        return {"accepted": all(row["allowed"] for row in measurements.values()), "checks": measurements}

    return compare


def _extend_actor_protection(frame, authored, profile):
    """Keep the observed component connected to the authored visible actor."""
    if profile is None:
        return authored
    _require(isinstance(profile, dict) and set(profile) == {"channel", "comparisons", "padding", "max_extension"})
    selected = integer(profile["channel"], 0, 2)
    channels = frame.split()
    qualifying = Image.new("L", frame.size, 255)
    for comparison in profile["comparisons"]:
        _require(isinstance(comparison, list) and len(comparison) == 2)
        other = integer(comparison[0], 0, 2)
        limit = integer(comparison[1], 1, 254)
        qualifying = ImageChops.multiply(
            qualifying, _threshold(ImageChops.subtract(channels[selected], channels[other]), limit))
    width, height = frame.size
    available = bytearray(qualifying.tobytes())
    anchors = ImageChops.multiply(qualifying, authored).tobytes()
    found = bytearray(width * height)
    pending = deque(index for index, value in enumerate(anchors) if value)
    for index in pending:
        found[index] = 255
    while pending:
        index = pending.popleft()
        adjacent = []
        if index % width:
            adjacent.append(index - 1)
        if index % width < width - 1:
            adjacent.append(index + 1)
        if index >= width:
            adjacent.append(index - width)
        if index < width * (height - 1):
            adjacent.append(index + width)
        for neighbor in adjacent:
            if available[neighbor] and not found[neighbor]:
                found[neighbor] = 255
                pending.append(neighbor)
    observed = Image.frombytes("L", frame.size, bytes(found))
    padding = integer(profile["padding"], 1, 12)
    maximum = integer(profile["max_extension"], padding, 64)
    # Compose small square dilations instead of a single large rank filter.
    envelope = authored
    remaining = maximum
    while remaining:
        step = min(remaining, 4)
        envelope = envelope.filter(ImageFilter.MaxFilter(2 * step + 1))
        remaining -= step
    observed = ImageChops.multiply(observed.filter(ImageFilter.MaxFilter(2 * padding + 1)), envelope)
    return ImageChops.lighter(authored, observed)


def _register_foreground(frame, authored, config):
    """Fit a bounded translation against the unchanged source silhouette."""
    if config is None:
        return authored, None
    _require(set(config) - {"contour_band_px"} == {"roi", "axis", "comparison", "threshold", "radius", "min_gain"})
    box = _box(config["roi"], frame.size)
    axis = integer(config["axis"], 0, 2)
    comparison = integer(config["comparison"], 0, 2)
    threshold = integer(config["threshold"], 1, 254)
    radius = integer(config["radius"], 1, 12)
    gain = integer(config["min_gain"], 1, 500)
    channels = frame.crop(box).split()
    observed = _threshold(ImageChops.subtract(channels[axis], channels[comparison]), threshold)
    template = authored.crop(box)
    count = template.histogram()[255]
    if not count or not observed.getbbox():
        return authored, {"status": "unknown", "reason": "missing_silhouette"}
    if "contour_band_px" in config:
        band = integer(config["contour_band_px"], 1, 8)
        core = template.filter(ImageFilter.MinFilter(2 * band + 1))
        envelope = template.filter(ImageFilter.MaxFilter(2 * band + 1))
        support = ImageChops.multiply(observed, template).histogram()[255]
        if support * 2 >= count:
            # Keep the interior intact, admit observed foreground only in
            # the predeclared transition band, and ignore disconnected hints.
            nearby = ImageChops.multiply(observed, envelope)
            anchored = ImageChops.multiply(nearby, template)
            for _ in range(band):
                anchored = ImageChops.multiply(anchored.filter(ImageFilter.MaxFilter(3)), nearby)
            contour = ImageChops.lighter(core, anchored)
            registered = authored.copy()
            registered.paste(contour, box[:2])
            return registered, {"status": "contour_registered", "band_px": band,
                                "template_pixels": count, "supported_pixels": support,
                                "changed_pixels": ImageChops.difference(contour, template).histogram()[255]}
    best = (ImageChops.multiply(template, observed).histogram()[255], 0, 0)
    initial = best[0]
    for dy in range(-radius, radius + 1):
        for dx in range(-radius, radius + 1):
            shifted = Image.new("L", template.size)
            shifted.paste(template, (dx, dy))
            overlap = ImageChops.multiply(shifted, observed).histogram()[255]
            distance = abs(dx) + abs(dy)
            if (overlap, -distance) > (best[0], -abs(best[1]) - abs(best[2])):
                best = (overlap, dx, dy)
    overlap, dx, dy = best
    evidence = {"status": "unchanged", "overlap_before": initial, "overlap_after": overlap,
                "template_pixels": count, "shift": [0, 0]}
    if (overlap - initial) * 1000 < gain * count or overlap * 2 < count:
        return authored, evidence
    # Replace only the declared foreground ROI. Keep all other protection.
    shifted = Image.new("L", template.size)
    shifted.paste(template, (dx, dy))
    registered = authored.copy()
    registered.paste(shifted, box[:2])
    evidence.update(status="registered", shift=[dx, dy])
    return registered, evidence

def _foreground_profile(profile, index):
    """Select an explicitly staged foreground calibration for the current frame."""
    selected = profile.get("foreground_registration")
    previous_stop = 0
    for override in profile.get("foreground_registration_windows", []):
        _require(isinstance(override, dict) and set(override) == {"range", "registration"})
        bounds = override["range"]
        _require(isinstance(bounds, list) and len(bounds) == 2
                 and all(type(value) is int for value in bounds) and previous_stop <= bounds[0] < bounds[1])
        previous_stop = bounds[1]
        if bounds[0] <= index < bounds[1]:
            selected = override["registration"]
    return selected

def _layered_surface(frame, reference, surface, foreground, core, feather):
    """Restore a stationary plate, then composite the registered foreground."""
    collar = ImageChops.subtract(surface, surface.filter(ImageFilter.MinFilter(5)))
    samples = ImageChops.subtract(collar, ImageChops.lighter(foreground, core))
    _require(samples.getbbox(), "TEMPORAL_SURFACE_REFERENCE_UNKNOWN")
    source_levels = ImageStat.Stat(reference, samples).median
    target_levels = ImageStat.Stat(frame, samples).median
    channels = []
    for channel, clean, target in zip(reference.split(), source_levels, target_levels):
        offset = round(max(-20, min(20, target - clean)))
        channels.append(channel.point(lambda value: min(255, max(0, value + offset))))
    matched = Image.merge("RGB", channels)
    # Keep the independently measured landmark's color from the clean plate.
    plate = Image.composite(reference, matched, core)
    alpha = surface
    if feather:
        # Feather the stationary surface perimeter before putting the moving
        # foreground back over it. The landmark stays opaque.
        inner = surface
        alpha = Image.new("L", surface.size)
        for distance in range(1, feather + 1):
            inner = inner.filter(ImageFilter.MinFilter(3))
            alpha.paste(round(255 * distance / feather), mask=inner)
        alpha = ImageChops.lighter(core, alpha)
    framed = Image.composite(plate, frame, alpha)
    return Image.composite(frame, framed, foreground)

def _reproject_surface_foreground(frame, reference, box, displacement, threshold):
    """Recover a plate-relative matte and taper a local foreground displacement."""
    source, plate = frame.crop(box), reference.crop(box)
    width, height = source.size
    matte = _threshold(_delta(source, plate), threshold)
    matte = matte.filter(ImageFilter.MaxFilter(3)).filter(ImageFilter.GaussianBlur(0.8))
    mesh = []
    # Anchor both ends and keep the inverse mapping monotonic.
    def mapped(row):
        weight = min(1, row / (displacement + 2), (height - row) / 18)
        return row - displacement * weight
    for y in range(height):
        top, bottom = mapped(y), mapped(y + 1)
        mesh.append(((0, y, width, y + 1), (0, top, 0, bottom, width, bottom, width, top)))
    moved = source.transform(source.size, Image.Transform.MESH, mesh, Image.Resampling.BILINEAR)
    alpha = matte.transform(matte.size, Image.Transform.MESH, mesh, Image.Resampling.BILINEAR)
    patch = Image.composite(moved, plate, alpha)
    edge = Image.new("L", patch.size)
    edge.paste(255, (3, 3, width - 3, height - 3))
    result = frame.copy()
    result.paste(Image.composite(patch, source, edge.filter(ImageFilter.GaussianBlur(1))), box[:2])
    return result

def _prepare(brief, candidate, profile, mask_root, frames, output, *, compose, protection_frames=None):
    count = brief["frames"]
    source_id = file_identity(candidate)
    checks = {name: {"target": obligation["target"], "observations": [],
                    "evidence": "Fixed-view residual measurement with registered reference and protected masks."}
              for name, obligation in brief["checks"].items()}
    registration_reference = _frame(frames, integer(profile["registration_frame"], 0, count - 1))
    registration = _box(profile["registration_roi"], registration_reference.size)
    registration_crop = registration_reference.crop(registration)
    _require(max(ImageStat.Stat(registration_crop).stddev) >= 3, "TEMPORAL_REPAIR_REGISTRATION_UNKNOWN")
    gate = integer(profile["registration_limit"], 1, 32)
    references = _references(brief, profile, frames, mask_root)

    _require(len(profile["protect"]) == count and set(profile["checks"]) == set(brief["checks"]))
    regions = []
    registrations = []
    for index in range(count):
        frame = _frame(frames, index)
        _require(frame.size == registration_reference.size, "TEMPORAL_REPAIR_LAYOUT")
        registered = ImageStat.Stat(_delta(frame.crop(registration), registration_crop)).mean[0] <= gate
        if not registered and compose:
            # Preserve the candidate for evidence collection.
            return {"candidate_sha256": source_id["sha256"], "contract_sha256": digest(brief),
                    "checks": checks}, []
        authored = _mask(mask_root, profile["protect"][index], frame.size)
        # Use the unchanged source when rechecking; a candidate cannot
        # create a new connected component and thereby exempt itself.
        baseline = _frame(protection_frames, index) if protection_frames is not None else frame
        protected = _extend_actor_protection(baseline, authored, profile.get("actor_protection"))
        editable_foreground, fit = _register_foreground(baseline, authored, _foreground_profile(profile, index))
        if fit is not None:
            registrations.append({"frame": index, **fit})
        donor = frame.copy()
        frame_regions = []
        retained_regions = {}
        reprojected = Image.new("L", frame.size)
        for name, obligation in brief["checks"].items():
            start, stop = obligation["range"]
            if not start <= index < stop or not registered:
                continue
            config = profile["checks"][name]
            if config["kind"] == "registered-appearance":
                rules = [rule for rule in profile.get("appearance_checks", ())
                         if rule["id"] == name and rule["frame"] == index]
                _require(len(rules) == 1, "TEMPORAL_REPAIR_APPEARANCE_COVERAGE")
                rule = rules[0]
                reference = _expected_frame(mask_root, rule["reference"], frame.size)
                watch = _mask(mask_root, rule["watch"], frame.size)
                prior_reference = (_expected_frame(mask_root, rule["previous_reference"], frame.size)
                                   if "previous_reference" in rule else None)
                previous = _frame(frames, index - 1) if prior_reference is not None and index else None
                _require(prior_reference is None or previous is not None)
                limit = integer(rule["limit"], 0, 254)
                _require(rule["max_excess"] == obligation["bounds"]["max"])
                core = appearance_residual(frame, reference, watch, limit, previous=previous,
                                           previous_reference=prior_reference)
                pixels = core.histogram()[255]
                checks[name]["observations"].append({"frame": index, "value": pixels})
                if compose and pixels > obligation["bounds"]["max"]:
                    collar = integer(profile.get("repair_collar_px", 3), 1, 24)
                    edit = ImageChops.subtract(core.filter(ImageFilter.MaxFilter(2 * collar + 1)), authored)
                    if edit.getbbox():
                        donor = Image.composite(reference, donor, edit)
                        frame_regions.append((name, obligation["target"], edit))
                continue
            check_protection = protected if config["kind"] == "background-residual" else authored
            core = _core(references[name], frame, config, check_protection)
            pixels = core.histogram()[255]
            checks[name]["observations"].append({"frame": index, "value": pixels})
            if not compose or pixels <= obligation["bounds"]["max"]:
                continue
            collar = integer(profile.get("repair_collar_px", 3), 1, 24)
            edit_protection = editable_foreground if fit is not None else check_protection
            edit = ImageChops.multiply(core.filter(ImageFilter.MaxFilter(2 * collar + 1)), ImageChops.invert(edit_protection))
            if "repair_roi" in config:
                scope = Image.new("L", frame.size)
                scope.paste(255, _box(config["repair_roi"], frame.size))
                edit = ImageChops.multiply(edit, scope)
                core = ImageChops.multiply(core, scope)
                if not edit.getbbox():
                    continue
            if "retained_surface_frames" in config and index in config["retained_surface_frames"]:
                _require(config["kind"] == "background-residual" and "repair_roi" in config)
                edit = scope
                retained_regions[name] = edit_protection
                alpha = ImageChops.lighter(core, core.filter(ImageFilter.GaussianBlur(max(1.2, collar / 2))))
                alpha = ImageChops.multiply(alpha, ImageChops.subtract(edit, edit_protection))
                donor = Image.composite(references[name], donor, alpha)
                frame_regions.append((name, obligation["target"], edit))
                continue
            surface = config.get("repair_surface")
            if "surface_range" in config:
                bounds = config["surface_range"]
                _require(isinstance(bounds, list) and len(bounds) == 2
                         and all(type(value) is int for value in bounds)
                         and start <= bounds[0] < bounds[1] <= stop)
                if not bounds[0] <= index < bounds[1]:
                    surface = None
            if surface is not None:
                # Restrict an expanded landmark patch to its registered surface.
                _require(config["kind"] == "landmark-residual")
                surface_mask = Image.new("L", frame.size)
                surface_mask.paste(255, _box(surface, frame.size))
                _require(not ImageChops.multiply(core, ImageChops.invert(surface_mask)).getbbox())
                edit = ImageChops.multiply(surface_mask, ImageChops.invert(edit_protection))
            if surface is not None and "foreground_displacement" in config:
                displacement = integer(config["foreground_displacement"], 1, 24)
                threshold = integer(config.get("foreground_delta", 18), 1, 254)
                box = _box(surface, frame.size)
                _require(box[2] - box[0] >= 8 and box[3] - box[1] >= 24)
                restored = _reproject_surface_foreground(frame, references[name], box, displacement, threshold)
                # The declared surface carries permission for the local
                # foreground reprojection as well as the visible plate.
                edit = surface_mask
                reprojected = ImageChops.lighter(reprojected, edit)
                donor = Image.composite(restored, donor, surface_mask)
            elif surface is not None and config.get("layered_surface") is True:
                feather = integer(config.get("surface_feather_px", 0), 0, 12)
                restored = _layered_surface(frame, references[name], surface_mask, edit_protection, core, feather)
                donor = Image.composite(restored, donor, surface_mask)
            elif profile.get("gradient_donor") is True:
                # The solver needs unblended surface gradients on both sides
                # of its boundary. Only the separately bound edit can publish.
                context = ImageChops.multiply(edit.filter(ImageFilter.MaxFilter(5)),
                                              ImageChops.invert(check_protection))
                donor = Image.composite(references[name], donor, context)
            else:
                alpha = ImageChops.lighter(core, core.filter(ImageFilter.GaussianBlur(max(1.2, collar / 2))))
                donor = Image.composite(references[name], donor, ImageChops.multiply(alpha, edit))
            frame_regions.append((name, obligation["target"], edit))
        landmark_allowance = Image.new("L", frame.size)
        for name, _, edit in frame_regions:
            if profile["checks"][name]["kind"] == "landmark-residual":
                landmark_allowance = ImageChops.lighter(landmark_allowance, edit)
        if frame_regions:
            protection = ImageChops.lighter(authored, ImageChops.subtract(protected, landmark_allowance))
            if fit is not None:
                protection = editable_foreground
            protection = ImageChops.subtract(protection, reprojected)
            protected_spec = _write_mask(output / "masks", f"{index:06d}-protect.png", protection)
            for name, target, edit in frame_regions:
                retain = retained_regions.get(name)
                retention = {}
                region_protection = protected_spec
                if profile["checks"][name]["kind"] == "registered-appearance":
                    region_protection = _write_mask(output / "masks", f"{index:06d}-{name}-protect.png", authored)
                if retain is not None:
                    retention["retain"] = _write_mask(output / "masks", f"{index:06d}-{name}-retain.png", retain)
                    region_protection = _write_mask(output / "masks", f"{index:06d}-{name}-protect.png",
                                                    ImageChops.subtract(protection, retain))
                regions.append({"frame": index, "check": name, "target": target, **retention,
                                "edit": _write_mask(output / "masks", f"{index:06d}-{name}-edit.png", edit),
                                "protect": region_protection})
        if compose:
            donor.save(output / "donor-frames" / f"{index:06d}.png")
    if registrations:
        publish(output / ("foreground-registration.json" if compose else "foreground-recheck.json"),
                {"source": source_id, "frames": registrations})
    return {"candidate_sha256": source_id["sha256"], "contract_sha256": digest(brief), "checks": checks}, regions


def temporal_repair(brief, profile, mask_root, source, directory):
    """Build and recheck a patch using only co-timed content from one candidate."""
    count = integer(brief.get("frames"), 1, 240)
    rate = profile["clock"]
    fps = Fraction(integer(rate["num"], 1, 120000), integer(rate["den"], 1, 10000))
    ffmpeg, ffprobe = ensure_media_tools_on_path()
    _require(ffmpeg and ffprobe, "MASKED_REPAIR_TOOLS")
    source, directory = Path(source).absolute(), Path(directory).absolute()
    mask_root = Path(mask_root)
    deadline = time.monotonic() + 120
    base = [ffmpeg, "-nostdin", "-v", "error", "-protocol_whitelist", "file"]
    directory.mkdir()

    def decode(path, target):
        timestamps, clock = _probe(path, ffprobe, deadline)
        _require(len(timestamps) == count and all(abs(tick * clock - index / fps) <= clock / 2
                 for index, (tick, _) in enumerate(timestamps)), "MASKED_REPAIR_CLOCK")
        target.mkdir()
        _tool([*base, "-i", str(path), "-map", "0:v:0", "-fps_mode", "passthrough",
               "-pix_fmt", "rgb24", "-start_number", "0", str(target / "%06d.png")], deadline)

    source_identity = file_identity(source)
    frames = directory / "input-frames"
    decode(source, frames)
    _require(file_identity(source) == source_identity, "MASKED_REPAIR_INPUT_CHANGED")
    (directory / "masks").mkdir()
    (directory / "donor-frames").mkdir()
    report, regions = _prepare(brief, source, profile, mask_root, frames, directory, compose=True)
    _require(file_identity(source) == source_identity, "MASKED_REPAIR_INPUT_CHANGED")
    publish(directory / "before-review.json", report)
    capability = {"replace-region": "interval"}
    before = guide_window(brief, file_identity(source)["sha256"], report, capability)
    if before["action"] != "repair":
        return {"before": before, "result": "review_required" if before["action"] != "accept" else "no_repair_needed"}

    donor = directory / "self-donor.mkv"
    _tool([*base, "-framerate", str(fps), "-start_number", "0", "-i",
           str(directory / "donor-frames" / "%06d.png"), "-an", "-c:v", "ffv1",
           "-pix_fmt", "bgr0", str(donor)], deadline)
    output = directory / "repaired.mkv"
    spec = {"candidate_sha256": report["candidate_sha256"], "contract_sha256": digest(brief),
            "donor_sha256": file_identity(donor)["sha256"], "resolution": list(_frame(frames, 0).size),
            "clock": rate, "max_mask_percent": profile["max_mask_percent"], "regions": regions}
    if "part_checks" in profile:
        spec["part_checks"] = []
        for index, item in enumerate(profile["part_checks"]):
            rule = dict(item)
            for field in ("allowed", "watch"):
                entry = item[field]
                _mask(mask_root, entry, tuple(spec["resolution"]))
                name = f"part-{index}-{field}.png"
                shutil.copyfile(mask_root / entry["file"], directory / "masks" / name)
                rule[field] = {"file": name, "sha256": entry["sha256"]}
            spec["part_checks"].append(rule)
    if "seam_policy" in profile:
        spec["seam_policy"] = profile["seam_policy"]
    if "seam_reference" in profile:
        contours = profile["seam_reference"]
        _require(isinstance(contours, list) and len(contours) == count)
        spec["seam_reference"] = []
        for index, item in enumerate(contours):
            _expected_frame(mask_root, item, tuple(spec["resolution"]))
            name = f"expected-{index:06d}.png"
            shutil.copyfile(mask_root / item["file"], directory / "masks" / name)
            _require(file_identity(directory / "masks" / name)["sha256"] == item["sha256"],
                     "MASKED_REPAIR_INPUT_CHANGED")
            if profile.get("registered_surface_contours") is True:
                # The contour evidence comes from a separately registered clean
                # plane and the untouched source, independent of the repair trials.
                expected = _expected_frame(directory / "masks", {"file": name, "sha256": item["sha256"]},
                                           tuple(spec["resolution"]))
                original = _frame(frames, index)
                authored = _mask(mask_root, profile["protect"][index], original.size)
                foreground, _ = _register_foreground(original, authored, _foreground_profile(profile, index))
                for config in profile["checks"].values():
                    if config.get("layered_surface") is not True or "surface_range" not in config:
                        continue
                    start, stop = config["surface_range"]
                    if not start <= index < stop:
                        continue
                    plate = _frame(frames, config["reference_frame"])
                    region = Image.new("L", original.size)
                    region.paste(255, _box(config["repair_surface"], original.size))
                    # Avoid introducing a contour at the registration boundary.
                    alpha = region.filter(ImageFilter.MinFilter(7)).filter(ImageFilter.GaussianBlur(1.5))
                    alpha = ImageChops.multiply(ImageChops.multiply(alpha, region), ImageChops.invert(foreground))
                    expected = Image.composite(plate, expected, alpha)
                expected.save(directory / "masks" / name)
            spec["seam_reference"].append({"file": name, "sha256": file_identity(directory / "masks" / name)["sha256"]})
    for name, fields in (("appearance_checks", ("watch", "reference", "previous_reference")),
                         ("layer_checks", ("watch", "visible", "occluded", "verified_mask", "verified_reference"))):
        if name not in profile:
            continue
        rules = profile[name]
        _require(isinstance(rules, list))
        spec[name] = []
        for index, rule in enumerate(rules):
            _require(isinstance(rule, dict))
            staged_rule = dict(rule)
            for field in fields:
                if field not in rule:
                    continue
                binding = rule[field]
                size = tuple(spec["resolution"])
                if field in ("watch", "visible", "occluded", "verified_mask"):
                    _mask(mask_root, binding, size)
                else:
                    _expected_frame(mask_root, binding, size)
                filename = f"{name}-{index:04d}-{field}.png"
                target = directory / "masks" / filename
                shutil.copyfile(mask_root / binding["file"], target)
                _require(file_identity(target)["sha256"] == binding["sha256"], "MASKED_REPAIR_INPUT_CHANGED")
                staged_rule[field] = {**binding, "file": filename}
            if name == "layer_checks" and "trajectory" in rule:
                track = rule["trajectory"]
                _require(isinstance(track, dict) and {"mask", "reference"} <= set(track))
                staged_track = dict(track)
                for field in ("mask", "reference"):
                    binding = track[field]
                    size = tuple(spec["resolution"])
                    validate = _mask if field == "mask" else _expected_frame
                    validate(mask_root, binding, size)
                    filename = f"{name}-{index:04d}-trajectory-{field}.png"
                    target = directory / "masks" / filename
                    shutil.copyfile(mask_root / binding["file"], target)
                    _require(file_identity(target)["sha256"] == binding["sha256"], "MASKED_REPAIR_INPUT_CHANGED")
                    staged_track[field] = {**binding, "file": filename}
                staged_rule["trajectory"] = staged_track
            spec[name].append(staged_rule)
    publish(directory / "repair-specification.json", spec)
    guard = _visual_guard(brief, profile, mask_root, frames) if "seam_policy" in profile else None
    receipt = repair_video(brief, report, spec, directory / "masks", source, donor, output,
                           visual_guard=guard)
    publish(directory / "masked-repair-receipt.json", receipt)
    deadline = time.monotonic() + 120
    after_frames = directory / "output-frames"
    decode(output, after_frames)
    after_report, _ = _prepare(brief, output, profile, mask_root, after_frames, directory, compose=False, protection_frames=frames)
    after = guide_window(brief, file_identity(output)["sha256"], after_report, capability)
    publish(directory / "after-review.json", after_report)
    result = seal({"schema_version": "fsf_temporal_repair_v1", "before": before, "after": after,
                   "result": "scoped_checks_pass" if after["action"] == "accept" and receipt["seam_status"] != "fail"
                   and receipt.get("part_status") != "fail" and receipt.get("appearance_status") != "fail"
                   else "defects_remaining", "seam_status": receipt["seam_status"],
                   "profile_sha256": digest(profile), "uses_external_donor": False,
                   "scope": "fixed_view_residual_and_landmark_only", "output": file_identity(output),
                   **({"appearance_status": receipt["appearance_status"]} if "appearance_status" in receipt else {})},
                  "receipt_digest")
    registration = directory / "foreground-registration.json"
    if registration.exists():
        result["foreground_registration_sha256"] = file_identity(registration)["sha256"]
        result = seal(result, "receipt_digest")
    publish(directory / "temporal-repair-receipt.json", result)
    return result
