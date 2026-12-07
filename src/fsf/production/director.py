"""Compile bounded, target-relative camera intentions into a continuous take."""
import argparse
import json
import math
from pathlib import Path

from fsf.production.contracts import digest, seal

PRIMITIVES = {"TRACKING_FOLLOW", "DOLLY_IN", "ORBIT_LEFT", "OVER_THE_SHOULDER", "HOLD"}
FPS = 24


def smooth(t):
    t = max(0, min(1, t))
    return t * t * (3 - 2 * t)


def point(keys, time):
    for (start, before), (end, after) in zip(keys, keys[1:]):
        if time <= end:
            p = smooth((time - start) / (end - start))
            return [a + p * (b - a) for a, b in zip(before, after)]
    return list(keys[-1][1])


def occluded(eye, focus, low, high):
    """Ray/box test that leaves the subject surface itself outside the blocker test."""
    enter, leave = 0.0, 0.90
    for origin, target, lo, hi in zip(eye, focus, low, high):
        delta = target - origin
        if abs(delta) < 1e-9:
            if not lo <= origin <= hi:
                return False
            continue
        first, last = sorted(((lo-origin)/delta, (hi-origin)/delta))
        enter, leave = max(enter, first), min(leave, last)
        if enter > leave:
            return False
    return True


def compile_take(world, plan):
    frames = []
    ranges = {}
    defects = {}
    cursor = 0
    for beat in plan:
        if set(beat) != {"id", "range", "intent", "target", "framing"}:
            raise ValueError("CAMERA_INTENT_FIELDS")
        name, (start, end) = beat["id"], beat["range"]
        if name in ranges or start != cursor or not start < end <= world["frames"]:
            raise ValueError("CAMERA_COVERAGE")
        if beat["intent"] not in PRIMITIVES or beat["target"] not in world["targets"]:
            raise ValueError("CAMERA_INTENT_UNSUPPORTED")
        if beat["framing"] not in {"wide", "medium", "detail"}:
            raise ValueError("CAMERA_FRAMING_UNSUPPORTED")
        ranges[name] = [start, end]
        cursor = end
        for frame in range(start, end):
            time = frame / FPS
            target = point(world["targets"][beat["target"]], time)
            base = point(world["targets"][world["continuity_target"]], time)
            weight = math.sin(math.pi * (frame - start) / (end - start - 1)) ** 2 if end-start>1 else 0
            focus = [a + (b-a)*weight for a, b in zip(base, target)]
            distance = {"wide": 6.6, "medium": 4.8, "detail": 0.38}[beat["framing"]]
            side, rise = {"TRACKING_FOLLOW": (-1.1, .3), "DOLLY_IN": (-.25, .15),
                          "ORBIT_LEFT": (-2, .35), "OVER_THE_SHOULDER": (-1.25, .55),
                          "HOLD": (0, .2)}[beat["intent"]]
            if beat["intent"] == "DOLLY_IN":
                distance -= .35
            eye = [focus[0] - .7 + side * weight, focus[1] - (6 + (distance-6)*weight),
                   2.52 + rise * weight]
            error = None
            if math.dist(eye, focus) < 2.0:
                error = "CAMERA_TOO_CLOSE"
            for low, high in world["obstacles"]:
                nearest = [min(hi, max(lo, x)) for x, lo, hi in zip(eye, low, high)]
                if math.dist(eye, nearest) < .15:
                    error = "CAMERA_CLEARANCE"
            if not error and any(occluded(eye, focus, low, high) for low, high in world["obstacles"]):
                error = "CAMERA_LINE_OF_SIGHT"
            if not error and eye[1] >= world.get("axis_y", 0):
                error = "CAMERA_AXIS_CROSSING"
            if error:
                defects.setdefault(name, {}).setdefault(error, []).append(frame)
            frames.append({"frame": frame, "eye": eye, "focus": focus, "beat": name})
    if cursor != world["frames"]:
        raise ValueError("CAMERA_COVERAGE")
    return seal({"clock": [FPS, 1], "world_digest": digest(world), "plan_digest": digest(plan),
                 "ranges": ranges,"defects": defects,"frames": frames}, "take_digest")


def repair(world, plan, original, patch):
    if patch["expect"] != original["take_digest"] or original != compile_take(world, plan):
        raise ValueError("CAMERA_CAS_CONFLICT")
    changed = patch["beat"]
    if changed not in original["defects"]:
        raise ValueError("CAMERA_REPAIR_SCOPE")
    replacement = [dict(row, **patch["changes"]) if row["id"] == changed else row for row in plan]
    result = compile_take(world, replacement)
    start, end = original["ranges"][changed]
    if result["ranges"] != original["ranges"] or changed in result["defects"]:
        raise ValueError("CAMERA_REPAIR_FAILED")
    before, after = original["frames"], result["frames"]
    if before[:start] != after[:start] or before[end:] != after[end:]:
        raise ValueError("CAMERA_REPAIR_SPILLOVER")
    return replacement, result


def main(argv=None):
    parser = argparse.ArgumentParser(prog="fsf direct")
    parser.add_argument("world", type=Path)
    parser.add_argument("plan", type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--patch", type=Path)
    args = parser.parse_args(argv)
    world = json.loads(args.world.read_bytes())
    plan = json.loads(args.plan.read_bytes())
    take = compile_take(world, plan)
    if args.patch:
        _, take = repair(world, plan, take, json.loads(args.patch.read_bytes()))
    with args.out.open("x", encoding="utf-8") as stream:
        json.dump(take, stream, ensure_ascii=False)
    return 2 if take["defects"] else 0
