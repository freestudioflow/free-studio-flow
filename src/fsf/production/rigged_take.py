"""Acceptance of independently measured rig, contact and depth evidence."""

from math import dist, isfinite
from pathlib import Path

from fsf.production.contracts import ProductionError, digest
from fsf.production.control import file_identity


def measure_occlusion(actor_depth, scene_depth, visible_mask, *, depth_tolerance_m):
    """Compare a rendered actor matte against isolated and full-scene depth.

    Depth passes share a camera and ray-distance units. Positive infinity is
    the background sentinel. The mask contains hard pixel ownership.
    """
    import numpy as np

    actor = np.asarray(actor_depth)
    scene = np.asarray(scene_depth)
    visible = np.asarray(visible_mask)
    if (actor.ndim != 2 or actor.shape != scene.shape or actor.shape != visible.shape
            or actor.dtype.kind != "f" or scene.dtype.kind != "f" or visible.dtype.kind != "b"
            or not isfinite(depth_tolerance_m) or depth_tolerance_m < 0
            or np.isnan(actor).any() or np.isnan(scene).any()
            or (actor <= 0).any() or (scene <= 0).any()):
        raise ProductionError("RIGGED_DEPTH_INVALID")
    occupied = np.isfinite(actor)
    # A surface slightly behind the winning surface is still occluded.
    # Apply the numeric margin to matching a claimed hit, never to promoting
    # a rear surface to a second owner.
    missing = occupied & (actor <= scene) & ~visible
    false_hit = visible & (~occupied | (actor > scene + depth_tolerance_m))
    impossible = occupied & (actor < scene - depth_tolerance_m)
    return {"occlusion_pixels_checked": int(np.count_nonzero(occupied)),
            "occlusion_mismatches": int(np.count_nonzero(missing | false_hit | impossible))}


def measure_rendered_occlusion(path, *, roles, depth_tolerance_m):
    """Bind numeric occlusion evidence to the actual renderer's pixel buffers.

    A renderer exports shared scene ray depth and one isolated depth and hard
    ownership matte per role. No count asserted by the renderer is accepted.
    """
    import numpy as np

    path = Path(path)
    before = file_identity(path)
    try:
        with np.load(path, allow_pickle=False) as data:
            scene = data["scene_depth"]
            measured = {
                role: measure_occlusion(data[f"{role}_depth"], scene, data[f"{role}_visible"],
                                        depth_tolerance_m=depth_tolerance_m)
                for role in roles
            }
            ownership = sum(data[f"{role}_visible"].astype(np.uint16) for role in roles)
    except (OSError, TypeError, KeyError, ValueError) as exc:
        if isinstance(exc, ProductionError):
            raise
        raise ProductionError("RIGGED_OCCLUSION_UNREADABLE") from exc
    if before != file_identity(path):
        raise ProductionError("RIGGED_OCCLUSION_CHANGED")
    return {
        "buffer": before,
        "roles": measured,
        "occlusion_pixels_checked": sum(m["occlusion_pixels_checked"] for m in measured.values()),
        "occlusion_mismatches": (sum(m["occlusion_mismatches"] for m in measured.values())
                                 + int(np.count_nonzero(ownership > 1))),
    }


def verify_rigged_windows(brief, windows):
    """Verify all frames, including shared boundary samples.

    The brief pins asset identities and support obligations before rendering.
    Evidence must come from evaluated geometry and rendered depth passes.
    Each window after the first includes its predecessor's last frame.
    """
    stop = brief["frames"]
    assets = brief["assets"]
    support = brief["support"]
    tolerance = brief["contact_tolerance_m"]
    slip = brief["support_frame_displacement_m"]
    if (type(stop) is not int or stop < 1 or not assets
            or any(not isfinite(x) or x < 0 for x in (tolerance, slip))):
        raise ProductionError("RIGGED_BRIEF_INVALID")
    next_frame = 0
    previous = None
    previous_image = None
    planted = {}
    receipts = []
    brief_digest = digest(brief)

    def measure(sample):
        evidence = measure_rendered_occlusion(
            sample["occlusion_buffer"], roles=assets, depth_tolerance_m=brief["depth_tolerance_m"])
        if evidence["occlusion_pixels_checked"] < 1 or evidence["occlusion_mismatches"] != 0:
            raise ProductionError("RIGGED_OCCLUSION_UNVERIFIED")
        payload = {key: value for key, value in sample.items()
                   if key not in {"occlusion_buffer", "beauty_frame"}}
        payload["occlusion"] = evidence
        return (digest(payload), evidence["occlusion_pixels_checked"],
                file_identity(sample["beauty_frame"]))

    for window in windows:
        first, end = window["range"]
        samples = window["samples"]
        if (first != next_frame or not first < end <= stop
                or len(samples) != end - first + bool(first)):
            raise ProductionError("RIGGED_WINDOW_RANGE")
        if first and measure(samples[0])[0] != previous:
            raise ProductionError("RIGGED_BOUNDARY_CHANGED")
        boundary_error = None
        if first:
            boundary_error = _boundary_rgb_error(
                previous_image, samples[0]["beauty_frame"], samples[0]["occlusion_buffer"],
                roles=assets, bottom_up=brief.get("buffer_bottom_up", False))
            if boundary_error > brief["boundary_rgb_p99"]:
                raise ProductionError("RIGGED_BOUNDARY_APPEARANCE_CHANGED")
        measured_samples = []
        for frame, sample in zip(range(first, end), samples[bool(first):], strict=True):
            if sample["frame"] != frame or sample["assets"] != assets:
                raise ProductionError("RIGGED_IDENTITY_CHANGED")
            measured_samples.append(measure(sample))
            required = support[str(frame)]
            current = {}
            for anchor in required:
                contact = sample["contacts"].get(anchor)
                if contact is None:
                    raise ProductionError("RIGGED_CONTACT_MISSING")
                position = contact["relative_position_m"]
                distance = contact["signed_distance_m"]
                if (contact["surface"] != required[anchor] or len(position) != 3
                        or not all(isfinite(x) for x in position)
                        or not isfinite(distance) or abs(distance) > tolerance):
                    raise ProductionError("RIGGED_CONTACT_INVALID")
                if anchor in planted and planted[anchor][0] == contact["surface"]:
                    if dist(position, planted[anchor][1]) > slip:
                        raise ProductionError("RIGGED_SUPPORT_SLIP")
                current[anchor] = (contact["surface"], position)
            planted = current
            previous = measured_samples[-1][0]
            previous_image = sample["beauty_frame"]
        receipts.append({"range": [first, end], "brief_digest": brief_digest,
                         "measurement_digest": digest(measured_samples),
                         "occlusion_pixels_checked": sum(item[1] for item in measured_samples),
                         "boundary_rgb_p99": boundary_error,
                         "end_sample_digest": previous})
        next_frame = end
    if next_frame != stop:
        raise ProductionError("RIGGED_TAKE_INCOMPLETE")
    return receipts


def _boundary_rgb_error(previous, current, buffer, *, roles, bottom_up):
    """Worst of the full-frame and per-visible-role RGB p99 errors."""
    import numpy as np
    from PIL import Image

    try:
        with Image.open(previous) as left, Image.open(current) as right:
            if left.size != right.size:
                raise ProductionError("RIGGED_BOUNDARY_APPEARANCE_CHANGED")
            a = np.asarray(left.convert("RGB"), dtype=np.int16)
            b = np.asarray(right.convert("RGB"), dtype=np.int16)
        delta = np.abs(a - b)
        error = float(np.quantile(delta, .99))
        with np.load(buffer, allow_pickle=False) as data:
            for role in roles:
                mask = data[f"{role}_visible"]
                if mask.shape != delta.shape[:2]:
                    raise ProductionError("RIGGED_BOUNDARY_APPEARANCE_CHANGED")
                if mask.any():
                    error = max(error, float(np.quantile(delta[mask[::-1] if bottom_up else mask], .99)))
    except (OSError, KeyError) as exc:
        raise ProductionError("RIGGED_BOUNDARY_APPEARANCE_UNREADABLE") from exc
    return error / 255.


def verify_actuated_contact(brief, evidence_path):
    """Verify a sampled fingertip trajectory and device travel in world units."""
    import json

    path = Path(evidence_path)
    identity = file_identity(path)
    with path.open(encoding="utf-8-sig") as stream:
        evidence = json.load(stream)
    if identity != file_identity(path):
        raise ProductionError("RIGGED_CONTACT_CHANGED")
    start, stop = brief["contact_range"]
    count = brief["frames"]
    release = brief["release_frame"]
    tolerance = brief["tolerance_m"]
    travel = brief["minimum_travel_m"]
    if (type(count) is not int or not 0 <= start < stop <= release < count
            or any(not isfinite(x) or x <= 0 for x in (tolerance, travel))
            or len(evidence["rows"]) != count):
        raise ProductionError("RIGGED_CONTACT_BRIEF_INVALID")
    measured = []
    for index, row in enumerate(evidence["rows"]):
        displacement = row["device_travel_m"]
        if row["frame"] != index or not isfinite(displacement) or displacement < -tolerance:
            raise ProductionError("RIGGED_CONTACT_SAMPLE_INVALID")
        tip, surface = row["tip_point_m"], row["surface_point_m"]
        if len(surface) != 3 or not all(isfinite(x) for x in surface):
            raise ProductionError("RIGGED_CONTACT_SAMPLE_INVALID")
        if tip is not None and (len(tip) != 3 or not all(isfinite(x) for x in tip)):
            raise ProductionError("RIGGED_CONTACT_SAMPLE_INVALID")
        if start <= index < stop:
            if tip is None or dist(tip, surface) > tolerance or tip[2] < surface[2] - tolerance:
                raise ProductionError("RIGGED_FINGERTIP_CONTACT_INVALID")
        elif displacement > tolerance:
            raise ProductionError("RIGGED_UNAUTHORISED_ACTUATION")
        if index == release and (tip is None or tip[2] - surface[2] <= tolerance):
            raise ProductionError("RIGGED_CONTACT_RELEASE_INVALID")
        measured.append({"frame": index, "gap_m": dist(tip, surface) if tip is not None else None,
                         "device_travel_m": displacement})
    peak = max(measured[i]["device_travel_m"] for i in range(start, stop))
    if peak + tolerance < travel or measured[release]["device_travel_m"] > tolerance:
        raise ProductionError("RIGGED_ACTUATION_TRAVEL_INVALID")
    return {"brief_sha256": digest(brief), "evidence": identity, "scope": "evaluated_geometry",
            "peak_travel_m": peak, "frames": measured}


def projected_attachment_pixels(feature_mask, parent_mask):
    """Count neighboring pixels belonging to an independently measured parent."""
    from PIL import ImageChops, ImageFilter

    if feature_mask.mode != "L" or parent_mask.mode != "L" or feature_mask.size != parent_mask.size:
        raise ProductionError("RIGGED_CONTACT_PROJECTION_INVALID")
    margin = ImageChops.subtract(feature_mask.filter(ImageFilter.MaxFilter(3)), feature_mask)
    return ImageChops.multiply(margin, parent_mask).histogram()[255]

def verify_projected_contact(brief, evidence_path, frames):
    """Bind each verified contact sample to pixels of its evaluated render."""
    from PIL import Image, ImageChops

    geometry = verify_actuated_contact(brief, evidence_path)
    start, stop = brief["contact_range"]
    if [item["frame"] for item in frames] != list(range(start, stop)):
        raise ProductionError("RIGGED_CONTACT_PROJECTION_RANGE")
    observations = []
    for item in frames:
        paths = [Path(item[key]) for key in ("decoded_frame", "render_frame", "visible_mask")]
        identities = [file_identity(path) for path in paths]
        if identities[1:] != [item["render_identity"], item["mask_identity"]]:
            raise ProductionError("RIGGED_CONTACT_PROJECTION_CHANGED")
        with Image.open(paths[0]) as decoded, Image.open(paths[1]) as render, Image.open(paths[2]) as mask:
            if decoded.size != render.size or decoded.size != mask.size or mask.mode != "L":
                raise ProductionError("RIGGED_CONTACT_PROJECTION_INVALID")
            histogram = mask.histogram()
            if sum(histogram[1:255]) or histogram[255] < 1:
                raise ProductionError("RIGGED_CONTACT_NOT_VISIBLE")
            attachment = None
            if "parent_mask" in item:
                parent = Path(item["parent_mask"])
                expected = item["parent_identity"]
                if file_identity(parent) != expected:
                    raise ProductionError("RIGGED_CONTACT_PROJECTION_CHANGED")
                with Image.open(parent) as parent_mask:
                    attachment = projected_attachment_pixels(mask, parent_mask)
                if file_identity(parent) != expected:
                    raise ProductionError("RIGGED_CONTACT_PROJECTION_CHANGED")
                if not attachment:
                    raise ProductionError("RIGGED_CONTACT_PROJECTION_DETACHED")
            difference = ImageChops.difference(decoded.convert("RGB"), render.convert("RGB"))
            if any(ImageChops.multiply(channel, mask).getbbox() for channel in difference.split()):
                raise ProductionError("RIGGED_CONTACT_PROJECTION_MISMATCH")
        if identities != [file_identity(path) for path in paths]:
            raise ProductionError("RIGGED_CONTACT_PROJECTION_CHANGED")
        observations.append({"frame": item["frame"], "pixels": histogram[255], "decoded": identities[0],
                             "render": identities[1], "mask": identities[2],
                             **({"parent": expected, "attachment_pixels": attachment} if attachment is not None else {})})
    return {"geometry": geometry, "projected_frames": observations}
