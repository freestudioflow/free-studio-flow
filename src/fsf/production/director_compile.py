"""Semantic director compilation for trusted, metre-scale Blender stages."""
import math

from fsf.production.contracts import ProductionError, digest, key, seal

ACTIONS = {"MOVE", "LOOK_AT", "HANDOFF", "OBSERVE"}
CAMERAS = {"STATIC_LOCK", "TRACKING_FOLLOW", "DOLLY_IN"}
FRAME_RANGES = {"wide": 5.8, "medium": 4.4}


def require(condition, code):
    if not condition:
        raise ProductionError(code)


def fields(record, names):
    require(isinstance(record, dict) and set(record) == set(names.split()), "DIRECTOR_FIELDS")


def vector(point):
    require(isinstance(point, list) and len(point) == 3 and all(
        type(x) in (int, float) and math.isfinite(x) for x in point), "DIRECTOR_POINT")
    return point


def span(value, count):
    require(isinstance(value, list) and len(value) == 2 and all(type(x) is int for x in value),
            "DIRECTOR_RANGE")
    start, end = value
    require(0 <= start < end <= count, "DIRECTOR_RANGE")
    return start, end


def interpolate(a, b, t):
    return [x + (y - x) * t for x, y in zip(a, b)]


def compile_director(stage, intent):
    fields(stage, "schema_version frames fps anchors subjects obligations")
    require(stage["schema_version"] == "director_stage_v1", "DIRECTOR_STAGE")
    count, fps = stage["frames"], stage["fps"]
    require(type(count) is int and 1 <= count <= 14400 and fps == 24, "DIRECTOR_CLOCK")
    for anchor in stage["anchors"].values():
        vector(anchor)
    subjects = stage["subjects"]
    for name, subject in subjects.items():
        key(name)
        fields(subject, "start actions walk_min walk_max sensor grip")
        require(subject["start"] in stage["anchors"] and set(subject["actions"]) <= ACTIONS,
                "DIRECTOR_CAPABILITY_GAP")
        for limit in (subject["walk_min"], subject["walk_max"]):
            require(type(limit) in (int, float) and math.isfinite(limit) and limit >= 0, "DIRECTOR_SPEED_PROFILE")
        require(subject["walk_min"] <= subject["walk_max"], "DIRECTOR_SPEED_PROFILE")
        for marker in (subject["sensor"], subject["grip"]):
            if marker is not None:
                vector(marker)
    fields(intent, "stage_digest actions camera")
    require(intent["stage_digest"] == digest(stage), "DIRECTOR_STAGE_CHANGED")
    required = stage["obligations"]
    rows = {}
    for row in intent["actions"]:
        fields(row, "id kind subject target range aim" if "aim" in row else "id kind subject target range")
        if "aim" in row:
            require(row["kind"] == "LOOK_AT" and row["aim"] in stage["anchors"], "DIRECTOR_TARGET")
        identifier = key(row["id"])
        require(identifier in required and identifier not in rows, "DIRECTOR_OBLIGATION_SET")
        expected = required[identifier]
        fields(expected, "kind subject target range")
        require(all(row[k] == v for k, v in expected.items()), "DIRECTOR_OBLIGATION_CHANGED")
        rows[identifier] = row
    require(rows.keys() == required.keys(), "DIRECTOR_OBLIGATION_SET")
    starts = {sid: stage["anchors"][sub["start"]] for sid, sub in subjects.items()}
    frames = [{"frame": f, "positions": dict(starts), "checks": []} for f in range(count)]
    findings = []
    last_move = {sid: 0 for sid in subjects}
    action_spans = {}
    walk_metrics = {}
    for row in sorted(rows.values(), key=lambda row: row["range"]):
        sid, target, kind = row["subject"], row["target"], row["kind"]
        start, end = span(row["range"], count)
        identifier = row["id"]
        require(sid in subjects and kind in subjects[sid]["actions"], "DIRECTOR_CAPABILITY_GAP")
        action_spans[identifier] = [start, end]
        if kind == "MOVE":
            require(target in stage["anchors"], "DIRECTOR_TARGET")
            require(start >= last_move[sid] and end - start > 1, "DIRECTOR_MOVE_OVERLAP")
            origin, destination = starts[sid], stage["anchors"][target]
            seconds = (end - start - 1) / fps
            speed = math.dist(origin, destination) / seconds
            profile = subjects[sid]
            walk_metrics[identifier] = dict(metres=math.dist(origin, destination), seconds=seconds,
                                            mean_m_s=speed, min_m_s=profile["walk_min"],
                                            max_m_s=profile["walk_max"])
            if not profile["walk_min"] <= speed <= profile["walk_max"]:
                findings.append(dict(code="DIRECTOR_WALK_SPEED", action=identifier, range=[start, end],
                    metres=math.dist(origin, destination), seconds=seconds, mean_m_s=speed,
                    min_m_s=profile["walk_min"], max_m_s=profile["walk_max"]))
            for frame in frames[start:]:
                t = min(1.0, (frame["frame"] - start) / (end - start - 1))
                # Cubic endpoints meet adjacent holds with zero velocity.
                frame["positions"][sid] = interpolate(origin, destination, t*t*(3-2*t))
            starts[sid] = destination
            last_move[sid] = end
        else:
            require(target in (subjects if kind == "HANDOFF" else stage["anchors"]), "DIRECTOR_TARGET")
            if kind == "HANDOFF":
                require(sid != target and subjects[sid]["grip"] is not None
                        and subjects[target]["grip"] is not None, "DIRECTOR_CAPABILITY_GAP")
            if kind == "LOOK_AT":
                require(subjects[sid]["sensor"] is not None, "DIRECTOR_CAPABILITY_GAP")
            for frame in frames[start:end]:
                check = {k: row[k] for k in ("id", "kind", "subject", "target")}
                if kind == "LOOK_AT":
                    check["aim"] = row.get("aim", target)
                frame["checks"].append(check)

    cursor = 0
    for camera in intent["camera"]:
        fields(camera, "primitive subject framing range")
        start, end = span(camera["range"], count)
        require(start == cursor, "DIRECTOR_CAMERA_COVERAGE")
        primitive = camera["primitive"]
        require(primitive in CAMERAS and camera["framing"] in FRAME_RANGES, "DIRECTOR_CAPABILITY_GAP")
        target = camera["subject"]
        require(target in subjects or target in stage["anchors"], "DIRECTOR_TARGET")
        cursor = end
        distance = FRAME_RANGES[camera["framing"]]
        for frame in frames[start:end]:
            anchor = frames[start] if primitive == "STATIC_LOCK" else frame
            base = anchor["positions"].get(target, stage["anchors"].get(target))
            focus = [base[0], base[1], base[2] + (.95 if target in subjects else 0)]
            zoom = 0
            if primitive == "DOLLY_IN":
                t = (frame["frame"] - start) / max(1, end-start-1)
                zoom = .5 * math.sin(math.pi*t)**2
            frame["focus"] = focus
            frame["eye"] = [focus[0] - .45, focus[1] - distance + zoom, focus[2] + 1.45]
    require(cursor == count, "DIRECTOR_CAMERA_COVERAGE")
    discontinuities = [b["frame"] for a, b in zip(frames, frames[1:]) if math.dist(a["eye"], b["eye"]) * fps > 3]
    if discontinuities:
        findings.append(dict(code="DIRECTOR_CAMERA_DISCONTINUITY", frames=discontinuities))
    return seal(dict(stage_digest=digest(stage), intent_digest=digest(intent), fps=fps,
        frames=frames, action_spans=action_spans, findings=findings, walking=walk_metrics, anchors=stage["anchors"],
        subject_markers={sid: {k: sub[k] for k in ("sensor", "grip")} for sid, sub in subjects.items()}),
        "compile_digest")
