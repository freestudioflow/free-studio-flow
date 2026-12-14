"""Measure motion and colored indicators in decoded footage."""

from collections.abc import Mapping
from math import isfinite


def adjacent_frame_evidence(video, *, max_mean_delta):
    import cv2 as cv

    if not isfinite(max_mean_delta) or not 0 < max_mean_delta <= 255:
        raise ValueError("invalid adjacent-frame threshold")
    capture = cv.VideoCapture(str(video))
    previous = None
    differences = []
    try:
        while (decoded := capture.read())[0]:
            current = cv.resize(decoded[1], (320, 180), interpolation=cv.INTER_AREA)
            if previous is not None:
                differences.append(float(cv.absdiff(previous, current).mean()))
            previous = current
    finally:
        capture.release()
    if not differences:
        raise ValueError("insufficient decoded frames")
    return {"frames": len(differences) + 1, "max_mean_delta": max(differences),
            "threshold": max_mean_delta, "suspect_frames": [
                {"frame": i, "mean_delta": value} for i, value in enumerate(differences, 1)
                if value > max_mean_delta]}


def measure_tracked_indicator(video, profile: Mapping):
    """Track a rigid panel and measure its indicator in panel-relative coordinates."""
    import cv2 as cv
    import numpy as np

    capture = cv.VideoCapture(str(video))
    try:
        ok, frame = capture.read()
        if not ok:
            raise ValueError("indicator video is unreadable")
        h, w = frame.shape[:2]
        x0, y0, x1, y1 = [round(value * size) for value, size in zip(
            profile["panel"], (w, h, w, h), strict=True)]
        if not 0 <= x0 < x1 <= w or not 0 <= y0 < y1 <= h:
            raise ValueError("invalid panel bounds")
        gray = cv.cvtColor(frame, cv.COLOR_BGR2GRAY)
        template = gray[y0:y1, x0:x1]
        ph, pw = template.shape
        u0, v0, u1, v1 = [round(value * size) for value, size in zip(
            profile["indicator"], (pw, ph, pw, ph), strict=True)]
        if not 0 <= u0 < u1 <= pw or not 0 <= v0 < v1 <= ph:
            raise ValueError("invalid indicator bounds")
        channel = profile["axis"]
        if channel not in ("x", "y"):
            raise ValueError("invalid indicator axis")
        records = []
        while ok:
            gray = cv.cvtColor(frame, cv.COLOR_BGR2GRAY)
            _, confidence, _, (x, y) = cv.minMaxLoc(cv.matchTemplate(gray, template, cv.TM_CCOEFF_NORMED))
            position = None
            if confidence >= profile["minimum_panel_match"]:
                hsv = cv.cvtColor(frame[y+v0:y+v1, x+u0:x+u1], cv.COLOR_BGR2HSV)
                mask = cv.inRange(hsv, np.asarray(profile["hsv_min"]), np.asarray(profile["hsv_max"]))
                ys, xs = np.nonzero(mask)
                if len(xs) >= profile["minimum_indicator_pixels"]:
                    position = float(np.median(xs if channel == "x" else ys))
            records.append({"frame": len(records), "panel_match": confidence, "position_px": position})
            ok, frame = capture.read()
    finally:
        capture.release()
    return records


def verify_staged_indicators(video, events, plates, *, start, prior_spans=()):
    """Check visible, moving equipment against the unmodified authored pixels."""
    import cv2 as cv
    import numpy as np
    from PIL import Image

    frames = {}
    spans = sorted([*prior_spans, (start, video, plates)], key=lambda span: span[0])
    for name, event in events.items():
        for row in event["frames"]:
            if row["visible"] and any(first <= row["frame"] < first + len(images)
                                      for first, _, images in spans):
                frames.setdefault(row["frame"], []).append((name, row))
    checked = {name: [] for name in events}
    mismatches = {name: [] for name in events}
    # Prefer the already delivered frames when a render window carries a
    # co-timed continuation frame. An absolute frame is evidence only once.
    seen = set()
    for span_start, span_video, span_plates in spans:
        capture = cv.VideoCapture(str(span_video))
        try:
            for index, plate in enumerate(span_plates):
                frame = span_start + index
                ok, decoded = capture.read()
                if not ok:
                    raise ValueError("candidate video is truncated")
                if frame not in frames or frame in seen:
                    continue
                seen.add(frame)
                h, w = decoded.shape[:2]
                with Image.open(plate) as image:
                    expected = np.asarray(image.convert("RGB").resize((w, h), Image.Resampling.BILINEAR))
                rgb = cv.cvtColor(decoded, cv.COLOR_BGR2RGB)
                for name, row in frames[frame]:
                    x0, y0, x1, y1 = [round(a * b) for a, b in zip(row["box"], (w, h, w, h), strict=True)]
                    if not (0 <= x0 < x1 <= w and 0 <= y0 < y1 <= h):
                        continue
                    if not np.array_equal(rgb[y0:y1, x0:x1], expected[y0:y1, x0:x1]):
                        mismatches[name].append(frame)
                        continue
                    checked[name].append(row)
        finally:
            capture.release()
    out = {}
    for name, rows in checked.items():
        event = events[name]
        axis = np.asarray(event["destination"]) - np.asarray(event["expect"])
        length = float(np.linalg.norm(axis))
        from math import isfinite

        if not isfinite(length) or length <= 0:
            continue
        progress = [(np.asarray(row["position"]) - event["expect"]) @ axis / length for row in rows]
        minimum = event["minimum_frames"]
        motion = float(progress[-1] - progress[0]) if progress else 0.
        ordered = all(b + 1e-5 >= a for a, b in zip(progress, progress[1:]))
        out[name] = {"frames": [row["frame"] for row in rows], "changed_frames": mismatches[name],
                     "minimum_frames": minimum, "travel_m": motion, "ordered": ordered,
                     "status": "pass" if len(rows) >= minimum and motion > .01 and ordered else "unknown"}
    return out
