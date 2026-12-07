"""Blender subprocess worker for the director milestone."""
import json
import math
import sys
from pathlib import Path

import bpy
from mathutils import Vector
from bpy_extras.object_utils import world_to_camera_view


def report(item, reason, frame, **details):
    return dict(action=item["id"], code=reason, frame=frame, **details)


def root(sid):
    return bpy.data.objects[f"subject.{sid}"]


def marker(sid, name):
    return bpy.data.objects[f"{name}.{sid}"]


def target(anchor):
    return bpy.data.objects[f"anchor.{anchor}"]


def place(frame, scene):
    for sid, position in frame["positions"].items():
        actor = root(sid)
        actor.location = position
        forward_axis = actor.get("director_forward_axis")
        if forward_axis:
            actor.rotation_euler.z = frame["headings"].get(sid, 0)
        stride = frame.get("strides", {}).get(sid, 0)
        for number in range(4):
            limb = bpy.data.objects.get(f"leg.{sid}.{number}")
            if limb:
                hinge = "x" if forward_axis == "+Y" else "y"
                setattr(limb.rotation_euler, hinge, stride * (1 if number % 2 == 0 else -1))
    scene.camera.location = frame["eye"]
    scene.camera.rotation_euler = (Vector(frame["focus"]) - scene.camera.location).to_track_quat("-Z", "Y").to_euler()
    bpy.context.view_layer.update()
    for item in frame["checks"]:
        if item["kind"] == "LOOK_AT":
            sensor = marker(item["subject"], "sensor")
            aim = target(item["aim"]).matrix_world.translation - sensor.matrix_world.translation
            sensor.rotation_mode = "QUATERNION"
            world_rotation = aim.to_track_quat("Y", "Z")
            sensor.rotation_quaternion = sensor.parent.matrix_world.to_quaternion().inverted() @ world_rotation
    bpy.context.view_layer.update()


def first_hit(scene, origin, direction, distance):
    graph = bpy.context.evaluated_depsgraph_get()
    hit, _, _, _, obj, _ = scene.ray_cast(graph, origin, direction, distance=distance)
    return obj.original if hit else None


def measure(scene, frames):
    findings = []
    measured = {}
    for index, frame in enumerate(frames):
        place(frame, scene)
        for sid, direction in frame["travel"].items():
            actor = root(sid)
            axis = actor.get("director_forward_axis")
            if axis not in ("+X", "+Y"):
                findings.append(dict(code="DIRECTOR_HEADING_UNKNOWN", subject=sid, frame=index))
                continue
            forward = actor.matrix_world.to_quaternion() @ Vector((1, 0, 0) if axis == "+X" else (0, 1, 0))
            error = math.degrees(forward.angle(Vector(direction)))
            metric = measured.setdefault("locomotion:" + sid, dict(kind="TRAVEL_HEADING",
                                         sampled_frames=0, max_angle_deg=0))
            metric["sampled_frames"] += 1
            metric["max_angle_deg"] = max(metric["max_angle_deg"], error)
            if error > 15:
                findings.append(dict(code="DIRECTOR_HEADING_MISMATCH", subject=sid, frame=index, angle_deg=error))
        for item in frame["checks"]:
            name, kind, sid = item["id"], item["kind"], item["subject"]
            metric = measured.setdefault(name, {"kind": kind, "sampled_frames": 0, "subframes": 0})
            metric["sampled_frames"] += 1
            if kind == "HANDOFF":
                a = marker(sid, "grip").matrix_world.translation.copy()
                b = marker(item["target"], "grip").matrix_world.translation.copy()
                distance = (a - b).length
                if index + 1 < len(frames) and item in frames[index+1]["checks"]:
                    next_frame = frames[index+1]
                    next_a = a + Vector(next_frame["positions"][sid]) - Vector(frame["positions"][sid])
                    other = item["target"]
                    next_b = b + Vector(next_frame["positions"][other]) - Vector(frame["positions"][other])
                    distance = max(distance, *((a.lerp(next_a, t/5) - b.lerp(next_b, t/5)).length
                                               for t in range(1, 5)))
                    metric["subframes"] += 4
                metric["max_grip_distance_m"] = max(metric.get("max_grip_distance_m", 0), distance)
                if distance > .02:
                    findings.append(report(item, "DIRECTOR_CONTACT_MISSED", index, distance_m=distance))
            elif kind == "LOOK_AT":
                sensor = marker(sid, "sensor")
                origin = sensor.matrix_world.translation
                aim = (sensor.matrix_world.to_quaternion() @ Vector((0, 1, 0))).normalized()
                surface = target(item["target"])
                desired = surface.matrix_world.translation - origin
                if desired.length < 1e-6:
                    findings.append(report(item, "DIRECTOR_GAZE_UNKNOWN", index))
                    continue
                angle = math.degrees(aim.angle(desired))
                hit = first_hit(scene, origin, aim, desired.length + .5)
                metric["max_angle_deg"] = max(metric.get("max_angle_deg", 0), angle)
                metric["first_hits_on_target"] = metric.get("first_hits_on_target", 0) + int(hit == surface)
                if angle > 15 or hit != surface:
                    findings.append(report(item, "DIRECTOR_GAZE_MISSED", index, angle_deg=angle,
                                           first_hit=hit.name if hit else None))
            elif kind == "OBSERVE":
                surface = target(item["target"])
                origin = scene.camera.matrix_world.translation
                delta = surface.matrix_world.translation - origin
                point = world_to_camera_view(scene, scene.camera, surface.matrix_world.translation)
                visible = (point.z > 0 and .05 <= point.x <= .95 and .05 <= point.y <= .95
                           and first_hit(scene, origin, delta.normalized(), delta.length + .5) == surface)
                metric["visible_frames"] = metric.get("visible_frames", 0) + int(visible)
                if not visible:
                    findings.append(report(item, "DIRECTOR_TARGET_NOT_VISIBLE", index))
    return findings, measured


def assign_strides(frames, fps):
    travelled = {}
    previous = {}
    for index, frame in enumerate(frames):
        stride = {}
        headings = {}
        travel = {}
        for sid, point in frame["positions"].items():
            prior = previous.get(sid, point)
            delta = math.dist(point, prior)
            travelled[sid] = travelled.get(sid, 0.0) + delta
            stride[sid] = min(1.0, delta * fps) * .48 * math.sin(travelled[sid] * math.tau / .72)
            previous[sid] = point
            if delta > 1e-8:
                dx, dy = point[0] - prior[0], point[1] - prior[1]
                axis = root(sid).get("director_forward_axis")
                travel[sid] = (dx, dy, 0)
                base = math.pi/2 if axis == "+Y" else 0
                headings[sid] = math.remainder(math.atan2(dy, dx) - base, math.tau)
            else:
                # Turn in place at the edges of travel; return to the authored resting pose.
                nearby = []
                for offset in range(1, 9):
                    for other in (index + offset, index - offset):
                        if 0 < other < len(frames):
                            a, b = frames[other-1]["positions"][sid], frames[other]["positions"][sid]
                            if math.dist(a, b) > 1e-8:
                                nearby.append((offset, a, b))
                    if nearby:
                        break
                if nearby:
                    distance, a, b = nearby[0]
                    axis = root(sid).get("director_forward_axis")
                    base = math.pi/2 if axis == "+Y" else 0
                    turn = math.remainder(math.atan2(b[1]-a[1], b[0]-a[0]) - base, math.tau)
                    headings[sid] = turn * (9 - distance) / 9
        frame["strides"] = stride
        frame["headings"] = headings
        frame["travel"] = travel


def handoff_transactions(frames, findings, prop):
    events = {}
    for frame in frames:
        for item in frame["checks"]:
            if item["kind"] == "HANDOFF":
                events[item["id"]] = (frame["frame"], item)
    initial = prop.get("owner") if prop else None
    owner = initial
    transitions = []
    for frame, item in sorted(events.values(), key=lambda row: row[0]):
        if owner != item["subject"]:
            findings.append(report(item, "DIRECTOR_OWNER_MISMATCH", frame))
        if findings:
            return {"initial": initial, "final": initial, "committed": []}
        next_owner = item["target"]
        transitions.append(dict(action=item["id"], frame=frame, previous=owner, owner=next_owner))
        owner = next_owner
    return dict(initial=initial, final=owner, committed=transitions)


def render(scene, frames, output, ownership):
    directory = output / "frames"
    directory.mkdir()
    scene.render.engine = "BLENDER_WORKBENCH"
    scene.render.resolution_x = 640
    scene.render.resolution_y = 360
    scene.render.resolution_percentage = 100
    scene.display.shading.light = "STUDIO"
    scene.display.shading.color_type = "MATERIAL"
    scene.display.shading.show_shadows = True
    scene.display.shading.show_cavity = True
    scene.render.image_settings.file_format = "PNG"
    scene.render.fps = 12
    scene.frame_start, scene.frame_end = 1, len(frames)//2
    require_prop = bpy.data.objects.get("handoff_prop")
    owner = ownership["initial"]
    for number, frame in enumerate(frames[::2], 1):
        scene.frame_set(number)
        place(frame, scene)
        # A stage may supply a cosmetic prop; review uses the verified grip samples.
        for transition in ownership["committed"]:
            if transition["frame"] <= frame["frame"]:
                owner = transition["owner"]
        if require_prop and owner:
            require_prop.location = marker(owner, "grip").matrix_world.translation
        scene.render.filepath = str(directory / f"{number:06d}.png")
        bpy.ops.render.render(write_still=True)


def main():
    source, output, mode = sys.argv[sys.argv.index("--") + 1:]
    output = Path(output)
    take = json.loads(Path(source).read_bytes())
    scene = bpy.context.scene
    frames = take["frames"]
    # Bind authored marker locations to the stage specification before moving roots.
    for sid, markers in take["subject_markers"].items():
        root(sid)
        for name, expected in markers.items():
            if expected is not None:
                obj = marker(sid, name)
                if obj.parent != root(sid) or math.dist(obj.location, expected) > .0001:
                    raise ValueError("DIRECTOR_MARKER_CHANGED")
    for frame in frames:
        for item in frame["checks"]:
            if item["kind"] in ("LOOK_AT", "OBSERVE"):
                for name in {item["target"], item.get("aim", item["target"])}:
                    if math.dist(target(name).matrix_world.translation, take["anchors"][name]) > .0001:
                        raise ValueError("DIRECTOR_ANCHOR_CHANGED")
    assign_strides(frames, take["fps"])
    findings, measured = measure(scene, frames)
    ownership = handoff_transactions(frames, findings, bpy.data.objects.get("handoff_prop"))
    (output / "blender-measurement.json").write_text(
        json.dumps(dict(blender=bpy.app.version_string, frames=len(take["frames"]), findings=findings,
                        measurements=measured, ownership=ownership), allow_nan=False), encoding="utf-8")
    if not findings and mode == "preview":
        render(scene, frames, output, ownership)


if __name__ == "__main__":
    main()
