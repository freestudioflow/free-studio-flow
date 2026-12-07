"""Blender worker for admitted director DAGs; receives only compiler-owned JSON."""
import json
import math
from pathlib import Path
import sys

import bpy
from bpy_extras.object_utils import world_to_camera_view
from mathutils import Matrix, Vector


def build_parts(asset, host, objects):
    roles = {}
    for part in asset["parts"]:
        if part["shape"] == "box":
            bpy.ops.mesh.primitive_cube_add(size=1)
        elif part["shape"] == "sphere":
            bpy.ops.mesh.primitive_uv_sphere_add(segments=24, ring_count=12, radius=.5)
        elif part["shape"] == "cylinder":
            bpy.ops.mesh.primitive_cylinder_add(vertices=32,radius=.5,depth=1)
        elif part["shape"] == "cone":
            bpy.ops.mesh.primitive_cone_add(vertices=32,radius1=.5,depth=1)
        else:
            bpy.ops.mesh.primitive_torus_add(major_segments=24,minor_segments=10,
                                            major_radius=.375,minor_radius=.125)
        obj = bpy.context.object
        obj.parent = host
        if "parent_role" in part:
            parent = roles[part["parent_role"]]
            obj.parent = parent
            obj.matrix_parent_inverse = Matrix.Diagonal(tuple(1/value for value in parent.scale)+(1,))
        if "role" in part:
            obj["director_role"] = part["role"]
            roles[part["role"]] = obj
        obj.location, obj.scale = part["position"], part["size"]
        obj.rotation_euler = [math.radians(angle) for angle in part.get("rotation_degrees",(0,0,0))]
        if "link_role" in part:
            obj["director_link"] = part["link_role"]
        material = bpy.data.materials.new("Director palette")
        material.diffuse_color = (*part["color"], 1)
        obj.data.materials.append(material)
        if "label" in part:
            font = bpy.data.curves.new("Equipment lettering", "FONT")
            font.body = part["label"]
            font.align_x, font.align_y = "CENTER", "CENTER"
            font.size = min(part["size"][2]*.70,part["size"][0]/(len(font.body)*.66))
            lettering = bpy.data.objects.new("Equipment label",font)
            bpy.context.collection.objects.link(lettering)
            lettering.parent = host
            px,py,pz = part["position"]
            lettering.location = (px,py-part["size"][1]/2-.004,pz)
            lettering.rotation_euler.x = math.pi/2
            ink = bpy.data.materials.new("Equipment label ink")
            ink.diffuse_color = (.94,.96,.91,1)
            font.materials.append(ink)
        for polygon in obj.data.polygons:
            polygon.use_smooth = part["shape"] == "sphere"
        objects.append(obj)


def setup(admission):
    bpy.ops.wm.read_factory_settings(use_empty=True)
    scene = bpy.context.scene
    scene.world = bpy.data.worlds.new("Director World")
    scene.world.color = (.15, .19, .23)
    groups = {}
    solids = []
    assets = admission["registration"]["assets"]
    for name, entry in admission["entities"].items():
        host = bpy.data.objects.new(name, None)
        scene.collection.objects.link(host)
        host.location = entry["origin"]
        objects = []
        build_parts(assets[entry["asset"]], host, objects)
        groups[name] = (host, objects)
    for obstacle in admission["world"]["obstacles"]:
        host = bpy.data.objects.new(obstacle["material"], None)
        scene.collection.objects.link(host)
        host.location = obstacle["position"]
        objects = []
        build_parts(assets[obstacle["asset"]], host, objects)
        solids.extend((obj, obstacle["material"]) for obj in objects)
    camera = admission["world"]["camera"]
    eye = Vector(camera["eye"])
    bpy.ops.object.camera_add(location=eye)
    scene.camera = bpy.context.object
    scene.camera.rotation_euler = (Vector(camera["focus"]) - eye).to_track_quat("-Z", "Y").to_euler()
    scene.camera.data.lens = camera.get("lens",34)
    scene.render.engine = "BLENDER_WORKBENCH"
    look = admission["world"].get("look",{})
    scene.render.resolution_x, scene.render.resolution_y = look.get("resolution",(640,360))
    scene.render.resolution_percentage = 100
    scene.display.shading.light = "STUDIO"
    scene.display.shading.color_type = "MATERIAL"
    scene.display.shading.show_cavity = True
    scene.display.shading.background_type = "WORLD"
    scene.render.image_settings.file_format = "PNG"
    scene.render.fps = look.get("fps",12)
    bpy.context.view_layer.update()
    return scene, groups, solids


def box(objects):
    points = [obj.matrix_world @ Vector(vertex) for obj in objects for vertex in obj.bound_box]
    return [min(p[i] for p in points) for i in range(3)], [max(p[i] for p in points) for i in range(3)]


def intersects(a, b):
    return all(a[0][i] < b[1][i] - 1e-5 and b[0][i] < a[1][i] - 1e-5 for i in range(3))


def trajectory(record, frame):
    node = record["node"]
    start, end = node["range"]
    t = max(0, min(1, (frame-start) / max(1, end-start-1)))
    position = t if "gait" in node.get("performance", {}) else t*t*(3-2*t)
    return Vector(node["expect"]).lerp(Vector(record["endpoint"]), position)


class Stage:
    def __init__(self, admission, compiled, scene, groups):
        self.admission = admission
        self.groups = groups
        self.scene = scene
        self.causality = admission["brief"].get("causality")
        self.mechanisms = {}
        self.exchanges = {}
        self.departures = {}
        self.held_origins = {}
        self.landmark_matrices = {}
        self.revisits = {}
        self.visual_windows = {}
        self.focus_scale_history = {}
        if self.causality:
            for window in self.causality.get("visual_windows", []):
                self.visual_windows.setdefault(window["event"], []).append(window)
            for mechanism in self.causality["mechanisms"]:
                for event in ("stroke", "effect"):
                    self.mechanisms.setdefault(mechanism[event], []).append(mechanism)
            self.exchanges = {row["event"]: row for row in self.causality["exchanges"]}
            for visit in self.causality.get("revisits", []):
                for kind in ("departure","return"):
                    self.revisits.setdefault(visit[kind], []).append((kind,visit))
            self.departures = {row["event"]: (actor, row)
                for actor, row in self.causality["conclusion"]["participants"].items() if row["mode"] == "exit"}
        self.rhythm = {row["event"]: row for row in admission["brief"].get("rhythm", [])}
        self.default_lens = admission["world"]["camera"].get("lens",34)
        self.camera_keys = admission["world"]["camera"].get("keys", [])
        self.records = sorted(compiled.values(), key=lambda row: row["node"]["range"][0])
        self.roles = {name: {obj["director_role"]: obj for obj in meshes if "director_role" in obj}
                      for name, (_, meshes) in groups.items()}
        self.rest = {obj: (obj.location.copy(),obj.rotation_euler.copy())
                     for roles in self.roles.values() for obj in roles.values()}
        indicator_tracks = {}
        for spec in admission["world"].get("indicators", []):
            key = (spec["entity"],spec["marker"])
            material = self.marker(*key).data.materials[0]
            frame = compiled[spec["after"]]["node"]["range"][1]
            initial, changes = indicator_tracks.setdefault(material,(tuple(material.diffuse_color),[]))
            changes.append((frame,tuple(spec["color"])+(1,)))
        self.indicators = [(material,initial,sorted(changes))
                           for material,(initial,changes) in indicator_tracks.items()]
        self.columns = []
        for spec in admission["world"].get("columns",[]):
            bpy.ops.mesh.primitive_cube_add(size=1)
            obj = bpy.context.object
            obj.name = "Liquid column"
            material = bpy.data.materials.new("Liquid")
            material.diffuse_color = tuple(spec["color"])+(1,)
            obj.data.materials.append(material)
            self.columns.append((obj,spec,self.marker(spec["entity"],spec["marker"])))
        self.links = [(obj, self.roles[name][obj["director_link"]],
                       obj.location + Vector((0,0,obj.scale.z/2)))
                      for name, (_, meshes) in groups.items() for obj in meshes if "director_link" in obj]

    def marker(self, subject, role):
        return self.roles[subject][role]

    def causal_point(self, reference):
        return self.marker(reference["entity"], reference["marker"]).matrix_world.translation

    def camera_sees(self, target):
        eye = self.scene.camera.matrix_world.translation
        image = world_to_camera_view(self.scene, self.scene.camera, target.matrix_world.translation)
        return image.z > 0 and .04 <= image.x <= .96 and .04 <= image.y <= .96 and self.ray_hits(eye,target)

    def readable_marker(self, target, sample_visible_surface=False):
        marker = self.marker(target["entity"], target["marker"])
        span = self.screen_span(marker)
        if span is None or span < target["minimum_screen_span"]:
            return False
        if self.camera_sees(marker):
            return True
        if not sample_visible_surface:
            return False
        eye = self.scene.camera.matrix_world.translation
        return any(self.ray_hits(eye, marker, point=marker.matrix_world @ (Vector(corner)*.65))
                   for corner in marker.bound_box)

    def screen_span(self, marker):
        corners = [world_to_camera_view(self.scene, self.scene.camera, marker.matrix_world @ Vector(point))
                   for point in marker.bound_box]
        if not all(point.z > 0 and .01 <= point.x <= .99 and .01 <= point.y <= .99 for point in corners):
            return None
        return max(max(point[axis] for point in corners)-min(point[axis] for point in corners)
                   for axis in (0, 1))

    def readable_window(self, window):
        targets = window["targets"]
        for target in window.get("exclude", []):
            marker = self.marker(target["entity"], target["marker"])
            corners = [world_to_camera_view(self.scene, self.scene.camera, marker.matrix_world @ Vector(point))
                       for point in marker.bound_box]
            if (any(point.z > 0 for point in corners) and
                    all(min(point[axis] for point in corners) < 1 and max(point[axis] for point in corners) > 0
                        for axis in (0, 1))):
                return False
        if not all(self.readable_marker(target, window.get("sample_visible_surface", False))
                   for target in targets):
            return False
        separation = window.get("minimum_center_separation")
        if separation is None:
            return True
        centers = [world_to_camera_view(self.scene, self.scene.camera, self.causal_point(target))
                   for target in targets]
        return all(math.hypot(left.x-right.x, left.y-right.y) >= separation
                   for index, left in enumerate(centers) for right in centers[index+1:])

    def measure_causality(self, record, frame, stats, findings):
        node = record["node"]
        event = node["id"]
        start, end = node["range"]
        for rule in self.mechanisms.get(event, []):
            if event == rule["stroke"]:
                guide = rule["guide"]
                moving = self.marker(node["subject"], guide["moving_marker"]).matrix_world.translation
                axis = Vector(rule["axis"])
                offset = moving - self.causal_point(guide)
                stroke = offset.dot(axis)
                origin = stats.setdefault("stroke_origin_m", stroke)
                stats["stroke_travel_m"] = stroke-origin
                stats["guide_max_offset_m"] = max(stats.get("guide_max_offset_m",0),
                                                   (offset-axis*stroke).length)
                if stats["guide_max_offset_m"] > guide["maximum_offset"]:
                    findings.add("DAG_ACTUATOR_OFF_GUIDE")
                if frame == end-1 and stats["stroke_travel_m"] < rule["minimum_travel"]:
                    findings.add("DAG_ACTUATOR_TRAVEL")
            for link in rule.get("links", []):
                gap = (self.causal_point(link["from"])-self.causal_point(link["to"])).length
                stats["link_max_gap_m"] = max(stats.get("link_max_gap_m",0),gap)
                if gap > link["maximum_gap"]:
                    findings.add("DAG_CONDUIT_DISCONNECTED")
            if "held" in rule:
                held = rule["held"]
                origin = self.held_origins[(held["entity"],held["marker"])]
                travel = (self.causal_point(held)-origin).length
                stats["held_max_travel_m"] = max(stats.get("held_max_travel_m",0),travel)
                if travel > held["maximum_travel"]:
                    findings.add("DAG_MECHANISM_HELD_MOVED")
        for index, window in enumerate(self.visual_windows.get(event, [])):
            runs = stats.setdefault("visual_window_runs", {})
            key = str(index)
            progress = runs.setdefault(key, {"current": 0, "longest": 0})
            progress["current"] = progress["current"]+1 if self.readable_window(window) else 0
            anchor = window.get("anchor_frame", frame)
            if frame-progress["current"] < anchor <= frame:
                progress["longest"] = max(progress["longest"], progress["current"])
            if frame == end-1 and progress["longest"] < window["minimum_frames"]:
                findings.add("DAG_VISUAL_WINDOW_UNREADABLE")
            if limit := window.get("scale_limit"):
                for target_index, target in enumerate(window["targets"]):
                    marker = self.marker(target["entity"], target["marker"])
                    span = self.screen_span(marker)
                    history = self.focus_scale_history.setdefault((event, index, target_index), {})
                    samples = [value for value in history.values() if value]
                    if span and samples:
                        ratio = max(max(samples)/span, span/min(samples))
                        stats["focus_scale_max_ratio"] = max(stats.get("focus_scale_max_ratio", 1), ratio)
                        if ratio > limit["maximum_ratio"]:
                            findings.add("DAG_FOCUS_SCALE")
                    history.pop(frame-limit["frames"], None)
                    if span:
                        history[frame] = span
        exchange = self.exchanges.get(event)
        if exchange and frame == node["performance"]["contact"]["frame"]:
            giver = self.groups[exchange["giver"]][0].matrix_world.translation
            receiver = self.groups[exchange["receiver"]][0].matrix_world.translation
            reveal = node["performance"]["reveal"]
            marker_visible = self.camera_sees(self.marker(reveal["target"],reveal["marker"]))
            visible = []
            for world in (giver+Vector((0,0,1)), receiver+Vector((0,0,1))):
                point = world_to_camera_view(self.scene,self.scene.camera,world)
                visible.append(point.z > 0 and .02 <= point.x <= .98 and .02 <= point.y <= .98)
            stats["exchange_in_frame"] = marker_visible and all(visible)
            if not stats["exchange_in_frame"]:
                findings.add("DAG_INTERACTION_OUT_OF_FRAME")
        departure = self.departures.get(event)
        if departure and frame == end-1:
            actor, row = departure
            marker = self.marker(actor,row["marker"])
            gap = (marker.matrix_world.translation-self.causal_point(row["destination"])).length
            stats["exit_destination_gap_m"] = gap
            if gap > row["destination"]["maximum_distance"]:
                findings.add("DAG_CAST_EXIT_DESTINATION")
            if not self.camera_sees(marker):
                findings.add("DAG_CAST_EXIT_UNSEEN")
        for kind, visit in self.revisits.get(event, []):
            near = frame == (start if kind == "departure" else end-1)
            far = frame == (end-1 if kind == "departure" else start)
            if near or far:
                anchor = self.causal_point(visit["anchor"])
                actor = self.groups[node["subject"]][0].matrix_world.translation
                gap = math.hypot(actor.x-anchor.x,actor.y-anchor.y)
                stats[f"revisit_{kind}_{'near' if near else 'far'}_m"] = gap
                if near:
                    landmarks = [visit["anchor"],*visit["landmarks"]]
                    unchanged = True
                    for marker in landmarks:
                        key = (marker["entity"],marker["marker"])
                        matrix = self.marker(*key).matrix_world
                        baseline = self.landmark_matrices[key]
                        unchanged &= all(abs(x-y) <= 1e-5 for row, origin in zip(matrix,baseline)
                                         for x,y in zip(row,origin))
                    stats["revisit_landmarks_unchanged"] = unchanged
                    if not unchanged:
                        findings.add("DAG_REVISIT_LANDMARK_MOVED")
                    points = (self.causal_point(marker) for marker in landmarks)
                    projected = [world_to_camera_view(self.scene,self.scene.camera,point) for point in points]
                    common = all(point.z > 0 and .01 <= point.x <= .99 and .01 <= point.y <= .99
                                 for point in projected)
                    stats["revisit_landmarks_in_frame"] = common
                    if gap > visit["maximum_return_distance"]:
                        findings.add("DAG_REVISIT_POSITION_MISMATCH")
                    if not common:
                        findings.add("DAG_REVISIT_NOT_ESTABLISHED")
                if far and gap < visit["minimum_excursion"]:
                    findings.add("DAG_REVISIT_EXCURSION")
        conclusion = self.causality["conclusion"]
        if event == conclusion["event"]:
            for mount in self.admission["brief"].get("equipment",{}).get("mounts",[]):
                gap = (self.causal_point(mount["from"])-self.causal_point(mount["to"])).length
                stats["equipment_mount_max_gap_m"] = max(stats.get("equipment_mount_max_gap_m",0),gap)
                if gap > mount["maximum_gap"]:
                    findings.add("DAG_EQUIPMENT_MOUNT")
            reveal = node["performance"]["reveal"]
            targets = [self.marker(reveal["target"],reveal["marker"])]
            targets.extend(self.marker(actor,row["marker"]) for actor,row in conclusion["participants"].items()
                           if row["mode"] == "present")
            visible = all(self.camera_sees(part) for part in targets)
            stats["ending_streak"] = stats.get("ending_streak",0)+1 if visible else 0
            stats["ending_common_frames"] = max(stats.get("ending_common_frames",0),stats["ending_streak"])
            if frame == end-1 and stats["ending_common_frames"] < reveal["minimum_frames"]:
                findings.add("DAG_CONCLUSION_NOT_SHARED")

    def aim_camera(self, frame):
        if not self.camera_keys:
            return
        for left, right in zip(self.camera_keys, self.camera_keys[1:]):
            if frame <= right["frame"]:
                break
        t = (frame-left["frame"])/(right["frame"]-left["frame"])
        t = min(1, max(0, t))
        t = t*t*(3-2*t)
        eye = Vector(left["eye"]).lerp(Vector(right["eye"]), t)
        focus = Vector(left["focus"]).lerp(Vector(right["focus"]), t)
        self.scene.camera.location = eye
        lens = left.get("lens",self.default_lens)
        self.scene.camera.data.lens = lens+(right.get("lens",self.default_lens)-lens)*t
        self.scene.camera.rotation_euler = (focus-eye).to_track_quat("-Z", "Y").to_euler()

    def pose(self, frame):
        for obj, (location, rotation) in self.rest.items():
            obj.location = location
            obj.rotation_euler = rotation
        for subject, (host, _) in self.groups.items():
            host.location = self.admission["entities"][subject]["origin"]
            host.rotation_euler = (0, 0, 0)
        active = []
        for record in self.records:
            node = record["node"]
            start, end = node["range"]
            if frame < start:
                continue
            subject = node["subject"]
            host = self.groups[subject][0]
            host.location = trajectory(record, frame)
            performance = node.get("performance", {})
            gait = performance.get("gait")
            if gait:
                direction = Vector(record["endpoint"])-Vector(node["expect"])
                host.rotation_euler.z = math.atan2(direction.y, direction.x)
                if frame < end:
                    self.step(subject, gait, record, frame)
            facing = performance.get("facing")
            if facing:
                desired = math.radians(facing["yaw_degrees"])
                angle = host.rotation_euler.z
                progress = min(1.0, (frame-start)/max(1, facing["turn_frames"]))
                if facing["turn_frames"] == 0:
                    progress = 1.0
                ease = progress*progress*(3-2*progress)
                turn = (desired-angle+math.pi) % math.tau-math.pi
                host.rotation_euler.z = angle+ease*turn
            if start <= frame < end and performance:
                active.append((subject, performance, record))
        for material, initial, changes in self.indicators:
            color = initial
            for transition, candidate in changes:
                if frame >= transition:
                    color = candidate
            if tuple(material.diffuse_color) != color:
                material.diffuse_color = color
        self.aim_camera(frame)
        bpy.context.view_layer.update()
        carrying = [(subject, performance["carry"], record) for subject, performance, record in active
                    if "carry" in performance]
        self.align_pickups(carrying, frame)
        for subject, performance, _ in active:
            gesture = performance.get("gesture")
            if gesture and gesture["frame"] <= frame < gesture["frame"]+gesture["frames"]:
                phase = (frame-gesture["frame"])/(gesture["frames"]-1)
                self.marker(subject, gesture["marker"]).location += Vector(gesture["offset"])*math.sin(math.pi*phase)**2
        bpy.context.view_layer.update()
        self.bind_props(carrying)
        for subject, performance, _ in active:
            gaze = performance.get("gaze")
            if gaze and ("range" not in gaze or gaze["range"][0] <= frame < gaze["range"][1]):
                sensor = self.marker(subject, gaze["sensor"])
                target = self.marker(gaze["target"], gaze["marker"])
                delta = sensor.parent.matrix_world.inverted().to_3x3() @ (
                    target.matrix_world.translation - sensor.matrix_world.translation)
                if delta.length > .001:
                    sensor.rotation_euler = delta.to_track_quat("X", "Z").to_euler()
            nod = performance.get("nod")
            if nod and nod["frame"] <= frame < nod["frame"]+nod["frames"]:
                phase = (frame-nod["frame"])/(nod["frames"]-1)
                sensor = self.marker(subject,nod["sensor"])
                relative = Matrix.Rotation(math.radians(nod["degrees"])*math.sin(math.pi*phase)**2,3,"Y")
                sensor.rotation_euler = (sensor.rotation_euler.to_matrix() @ relative).to_euler()
            contact = performance.get("contact")
            if contact:
                source = self.marker(subject, contact["source"])
                target = self.marker(contact["target"], contact["marker"])
                delta = source.parent.matrix_world.inverted().to_3x3() @ (
                    target.matrix_world.translation - source.matrix_world.translation)
                if delta.length <= .65:
                    weight = max(0, 1-abs(frame-contact["frame"])/24)
                    source.location += delta * weight
        if carrying:
            bpy.context.view_layer.update()
            self.bind_props(carrying)
        for obj, spec, marker in self.columns:
            position = marker.matrix_world.translation
            height = max(.001,position.z-spec["bottom_z"])
            obj.location = (position.x,position.y+spec["depth"]*.8,spec["bottom_z"]+height/2)
            obj.scale = (spec["width"],spec["depth"],height)
        for mesh, tip, root in self.links:
            delta = root - tip.location
            mesh.location = (root+tip.location)/2
            mesh.rotation_euler = delta.to_track_quat("Z", "Y").to_euler()
            mesh.scale.z = delta.length + .04
        if active or self.links or self.columns:
            bpy.context.view_layer.update()

    def align_pickups(self, carrying, frame):
        for subject, carry, record in carrying:
            node = record["node"]
            start, end = node["range"]
            progress = (frame-start)/max((end-start)/4, 1)
            if progress >= 1:
                continue
            grip = self.marker(carry["holder"], carry["grip"])
            marker = self.marker(subject, carry["marker"])
            host = self.groups[subject][0]
            initial_marker = Vector(node["expect"]) + marker.matrix_world.translation-host.matrix_world.translation
            offset = initial_marker - grip.matrix_world.translation
            if offset.length <= .65:
                weight = 1-progress*progress*(3-2*progress)
                grip.location += grip.parent.matrix_world.inverted().to_3x3() @ (offset*weight)
        if carrying:
            bpy.context.view_layer.update()

    def bind_props(self, carrying):
        for subject, carry, _ in carrying:
            marker = self.marker(subject, carry["marker"])
            grip = self.marker(carry["holder"], carry["grip"])
            host = self.groups[subject][0]
            host.location += grip.matrix_world.translation-marker.matrix_world.translation
        if carrying:
            bpy.context.view_layer.update()

    def step(self, subject, gait, record, frame):
        start, end = record["node"]["range"]
        segments = max(2, round((end-start-1)/(24*gait["step_seconds"])))
        cycle = (end-start-1)/segments
        travel = (Vector(record["endpoint"])-Vector(record["node"]["expect"])).length
        step = travel/segments
        for i, role in enumerate(gait["feet"]):
            phase = ((frame-start)/cycle + i/len(gait["feet"])) % 1
            obj = self.marker(subject, role)
            if phase < .5:
                obj.location.x += (.25-phase)*step
            else:
                t = (phase-.5)*2
                obj.location.x += (-.25-.5*t + t*t*(3-2*t))*step
                obj.location.z += gait.get("foot_lift", .12)*math.sin(math.pi*t)
        if swing := gait.get("arm_swing"):
            for index, role in enumerate(swing["markers"]):
                phase = ((frame-start)/cycle + index*.5) % 1
                forward = math.sin(math.tau*phase)
                marker = self.marker(subject, role)
                marker.location.x += swing["amplitude"]*forward
                marker.location.z += swing["lift"]*max(0, forward)

    def ray_hits(self, origin, target, skip=None, point=None):
        delta = (target.matrix_world.translation if point is None else point) - origin
        if delta.length < .001:
            return False
        direction = delta.normalized()
        depsgraph = bpy.context.evaluated_depsgraph_get()
        for _ in range(16):
            hit, point, _, _, obj, _ = self.scene.ray_cast(depsgraph, origin, direction, distance=delta.length+.005)
            if not hit:
                return False
            if obj == target:
                return True
            ancestor = obj
            while ancestor is not None and ancestor != skip:
                ancestor = ancestor.parent
            if skip is None or ancestor is None:
                return False
            origin = point + direction*.001
        return False

    def measure(self, record, frame, stats, findings):
        node = record["node"]
        subject = node["subject"]
        performance = node.get("performance", {})
        gait = performance.get("gait")
        if gait:
            duration = (node["range"][1]-node["range"][0]-1)/24
            travel = (Vector(record["endpoint"])-Vector(node["expect"])).length
            speed = travel/duration if duration else 0
            stats["speed_m_s"] = speed
            if not gait["speed"][0] <= speed <= gait["speed"][1] or speed*gait["step_seconds"] > gait["stride"]:
                findings.add("DAG_GAIT_SPEED_OR_STRIDE")
            if swing := gait.get("arm_swing"):
                track = stats.setdefault("arm_swing_max_m", {})
                for role in swing["markers"]:
                    marker = self.marker(subject, role)
                    travel = abs(marker.location.x-self.rest[marker][0].x)
                    track[role] = max(track.get(role, 0), travel)
            supported = []
            for role in gait["feet"]:
                obj = self.marker(subject, role)
                low = box([obj])[0][2]
                if low < gait["surface_z"]-.015:
                    findings.add("DAG_GAIT_PENETRATION")
                if abs(low-gait["surface_z"]) <= .015:
                    point = obj.matrix_world.translation.copy()
                    ray_start = Vector((point.x, point.y, low-.001))
                    hit, _, _, _, support, _ = self.scene.ray_cast(
                        bpy.context.evaluated_depsgraph_get(), ray_start, Vector((0,0,-1)), distance=.035)
                    if hit and support.parent != obj.parent:
                        supported.append(role)
                    old = stats["feet"].get(role)
                    if old is not None and (point-old).length > .04:
                        findings.add("DAG_GAIT_SUPPORT_SLIP")
                    stats["feet"][role] = point
                else:
                    stats["feet"].pop(role, None)
            if not supported:
                findings.add("DAG_GAIT_NO_SUPPORT")
        gesture = performance.get("gesture")
        if gesture and gesture["frame"] <= frame < gesture["frame"]+gesture["frames"]:
            marker = self.marker(subject, gesture["marker"])
            length = (marker.location-self.rest[marker][0]).length
            stats["gesture_max_travel_m"] = max(stats.get("gesture_max_travel_m", 0), length)
            conclusion = (self.causality or {}).get("conclusion", {})
            response = conclusion.get("distinct_responses", {}).get(subject, {})
            axis = response.get("screen_axis")
            if axis and conclusion["participants"][subject]["response"] == node["id"]:
                hand = world_to_camera_view(self.scene, self.scene.camera, marker.matrix_world.translation)
                root = world_to_camera_view(self.scene, self.scene.camera,
                                            self.groups[subject][0].matrix_world.translation)
                point = [hand.x-root.x, hand.y-root.y]
                origin = stats.setdefault("response_screen_origin", point)
                maximum = stats.setdefault("response_screen_excursion", [0.0, 0.0])
                for i in range(2):
                    maximum[i] = max(maximum[i], abs(point[i]-origin[i]))
                if frame == gesture["frame"]+gesture["frames"]-1:
                    major = 0 if axis == "horizontal" else 1
                    if maximum[major] < .035 or maximum[major] < 1.25*maximum[1-major]:
                        findings.add("DAG_RESPONSE_SCREEN_DIRECTION")
        facing = performance.get("facing")
        if facing and frame >= node["range"][0]+facing["turn_frames"]:
            host = self.groups[subject][0]
            target = self.marker(facing["target"], facing["marker"])
            delta = target.matrix_world.translation-host.matrix_world.translation
            axis = host.matrix_world.to_3x3() @ Vector((1,0,0))
            delta.z = axis.z = 0
            angle = math.degrees(axis.angle(delta, math.pi))
            stats["facing_max_error_degrees"] = max(stats.get("facing_max_error_degrees",0),angle)
            if angle > facing["maximum_error_degrees"]:
                findings.add("DAG_BODY_FACING_MISMATCH")
        gaze = performance.get("gaze")
        if gaze and ("range" not in gaze or gaze["range"][0] <= frame < gaze["range"][1]):
            sensor = self.marker(subject, gaze["sensor"])
            target = self.marker(gaze["target"], gaze["marker"])
            origin = sensor.matrix_world.translation
            axis = sensor.matrix_world.to_3x3() @ Vector((1,0,0))
            delta = target.matrix_world.translation-origin
            angle = math.degrees(axis.angle(delta, math.pi))
            stats["gaze_max_degrees"] = max(stats.get("gaze_max_degrees", 0), angle)
            nod = performance.get("nod")
            if nod and nod["frame"] <= frame < nod["frame"]+nod["frames"]:
                stats["nod_max_measured_degrees"] = max(stats.get("nod_max_measured_degrees",0),angle)
            if angle > 15 or not self.ray_hits(origin, target, sensor.parent):
                findings.add("DAG_GAZE_TARGET_NOT_VISIBLE")
        contact = performance.get("contact")
        if contact and frame == contact["frame"]:
            source = self.marker(subject, contact["source"])
            target = self.marker(contact["target"], contact["marker"])
            gap = (source.matrix_world.translation-target.matrix_world.translation).length
            stats["contact_gap_m"] = gap
            if gap > .02:
                findings.add("DAG_CONTACT_GAP")
        carry = performance.get("carry")
        if carry:
            marker = self.marker(subject, carry["marker"])
            grip = self.marker(carry["holder"], carry["grip"])
            gap = (marker.matrix_world.translation-grip.matrix_world.translation).length
            stats["carry_frames"] = stats.get("carry_frames", 0)+1
            stats["carry_max_gap_m"] = max(stats.get("carry_max_gap_m", 0), gap)
            if gap > .02:
                findings.add("DAG_CARRY_GAP")
            if frame == node["range"][0]:
                jump = (self.groups[subject][0].matrix_world.translation-Vector(node["expect"])).length
                stats["carry_entry_jump_m"] = jump
                if jump > .02:
                    findings.add("DAG_CARRY_DISCONTINUITY")
        reveal = performance.get("reveal")
        if reveal:
            target = self.marker(reveal["target"], reveal["marker"])
            eye = self.scene.camera.matrix_world.translation
            image = world_to_camera_view(self.scene, self.scene.camera, target.matrix_world.translation)
            visible = image.z > 0 and .04 <= image.x <= .96 and .04 <= image.y <= .96
            visible = visible and self.ray_hits(eye, target)
            if not visible:
                visible = any(self.readable_marker(sample, sample_visible_surface=True)
                              for window in self.visual_windows.get(node["id"], [])
                              if window.get("sample_visible_surface")
                              for sample in window["targets"]
                              if (sample["entity"], sample["marker"]) == (reveal["target"], reveal["marker"]))
            stats["visible_streak"] = stats["visible_streak"]+1 if visible else 0
            rhythm = self.rhythm.get(node["id"], {})
            if rhythm.get("kind") == "progress":
                start, end = node["range"]
                group = min(3, 4*(frame-start)//(end-start))
                progress = stats.setdefault("progress_quarters", {})
                point = target.matrix_world.translation.copy()
                if visible:
                    first, _, count = progress.get(group, (point, point, 0))
                    progress[group] = (first, point, count+1)
            stats["reveal_longest_frames"] = max(stats.get("reveal_longest_frames", 0), stats["visible_streak"])


def verify(admission, compiled, affected, scene, groups, solids):
    receipts = {}
    stage = Stage(admission, compiled, scene, groups)
    obstacles = [(box([obj]), material) for obj, material in solids]
    if stage.causality:
        stage.pose(0)
        for visit in stage.causality.get("revisits", []):
            for reference in [visit["anchor"],*visit["landmarks"]]:
                key = (reference["entity"], reference["marker"])
                stage.landmark_matrices[key] = stage.marker(*key).matrix_world.copy()
        for mechanism in stage.causality["mechanisms"]:
            if "held" in mechanism:
                held = mechanism["held"]
                stage.held_origins[(held["entity"],held["marker"])] = stage.causal_point(held).copy()
    for identifier, record in compiled.items():
        if identifier not in affected:
            continue
        node = record["node"]
        sid = node["subject"]
        host, meshes = groups[sid]
        start, end = node["range"]
        findings = set()
        traversals = set()
        blocked_materials = set()
        visible = 0
        stats = {"feet": {}, "visible_streak": 0}
        advanced = bool(node.get("performance") or stage.camera_keys or stage.causality)
        sample_count = (end-start-1)*5+1
        for index in range(sample_count):
            frame = start + index/5
            if advanced:
                stage.pose(frame)
            else:
                host.location = trajectory(record, frame)
                bpy.context.view_layer.update()
            bounds = box(meshes)
            pieces = [box([obj]) for obj in meshes] if advanced else [bounds]
            for obstacle, material in obstacles:
                if not intersects(bounds, obstacle) or not any(intersects(piece, obstacle) for piece in pieces):
                    continue
                allowed = any(p["subject"] == sid and p["material"] == material
                              and p["range"][0] <= frame < p["range"][1]
                              for p in admission["world"]["permissions"])
                if allowed:
                    traversals.add(material)
                else:
                    findings.add("DAG_BLENDER_COLLISION")
                    blocked_materials.add(material)
            if index % 5 == 0:
                stage.measure(record, int(frame), stats, findings)
                if stage.causality:
                    stage.measure_causality(record, int(frame), stats, findings)
                center = Vector([(bounds[0][i]+bounds[1][i])/2 for i in range(3)])
                image = world_to_camera_view(scene, scene.camera, center)
                if image.z > 0 and .02 <= image.x <= .98 and .02 <= image.y <= .98:
                    visible += 1
        endpoint = list(host.location)
        if (Vector(endpoint) - Vector(node["destination"])).length > .005:
            findings.add("DAG_BLENDER_STATE_MISMATCH")
        performance = node.get("performance", {})
        offscreen_custody = "carry" in performance and "reveal" not in performance
        author_allows_offscreen = identifier in admission["world"]["camera"].get("offscreen_events", [])
        if visible != end-start and not (offscreen_custody or author_allows_offscreen):
            findings.add("DAG_BLENDER_FRAMING")
        reveal = node.get("performance", {}).get("reveal")
        if reveal and stats.get("reveal_longest_frames", 0) < reveal["minimum_frames"]:
            findings.add("DAG_REVEAL_OCCLUDED")
        rhythm = stage.rhythm.get(identifier, {})
        if rhythm.get("kind") == "hold" and stats.get("reveal_longest_frames", 0) < end-start:
            findings.add("DAG_RHYTHM_HOLD_CUE_LOST")
        if rhythm.get("kind") == "progress":
            groups_observed = stats.pop("progress_quarters", {})
            strokes = {str(group): (last-first).length for group,(first,last,_) in groups_observed.items()}
            counts = {str(group): count for group,(_,_,count) in groups_observed.items()}
            stats["progress_quarter_motion_m"] = strokes
            stats["progress_quarter_visible_frames"] = counts
            threshold = (Vector(node["destination"])-Vector(node["expect"])).length / 20
            if len(strokes) != 4 or any(value < threshold for value in strokes.values()):
                findings.add("DAG_RHYTHM_NO_VISIBLE_PROGRESS")
        swing = performance.get("gait", {}).get("arm_swing")
        if swing and any(stats.get("arm_swing_max_m", {}).get(role, 0) < swing["amplitude"]*.85
                         for role in swing["markers"]):
            findings.add("DAG_GAIT_ARM_SWING_NOT_OBSERVED")
        gesture = performance.get("gesture")
        if gesture and stats.get("gesture_max_travel_m", 0) < Vector(gesture["offset"]).length*.9:
            findings.add("DAG_GESTURE_NOT_OBSERVED")
        nod = performance.get("nod")
        if nod and stats.get("nod_max_measured_degrees",0) < nod["degrees"]*.80:
            findings.add("DAG_GESTURE_NOT_OBSERVED")
        stats.pop("feet")
        stats.pop("visible_streak")
        stats.pop("ending_streak",None)
        receipts[identifier] = dict(performance=stats, node_digest=record["node_digest"], findings=sorted(findings),
            geometry_samples=sample_count, framing_samples=visible, actual_endpoint=endpoint,
            allowed_traversals=sorted(traversals), blocked_materials=sorted(blocked_materials))
        host.location = admission["entities"][sid]["origin"]
        bpy.context.view_layer.update()
    return receipts


def render(admission, compiled, scene, groups, out):
    target = out/"frames"
    target.mkdir()
    stage = Stage(admission, compiled, scene, groups)
    stride = admission["brief"]["fps"]//scene.render.fps
    for frame in range(0, admission["brief"]["frames"], stride):
        stage.pose(frame)
        scene.render.filepath = str(target/f"{frame//stride+1:06d}.png")
        bpy.ops.render.render(write_still=True)


request_path, output = map(Path, sys.argv[sys.argv.index("--")+1:])
request = json.loads(request_path.read_bytes())
admission = request["admission"]
scene, groups, solids = setup(admission)
compiled = request["compiled"]
if request["mode"] == "verify":
    result = verify(admission, compiled, request["affected"], scene, groups, solids)
    (output/"measurements.json").write_text(json.dumps(result), encoding="utf-8")
else:
    render(admission, compiled, scene, groups, output)
