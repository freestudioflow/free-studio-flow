"""Validate frame-aligned visibility and depth controls before dispatch."""

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from fsf.production.contracts import ProductionError, digest
from fsf.production.control import file_identity


@dataclass(frozen=True)
class VisibilityProfile:
    size: tuple[int, int]
    fps: int
    ids: Mapping[str, int]
    equipment_id: int
    depth_unit: str

    @classmethod
    def decode(cls, row):
        profile = cls(tuple(row["size"]), row["fps"], dict(row["ids"]),
                      row["equipment_id"], row["depth_unit"])
        codes = list(profile.ids.values()) + [profile.equipment_id]
        if (len(profile.size) != 2 or any(type(v) is not int or v < 1 for v in profile.size)
                or type(profile.fps) is not int or profile.fps < 1
                or not profile.ids or any(not isinstance(name, str) or not name for name in profile.ids)
                or any(type(code) is not int or not 1 <= code <= 255 for code in codes)
                or len(set(codes)) != len(codes) or profile.depth_unit != "m_ray_distance"):
            raise ProductionError("VISIBILITY_PROFILE_INVALID")
        return profile


def verify_visibility_controls(parts, *, frame_count):
    """Return a sealed index for contiguous, matching control exports."""
    import json
    from PIL import Image
    try:
        import numpy as np
    except ImportError as exc:
        raise ProductionError("VISIBILITY_BUFFER_RUNTIME_UNAVAILABLE") from exc

    next_frame = 0
    profile = None
    evidence = []
    for path in parts:
        root = Path(path)
        try:
            manifest = json.loads((root / "manifest.json").read_bytes())
            current = VisibilityProfile.decode(manifest)
            start, stop = manifest["range"]
            if (type(start) is not int or type(stop) is not int or start != next_frame
                    or not start < stop <= frame_count or (profile is not None and current != profile)):
                raise ProductionError("VISIBILITY_CONTROL_RANGE")
            profile = current
            for frame in range(start, stop):
                stem = root / f"{frame:06d}"
                buffer = stem.with_suffix(".npz")
                plate = stem.with_suffix(".png")
                buffer_identity = file_identity(buffer)
                plate_identity = file_identity(plate)
                with Image.open(plate) as image:
                    image.verify()
                with np.load(buffer, allow_pickle=False) as archive:
                    ids, depth = archive["ids"], archive["depth"]
                    if (ids.shape != current.size[::-1] or depth.shape != ids.shape
                            or ids.dtype.kind != "u" or depth.dtype.kind != "f"
                            or np.any(ids > 255) or np.any(np.isnan(depth))
                            or np.any(~np.isfinite(depth[ids != 0]))
                            or np.any(depth[ids != 0] <= 0)):
                        raise ProductionError("VISIBILITY_BUFFER_INVALID")
                if buffer_identity != file_identity(buffer) or plate_identity != file_identity(plate):
                    raise ProductionError("VISIBILITY_CONTROL_CHANGED")
                evidence.append({"frame": frame, "buffer": buffer_identity, "plate": plate_identity})
            next_frame = stop
        except (OSError, TypeError, ValueError, KeyError) as exc:
            raise ProductionError("VISIBILITY_CONTROL_UNREADABLE") from exc
    if next_frame != frame_count or profile is None:
        raise ProductionError("VISIBILITY_CONTROL_INCOMPLETE")
    return {"frames": frame_count, "fps": profile.fps, "size": list(profile.size),
            "ids": dict(profile.ids), "depth_unit": profile.depth_unit,
            "control_digest": digest(evidence)}


def assess_cast_blocking(control, detections, subject_ids, *, minimum_visible_fraction=.12,
                         minimum_mask_coverage=.55):
    """Compare measured detection boxes with the visible portion of actor masks."""
    import numpy as np

    with np.load(control, allow_pickle=False) as buffer:
        ids, depth = buffer["ids"], buffer["depth"]
    height, width = ids.shape
    defects = []
    for identity, code in subject_ids.items():
        mask = ids == code
        hits = np.count_nonzero(mask)
        y, x = np.where(mask)
        if not hits:
            continue
        if not np.isfinite(depth[mask]).all():
            raise ProductionError("VISIBILITY_BUFFER_INVALID")
        box_area = (x.max() - x.min() + 1) * (y.max() - y.min() + 1)
        if hits / (width * height) < .002 or hits / box_area < minimum_visible_fraction:
            continue
        matches = [item["box"] for item in detections if item["identity"] == identity]
        if len(matches) != 1:
            defects.append({"identity": identity, "code": "CAST_BLOCKING_UNMEASURED"})
            continue
        left, top, right, bottom = matches[0]
        covered = np.count_nonzero(mask[max(0, int(top * height)):min(height, int(np.ceil(bottom * height))),
                                         max(0, int(left * width)):min(width, int(np.ceil(right * width)))])
        if covered / hits < minimum_mask_coverage:
            defects.append({"identity": identity, "code": "CAST_BLOCKING_MISMATCH"})
    return defects


def blocking_evidence_requests(rows, defects, *, max_anchor_distance=12):
    """Request same-media evidence for unmeasured expected actors only."""
    requests = []
    for defect in defects:
        if defect["code"] != "CAST_BLOCKING_UNMEASURED":
            continue
        frame, identity = defect["frame"], defect["identity"]
        if not 0 <= frame < len(rows):
            raise ProductionError("CAST_REPAIR_FRAME_INVALID")
        anchors = []
        for direction in (-1, 1):
            for distance in range(1, max_anchor_distance + 1):
                index = frame + direction * distance
                if not 0 <= index < len(rows):
                    break
                row = rows[index]
                if not row["defects"] and any(actor["identity"] == identity and not actor.get("association")
                                               for actor in row["subjects"]):
                    anchors.append(index)
                    break
        requests.append({**defect, "route": "collect_identity_evidence", "anchor_frames": anchors})
    return requests


def measure_visible_actor_pixels(video, controls, plates, subject_ids, requests):
    """Measure the delivered pixels at each missing actor's authored visible mask."""
    import cv2 as cv
    import numpy as np
    from PIL import Image

    by_frame = {}
    for request in requests:
        by_frame.setdefault(request["frame"], []).append(request["identity"])
    if not by_frame:
        return []
    results = []
    capture = cv.VideoCapture(str(video))
    try:
        for index in range(max(by_frame) + 1):
            if not capture.grab():
                raise ProductionError("CAST_REPAIR_SOURCE_TRUNCATED")
            if index not in by_frame:
                continue
            ok, frame = capture.retrieve()
            if not ok:
                raise ProductionError("CAST_REPAIR_SOURCE_TRUNCATED")
            height, width = frame.shape[:2]
            with np.load(controls[index], allow_pickle=False) as archive:
                labels = cv.resize(archive["ids"], (width, height), interpolation=cv.INTER_NEAREST)
            with Image.open(plates[index]) as plate:
                expected = np.asarray(plate.convert("RGB").resize((width, height), Image.Resampling.BILINEAR))
            changed = np.any(cv.cvtColor(frame, cv.COLOR_BGR2RGB) != expected, axis=2)
            for identity in by_frame[index]:
                visible = labels == subject_ids[identity]
                pixels = int(visible.sum())
                different = int((visible & changed).sum())
                status = "clean_plate_only" if pixels and not different else "unknown"
                results.append({"frame": index, "identity": identity, "visible_pixels": pixels,
                                "different_pixels": different, "status": status})
    finally:
        capture.release()
    return results


def classify_cast_repair(rows, controls, subject_ids):
    """Separate missing identity evidence from measured blocking conflicts."""
    import numpy as np

    result = []
    for row in rows:
        frame = row["frame"]
        failures = row.get("actor_layer_defects", ())
        if not failures or not 0 <= frame < len(controls):
            continue
        with np.load(controls[frame], allow_pickle=False) as buffer:
            labels = buffer["ids"]
        pixels = {name: np.where(labels == code) for name, code in subject_ids.items()}
        for failure in failures:
            identity = failure["identity"]
            if identity not in pixels:
                raise ProductionError("CAST_REPAIR_IDENTITY_UNKNOWN")
            y, x = pixels[identity]
            neighbors = []
            if y.size:
                pad = max(1, round((y.max() - y.min() + 1) * .15))
                for name, (other_y, other_x) in pixels.items():
                    near = ((other_x >= x.min() - pad) & (other_x <= x.max() + pad)
                            & (other_y >= y.min() - pad) & (other_y <= y.max() + pad))
                    if near.any():
                        neighbors.append(name)
            code = failure["code"]
            route = ("collect_identity_evidence"
                     if code in {"CAST_LAYER_IDENTITY_UNMEASURED", "CAST_BLOCKING_UNMEASURED"}
                     else "repair_visible_layers")
            anchors = []
            for direction in (-1, 1):
                for position in range(frame + direction,
                                      max(-1, frame - 13) if direction < 0 else min(len(rows), frame + 13),
                                      direction):
                    anchor = rows[position]
                    if (not anchor["defects"] and not anchor.get("actor_layer_defects")
                            and any(item["identity"] == identity and not item.get("association")
                                    for item in anchor["subjects"])):
                        anchors.append(position)
                        break
            result.append({"frame": frame, "identity": identity, "code": code, "route": route,
                           "visible_control_pixels": int(y.size), "anchor_frames": anchors,
                           "active_layers": neighbors})
    return result


def required_blocking_frames(policy, *, frame_count):
    """Use hard endpoint alignment for continuous takes with flexible interior blocking."""
    if type(frame_count) is not int or frame_count < 1:
        raise ProductionError("VISIBILITY_CONTROL_RANGE")
    if policy["pixel_overlap_required"]:
        return range(frame_count)
    return {0, frame_count - 1}
