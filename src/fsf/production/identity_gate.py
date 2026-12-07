"""Reconcile measured cast evidence with the visibility obligations of a window."""

from dataclasses import dataclass
from copy import deepcopy
from math import isfinite
from typing import Literal


def bridge_confirmed_cast_intervals(rows, *, max_gap_frames, minimum_similarity, minimum_iou=.7):
    """Recover short confidence drops using a unique, continuously detected roster.

    Only identity uncertainty is eligible. A missing detection, extra person,
    duplicate, competing identity, abrupt box movement or absent anchor rejects
    the entire interval. Every accepted inference names its measured anchors.
    """
    index = 0
    while index < len(rows):
        if rows[index]["defects"] != ["CAST_IDENTITY_UNCERTAIN"]:
            index += 1
            continue
        start = index
        while index < len(rows) and rows[index]["defects"] == ["CAST_IDENTITY_UNCERTAIN"]:
            index += 1
        stop = index
        if start < 2 or stop + 1 >= len(rows) or stop - start > max_gap_frames:
            continue
        def measured(row):
            return not row["defects"] and all(item["identity"] is not None and not item.get("association")
                                              for item in row["subjects"])

        left = [position for position in range(max(0, start - 3), start) if measured(rows[position])][-2:]
        right = [position for position in range(stop, min(len(rows), stop + 3)) if measured(rows[position])][:2]
        if len(left) != 2 or len(right) != 2:
            continue
        bounds = [rows[position] for position in left + right]
        chain = rows[left[0]:right[-1] + 1]
        if any(row["defects"] not in ([], ["CAST_IDENTITY_UNCERTAIN"]) for row in chain):
            continue
        if any(right["frame"] != left["frame"] + 1 for left, right in zip(chain, chain[1:])):
            continue
        roster = {item["identity"] for item in bounds[0]["subjects"]}
        if not roster or None in roster:
            continue
        associated = []
        for row in chain:
            actors = {}
            for item in row["subjects"]:
                name = item["identity"]
                if name is None:
                    confidence = item.get("similarity")
                    if (type(confidence) not in (int, float) or not isfinite(confidence)
                            or confidence < minimum_similarity):
                        break
                    name = item.get("closest")
                if name not in roster or name in actors:
                    break
                actors[name] = item
            else:
                if actors.keys() == roster:
                    associated.append(actors)
                    continue
            break
        if len(associated) != len(chain):
            continue
        if any(
            _box_iou(a[name]["box"], b[name]["box"]) < minimum_iou
            or any(_box_iou(a[name]["box"], b[other]["box"]) >= minimum_iou
                   for other in roster - {name})
            for a, b in zip(associated, associated[1:]) for name in roster
        ):
            continue
        support = [row["frame"] for row in bounds]
        for row, actors in zip(rows[start:stop], associated[start-left[0]:stop-left[0]], strict=True):
            for name, item in actors.items():
                if item["identity"] is None:
                    item.update(identity=name, association="two_sided_cast_interval",
                                support_frames=support)
            row["defects"] = []


def _box_iou(a, b):
    if (len(a) != 4 or len(b) != 4
            or any(type(v) not in (int, float) or not isfinite(v) for v in (*a, *b))):
        return 0
    area_a = (a[2] - a[0]) * (a[3] - a[1])
    area_b = (b[2] - b[0]) * (b[3] - b[1])
    if not (a[0] < a[2] and a[1] < a[3] and b[0] < b[2] and b[1] < b[3]):
        return 0
    inter = max(0, min(a[2], b[2]) - max(a[0], b[0])) * max(0, min(a[3], b[3]) - max(a[1], b[1]))
    return inter / (area_a + area_b - inter)


def reconcile_cast_observations(primary, alternate, *, minimum_similarity=.575, minimum_iou=.7):
    """Reconcile detector-specific confidence gaps on the same decoded pixels."""
    if len(primary) != len(alternate):
        raise ValueError("detectors did not cover the same frames")
    rows = deepcopy(primary)
    diagnosis = []
    for row, peer in zip(rows, alternate, strict=True):
        if row["frame"] != peer["frame"]:
            raise ValueError("detector frame alignment changed")
        if row["defects"] or peer["defects"]:
            diagnosis.append({
                "frame": row["frame"],
                "primary": list(row["defects"]),
                "alternate": list(peer["defects"]),
                "resolved_identities": [],
            })
        if ((set(row["defects"]) | set(peer["defects"])) - {"CAST_IDENTITY_UNCERTAIN"}
                or len(row["subjects"]) != len(peer["subjects"])):
            # Any excess or duplicate report must remain visible to the gate.
            row["defects"] = sorted(set(row["defects"]) | set(peer["defects"])
                                    | ({"CAST_INVENTORY_DISAGREEMENT"}
                                       if len(row["subjects"]) != len(peer["subjects"]) else set()))
            continue
        resolved = {}
        for index, subject in enumerate(row["subjects"]):
            matches = [p for p in peer["subjects"]
                       if _box_iou(subject["box"], p["box"]) >= minimum_iou]
            if len(matches) != 1:
                continue
            other = matches[0]
            if sum(_box_iou(candidate["box"], other["box"]) >= minimum_iou
                   for candidate in row["subjects"]) != 1:
                continue
            if subject["identity"] is not None:
                if other["identity"] not in (None, subject["identity"]):
                    row["defects"].append("CAST_EVIDENCE_CONFLICT")
                continue
            score = subject.get("similarity")
            if (other["identity"] is not None and subject.get("closest") == other["identity"]
                    and type(score) in (int, float) and minimum_similarity <= score <= 1):
                resolved[index] = other["identity"]
        proposed = [resolved.get(index, subject["identity"]) for index, subject in enumerate(row["subjects"])]
        known = [identity for identity in proposed if identity is not None]
        if len(known) != len(set(known)):
            row["defects"].append("CAST_EVIDENCE_CONFLICT")
        if "CAST_EVIDENCE_CONFLICT" in row["defects"]:
            continue
        for index, identity in resolved.items():
            row["subjects"][index].update(identity=identity, association="alternate_detector_agreement")
        if resolved:
            diagnosis[-1]["resolved_identities"] = list(resolved.values())
        if None not in proposed and "CAST_IDENTITY_UNCERTAIN" in row["defects"]:
            row["defects"].remove("CAST_IDENTITY_UNCERTAIN")
    return rows, diagnosis


def route_cast_evidence(primary, alternate, *, minimum_iou=.6):
    """Separate missing identity evidence from measured defects before repair."""
    if len(primary) != len(alternate):
        raise ValueError("detectors did not cover the same frames")
    result = {"identity_review": [], "inventory_review": [], "measured_defects": []}
    for row, peer in zip(primary, alternate, strict=True):
        if row["frame"] != peer["frame"]:
            raise ValueError("detector frame alignment changed")
        codes = set(row["defects"]) | set(peer["defects"])
        if not codes:
            continue
        actors, others = row["subjects"], peer["subjects"]
        matches = [[i for i, other in enumerate(others)
                    if _box_iou(actor["box"], other["box"]) >= minimum_iou]
                   for actor in actors]
        if (not actors or len(actors) != len(others) or any(len(group) != 1 for group in matches)
                or len({group[0] for group in matches}) != len(others)):
            route = "inventory_review"
        elif (set(row["defects"]) & set(peer["defects"])) - {"CAST_IDENTITY_UNCERTAIN"}:
            route = "measured_defects"
        else:
            route = "identity_review"
        result[route].append(row["frame"])
    return result


def cast_review_intervals(evidence, *, batch_frames=6):
    """Batch unresolved inventory and identity observations for regional review."""
    if type(batch_frames) is not int or batch_frames < 1:
        raise ValueError("invalid review batch size")
    intervals = []
    for frame in sorted(set(evidence["inventory_review"]) | set(evidence["identity_review"])):
        if intervals and intervals[-1][1] == frame and frame - intervals[-1][0] < batch_frames:
            intervals[-1] = (intervals[-1][0], frame + 1)
        else:
            intervals.append((frame, frame + 1))
    return intervals


def bind_cast_layer_failures(rows, failures):
    """Make placement defects visible to the same ranking and repair path as tracking."""
    for failure in failures:
        frame = failure["frame"]
        if type(frame) is not int or not 0 <= frame < len(rows) or rows[frame]["frame"] != frame:
            raise ValueError("cast-layer failure is out of time")
        row = rows[frame]
        if failure["code"] not in row["defects"]:
            row["defects"].append(failure["code"])
        row.setdefault("actor_layer_defects", []).append(failure)


def reuse_identical_frame_evidence(video, rows, sources):
    """Reuse complete measured observations only for byte-identical decoded frames."""
    import cv2 as cv
    import numpy as np

    capture = cv.VideoCapture(str(video))
    readers = [(cv.VideoCapture(str(path)), observations) for path, observations in sources]
    reused = []
    try:
        for row in rows:
            ok, frame = capture.read()
            if not ok:
                raise ValueError("candidate ended before cast evidence")
            index = row["frame"]
            replaced = False
            for reader, observations in readers:
                valid, baseline = reader.read()
                if not valid or index >= len(observations) or observations[index]["frame"] != index:
                    raise ValueError("source ended before cast evidence")
                if not np.array_equal(frame, baseline):
                    continue
                old = observations[index]
                # Keep the full prior record, including defects on identical pixels.
                if not replaced:
                    row.clear()
                    row.update(deepcopy(old), frame_evidence_source="identical_decoded_frame")
                    reused.append(index)
                    replaced = True
    finally:
        capture.release()
        for reader, _ in readers:
            reader.release()
    return reused


def corroborate_composited_cast(rows, primary, alternate, actor_layers, *, min_iou=.6):
    """Carry measured source identity only through a uniquely measured output layer."""
    resolved = []
    for row, left, right, layers in zip(rows, primary, alternate, actor_layers, strict=True):
        if row["defects"] != ["CAST_IDENTITY_UNCERTAIN"] or not layers:
            continue
        if any(source["frame"] != row["frame"] for source in (left, right)):
            raise ValueError("actor layer evidence is out of order")
        if any(set(source["defects"]) - {"CAST_IDENTITY_UNCERTAIN"} or
               len(source["subjects"]) != len(layers) for source in (left, right, row)):
            continue
        assignments = []
        for source in (left, right, row):
            by_identity = {}
            for subject in source["subjects"]:
                matches = [identity for identity, box in layers.items()
                           if _box_iou(subject["box"], box) >= min_iou]
                if len(matches) != 1 or subject["identity"] not in (None, matches[0]):
                    break
                identity, = matches
                by_identity[identity] = subject
            if by_identity.keys() != layers.keys():
                break
            assignments.append(by_identity)
        if len(assignments) != 3:
            continue
        for identity, subject in assignments[-1].items():
            if subject["identity"] is None:
                subject.update(identity=identity, association="verified_actor_layer")
        row["defects"] = []
        resolved.append({"frame": row["frame"], "identities": sorted(layers)})
    return resolved


@dataclass(frozen=True)
class CastObligation:
    identity: str
    visibility: Literal["visible", "partial", "hidden", "offscreen"]
    must_reveal: bool = False


@dataclass(frozen=True)
class CastDetection:
    track: str
    identity: str | None


@dataclass(frozen=True)
class CastFrame:
    expected: tuple[CastObligation, ...]
    detections: tuple[CastDetection, ...]


def verify_cast(frames, *, reassess=None):
    """Return actionable defects for a dense sequence of measured cast frames.

    Reassessment independently scans the candidate pixels at the requested
    frame. It returns a complete inventory, including unexplained detections.
    Its track identifiers must use the same association as the primary scan.
    """
    frames = tuple(frames)
    if not frames:
        raise ValueError("cast evidence is empty")
    observations = []
    anchors = {}
    defects = []
    for index, frame in enumerate(frames):
        expected = {item.identity: item for item in frame.expected}
        if len(expected) != len(frame.expected):
            raise ValueError("duplicate cast obligation")
        detections = frame.detections
        _validate_frame(expected, detections)
        required = {
            name for name, item in expected.items()
            if item.visibility == "visible" or item.must_reveal
        }
        primary = {item.identity for item in detections}
        if reassess is not None and (required - primary or None in primary):
            extra = tuple(reassess(index))
            _validate_frame(expected, extra)
            tracks = {item.track: item for item in detections}
            for item in extra:
                original = tracks.get(item.track)
                if original is None or original.identity is None:
                    tracks[item.track] = item
                elif item.identity is not None and original.identity != item.identity:
                    defects.append(_defect(index, "CAST_EVIDENCE_CONFLICT", original.identity))
            detections = tuple(tracks.values())
        for item in detections:
            if item.identity is not None:
                anchors.setdefault(item.track, set()).add(item.identity)
        observations.append((expected, detections))

    for index, (expected, detections) in enumerate(observations):
        identities = []
        for detection in detections:
            identity = detection.identity
            claims = anchors.get(detection.track, set())
            if len(claims) > 1:
                defects.append(_defect(index, "CAST_TRACK_IDENTITY_CHANGED", identity))
            elif identity is None:
                possible = next(iter(claims), None)
                obligation = expected.get(possible)
                if obligation and obligation.visibility == "partial" and not obligation.must_reveal:
                    left = _adjacent_anchor(observations, index, -1, detection.track, possible)
                    right = _adjacent_anchor(observations, index, 1, detection.track, possible)
                    if left and right:
                        identity = possible
                if identity is None:
                    defects.append(_defect(index, "CAST_IDENTITY_UNCERTAIN", possible))
            if identity is not None:
                obligation = expected.get(identity)
                if obligation is None or obligation.visibility in {"hidden", "offscreen"}:
                    defects.append(_defect(index, "CAST_UNEXPECTED_PERSON", identity))
                if identity in identities:
                    defects.append(_defect(index, "CAST_DUPLICATE_TRACKS", identity))
                identities.append(identity)
        for name, obligation in expected.items():
            if name in identities:
                continue
            if obligation.visibility == "visible" or obligation.must_reveal:
                defects.append(_defect(index, "CAST_REQUIRED_IDENTITY_MISSING", name))
            elif obligation.visibility == "partial":
                candidates = [track for track, claims in anchors.items() if claims == {name}]
                if not any(
                    _adjacent_anchor(observations, index, -1, track, name, allow_absent=True)
                    and _adjacent_anchor(observations, index, 1, track, name, allow_absent=True)
                    for track in candidates
                ):
                    defects.append(_defect(index, "CAST_OCCLUSION_UNRESOLVED", name))
    return defects


def _defect(frame, code, identity):
    return {"frame": frame, "code": code, "identity": identity}


def _validate_frame(expected, detections):
    if any(item.visibility not in {"visible", "partial", "hidden", "offscreen"}
           or (item.must_reveal and item.visibility in {"hidden", "offscreen"})
           for item in expected.values()):
        raise ValueError("invalid cast visibility obligation")
    tracks = [item.track for item in detections]
    if any(not track for track in tracks) or len(set(tracks)) != len(tracks):
        raise ValueError("invalid cast track identifiers")


def _adjacent_anchor(observations, index, direction, track, identity, *, allow_absent=False):
    for frame in range(index + direction, len(observations) if direction > 0 else -1, direction):
        expected, detections = observations[frame]
        item = next((item for item in detections if item.track == track), None)
        if item is None and not allow_absent:
            return False
        if item is not None and item.identity is not None:
            return item.identity == identity
        obligation = expected.get(identity)
        if not obligation or obligation.visibility != "partial" or obligation.must_reveal:
            return False
    return False


class CastWindowVerifier:
    """Adapt independent pixel detectors to the video sequence verifier interface."""

    def __init__(self, obligations, scan, *, scan_regions=None):
        self.obligations = obligations
        self.scan = scan
        self.scan_regions = scan_regions

    def __call__(self, images, segment):
        expectations = self.obligations(segment)
        detections = self.scan(images, segment)
        frames = tuple(CastFrame(tuple(expected), tuple(found))
                       for expected, found in zip(expectations, detections, strict=True))
        if len(frames) != len(images):
            raise ValueError("cast evidence must cover every candidate frame")

        def reassess(index):
            return self.scan_regions(images[index], segment, index)

        return verify_cast(frames, reassess=reassess if self.scan_regions is not None else None)
