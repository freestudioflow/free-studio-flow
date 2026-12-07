"""Compile admitted story events and declarative asset registrations for Blender."""
import math

from fsf.production.director_causality import validate as validate_causality
from fsf.production.contracts import ProductionError, digest, key, seal
from fsf.production.director_compile import fields, require, span, vector

SUPPORTED = {"state_guard", "state_transition", "collision_and_traversal", "visibility_and_framing"}


def optional_fields(record, required, optional):
    require(isinstance(record, dict), "DIRECTOR_FIELDS")
    fields({k: v for k, v in record.items() if k not in optional}, required)


def number(value, low, high):
    require(type(value) in (float, int) and math.isfinite(value) and low <= value <= high,
            "DAG_PERFORMANCE_RANGE")


def register(catalog):
    require(isinstance(catalog, dict) and 0 < len(catalog) <= 32, "DAG_ASSET_REGISTRATION")
    for aid, asset in catalog.items():
        key(aid)
        fields(asset, "parts")
        require(isinstance(asset["parts"], list) and 0 < len(asset["parts"]) <= 64, "DAG_ASSET_PARTS")
        roles = set()
        for part in asset["parts"]:
            optional_fields(part, "shape position size color", {"role", "parent_role", "link_role", "rotation_degrees", "label"})
            if "parent_role" in part:
                require(part["parent_role"] in roles, "DAG_ASSET_ROLE")
            if "role" in part:
                role = key(part["role"])
                require(role not in roles, "DAG_ASSET_ROLE")
                roles.add(role)
            require(part["shape"] in {"box", "sphere", "cylinder", "cone", "torus"}, "DAG_ASSET_CAPABILITY")
            if "label" in part:
                require(part["shape"] == "box" and isinstance(part["label"],str)
                        and 0 < len(part["label"]) <= 32 and part["label"].isascii()
                        and all(32 <= ord(ch) < 127 for ch in part["label"]), "DAG_ASSET_LABEL")
            vector(part["position"])
            if "rotation_degrees" in part:
                require(all(abs(angle) <= 360 for angle in vector(part["rotation_degrees"])), "DAG_ASSET_ROTATION")
            require(all(0 < v <= 50 for v in vector(part["size"])), "DAG_ASSET_SCALE")
            require(all(0 <= v <= 1 for v in vector(part["color"])), "DAG_ASSET_COLOR")
        for part in asset["parts"]:
            if "link_role" in part:
                require(part["link_role"] in roles and not ({"parent_role", "role"} & part.keys()),
                        "DAG_ASSET_ROLE")
    return seal({"unit": "m", "assets": catalog}, "registration_digest")


def apply_asset_state(position, expected):
    return math.dist(position, expected) <= .005


def validate_performance(node, entities, catalog):
    performance = node.get("performance", {})
    require(isinstance(performance, dict) and performance.keys() <= {"gait", "gaze", "contact", "reveal", "carry", "nod", "gesture", "facing"},
            "DAG_CAPABILITY_GAP")

    def role(entity, marker):
        require(entity in entities and any(part.get("role") == marker
            for part in catalog[entities[entity]["asset"]]["parts"]), "DAG_PERFORMANCE_SLOT")

    start, end = node["range"]
    for kind, spec in performance.items():
        if kind == "gait":
            optional_fields(spec, "feet stride step_seconds speed surface_z", {"arm_swing", "foot_lift"})
            if "foot_lift" in spec:
                number(spec["foot_lift"], .02, .40)
            if "arm_swing" in spec:
                swing = spec["arm_swing"]
                fields(swing, "markers amplitude lift")
                markers = swing["markers"]
                require(isinstance(markers, list) and 1 <= len(markers) <= 2
                        and len(set(markers)) == len(markers), "DAG_PERFORMANCE_SLOT")
                for marker in markers:
                    role(node["subject"], marker)
                number(swing["amplitude"], .05, .45)
                number(swing["lift"], 0, .30)
            require(isinstance(spec["feet"], list) and len(spec["feet"]) >= 2
                    and len(set(spec["feet"])) == len(spec["feet"]), "DAG_PERFORMANCE_SLOT")
            for foot in spec["feet"]:
                role(node["subject"], foot)
            number(spec["stride"], .05, 3)
            number(spec["step_seconds"], .15, 3)
            require(isinstance(spec["speed"], list) and len(spec["speed"]) == 2, "DAG_PERFORMANCE_RANGE")
            number(spec["speed"][0], .05, 20)
            number(spec["speed"][1], spec["speed"][0], 20)
            number(spec["surface_z"], -100, 100)
        elif kind == "facing":
            fields(spec, "target marker yaw_degrees maximum_error_degrees turn_frames")
            role(spec["target"], spec["marker"])
            number(spec["yaw_degrees"], -180, 180)
            number(spec["maximum_error_degrees"], 1, 90)
            require("gait" not in performance and type(spec["turn_frames"]) is int
                    and 0 <= spec["turn_frames"] < end-start, "DAG_FACING_RANGE")
        elif kind == "gesture":
            fields(spec, "marker frame frames offset")
            role(node["subject"], spec["marker"])
            require(type(spec["frame"]) is int and type(spec["frames"]) is int
                    and spec["frames"] >= 6 and start <= spec["frame"]
                    and spec["frame"]+spec["frames"] <= end, "DAG_GESTURE_RANGE")
            number(math.dist(vector(spec["offset"]), (0, 0, 0)), .05, .7)
            contact = performance.get("contact", {})
            if contact.get("source") == spec["marker"]:
                require(type(contact.get("frame")) is int and not
                        spec["frame"] <= contact["frame"] < spec["frame"]+spec["frames"],
                        "DAG_GESTURE_CONTACT_CONFLICT")
        elif kind == "nod":
            fields(spec, "sensor frame frames degrees")
            role(node["subject"],spec["sensor"])
            require(performance.get("gaze",{}).get("sensor") == spec["sensor"]
                    and type(spec["frame"]) is int and type(spec["frames"]) is int
                    and spec["frames"] >= 6 and start <= spec["frame"]
                    and spec["frame"]+spec["frames"] <= end,"DAG_GESTURE_RANGE")
            number(spec["degrees"],3,12)
        elif kind == "carry":
            fields(spec, "holder grip marker")
            require(spec["holder"] != node["subject"], "DAG_PERFORMANCE_SLOT")
            role(spec["holder"], spec["grip"])
            role(node["subject"], spec["marker"])
        else:
            required = {"gaze": "sensor target marker", "contact": "source target marker frame",
                        "reveal": "target marker minimum_frames"}[kind]
            if kind == "gaze":
                optional_fields(spec, required, {"range"})
                if "range" in spec:
                    left, right = span(spec["range"], end)
                    require(start <= left < right <= end, "DAG_PERFORMANCE_RANGE")
            else:
                fields(spec, required)
            role(spec["target"], spec["marker"])
            if kind in {"gaze", "contact"}:
                role(node["subject"], spec["sensor" if kind == "gaze" else "source"])
            if kind == "contact":
                require(type(spec["frame"]) is int and start <= spec["frame"] < end, "DAG_PERFORMANCE_RANGE")
            if kind == "reveal":
                require(type(spec["minimum_frames"]) is int and 1 <= spec["minimum_frames"] <= end-start,
                        "DAG_PERFORMANCE_RANGE")


def admit(proposal):
    fields(proposal, "brief assets entities world nodes")
    brief, world = proposal["brief"], proposal["world"]
    optional_fields(brief, "title frames fps obligations",
                    {"performance_obligations", "rhythm", "causality", "equipment", "arrival_attention",
                     "production_references"})
    require(isinstance(brief["title"], str) and brief["title"], "DAG_BRIEF")
    require(type(brief["frames"]) is int and 2 <= brief["frames"] <= 14400
            and brief["frames"] % 2 == 0 and brief["fps"] == 24, "DAG_CLOCK")
    catalog = register(proposal["assets"])
    entities = proposal["entities"]
    require(isinstance(entities, dict) and 0 < len(entities) <= 32, "DAG_ENTITIES")
    for entity, row in entities.items():
        key(entity)
        fields(row, "asset origin")
        require(row["asset"] in catalog["assets"], "DAG_ASSET_UNKNOWN")
        vector(row["origin"])
    optional_fields(world, "camera obstacles permissions", {"look", "indicators", "columns"})
    if "look" in world:
        look = world["look"]
        fields(look, "resolution fps")
        size = look["resolution"]
        require(isinstance(size,list) and len(size) == 2
                and all(type(n) is int and n % 2 == 0 and 128 <= n <= limit
                        for n,limit in zip(size,(1920,1080)))
                and look["fps"] in (12,24), "DAG_PREVIEW_FORMAT")
    optional_fields(world["camera"], "eye focus", {"keys", "lens", "fixed_lens", "offscreen_events", "max_translation_speed_m_s"})
    if "lens" in world["camera"]:
        number(world["camera"]["lens"],18,90)
    keys = world["camera"].get("keys")
    fixed_lens = world["camera"].get("fixed_lens", False)
    require(type(fixed_lens) is bool, "DAG_CAMERA")
    base_lens = world["camera"].get("lens", 34)
    speed_limit = world["camera"].get("max_translation_speed_m_s")
    if speed_limit is not None:
        number(speed_limit, .01, 100)
    if keys is not None:
        require(isinstance(keys, list) and len(keys) >= 2, "DAG_CAMERA")
        last = -1
        previous_eye = None
        for camera_key in keys:
            optional_fields(camera_key, "frame eye focus", {"lens"})
            if "lens" in camera_key:
                number(camera_key["lens"],18,90)
            frame = camera_key["frame"]
            require(type(frame) is int and last < frame < brief["frames"], "DAG_CAMERA")
            require(math.dist(vector(camera_key["eye"]), vector(camera_key["focus"])) > .1, "DAG_CAMERA")
            if fixed_lens:
                require(camera_key.get("lens", base_lens) == base_lens, "DAG_CAMERA_LENS_CHANGE")
            if speed_limit is not None and previous_eye is not None:
                # The renderer uses smoothstep, whose peak derivative is 1.5.
                peak = 1.5*brief["fps"]*math.dist(previous_eye,camera_key["eye"])/(frame-last)
                require(peak <= speed_limit, "DAG_CAMERA_TRANSLATION_SPEED")
            previous_eye = camera_key["eye"]
            last = frame
        require(keys[0]["frame"] == 0 and last == brief["frames"]-1, "DAG_CAMERA")
    vector(world["camera"]["eye"])
    vector(world["camera"]["focus"])
    require(math.dist(world["camera"]["eye"], world["camera"]["focus"]) > .1, "DAG_CAMERA")
    for obstacle in world["obstacles"]:
        fields(obstacle, "asset position material")
        require(obstacle["asset"] in catalog["assets"], "DAG_ASSET_UNKNOWN")
        vector(obstacle["position"])
        key(obstacle["material"])
    for permission in world["permissions"]:
        fields(permission, "subject material range")
        require(permission["subject"] in entities and
                permission["material"] in {o["material"] for o in world["obstacles"]}, "DAG_PERMISSION")
        span(permission["range"], brief["frames"])
    nodes = {}
    for node in proposal["nodes"]:
        optional_fields(node, "id range after subject expect destination intent checks", {"performance"})
        identifier = key(node["id"])
        require(identifier not in nodes, "DAG_DUPLICATE")
        require(node["subject"] in entities, "DAG_SUBJECT")
        require(isinstance(node["intent"], str) and node["intent"], "DAG_INTENT")
        vector(node["expect"])
        vector(node["destination"])
        span(node["range"], brief["frames"])
        require(isinstance(node["after"], list) and len(set(node["after"])) == len(node["after"]), "DAG_DEPENDENCIES")
        for check in node["checks"]:
            fields(check, "primitive")
            require(check["primitive"] in SUPPORTED, "DAG_CAPABILITY_GAP")
        require({"state_guard", "state_transition", "collision_and_traversal", "visibility_and_framing"}
                <= {check["primitive"] for check in node["checks"]}, "DAG_REQUIRED_CHECK")
        validate_performance(node, entities, catalog["assets"])
        nodes[identifier] = node
    offscreen = world["camera"].get("offscreen_events", [])
    require(isinstance(offscreen, list) and len(offscreen) == len(set(offscreen))
            and set(offscreen) <= nodes.keys(), "DAG_CAMERA_OFFSCREEN_EVENTS")
    obligations = brief["obligations"]
    require(isinstance(obligations, list) and len(obligations) == len(set(obligations))
            and nodes and set(obligations) == nodes.keys(), "DAG_OBLIGATION_MISSING")
    for identifier, required in brief.get("performance_obligations", {}).items():
        require(identifier in nodes and isinstance(required, list) and required
                and set(required) <= nodes[identifier].get("performance", {}).keys(), "DAG_OBLIGATION_MISSING")
    require(all(set(row["after"]) <= nodes.keys() for row in nodes.values()), "DAG_DEPENDENCY_MISSING")
    compiled, ancestry = {}, {}
    while len(compiled) < len(nodes):
        ready = [row for row in nodes.values() if row["id"] not in compiled and set(row["after"]) <= compiled.keys()]
        require(ready, "DAG_CYCLE")
        for row in sorted(ready, key=lambda item: item["id"]):
            identifier, subject = row["id"], row["subject"]
            start, end = row["range"]
            require(all(compiled[p]["range"][1] <= start for p in row["after"]), "DAG_TIME_CONFLICT")
            parents = set(row["after"])
            for parent in row["after"]:
                parents.update(ancestry[parent])
            ancestry[identifier] = parents
            writes = [compiled[p] for p in parents if compiled[p]["subject"] == subject]
            prior = max(writes, key=lambda item: item["range"][1]) if writes else None
            expected = prior["destination"] if prior else entities[subject]["origin"]
            require(row["expect"] == expected, "DAG_STATE_UNAUTHORIZED")
            compiled[identifier] = row
    by_subject = {}
    for row in sorted(compiled.values(), key=lambda item: item["range"]):
        prior = by_subject.get(row["subject"])
        require(not prior or prior["id"] in ancestry[row["id"]], "DAG_STATE_CONFLICT")
        by_subject[row["subject"]] = row
    indicators = world.get("indicators", [])
    require(isinstance(indicators,list), "DAG_INDICATOR_BINDING")
    targets = set()
    for light in indicators:
        fields(light, "entity marker after color")
        entity, marker, event = light["entity"], light["marker"], light["after"]
        require(entity in entities and event in compiled and isinstance(marker,str)
                and (entity,marker,compiled[event]["range"][1]) not in targets
                and any(part.get("role") == marker
                        for part in catalog["assets"][entities[entity]["asset"]]["parts"]),
                "DAG_INDICATOR_BINDING")
        require(all(0 <= part <= 1 for part in vector(light["color"])), "DAG_ASSET_COLOR")
        result = compiled[event]
        require(result.get("performance",{}).get("reveal")
                and math.dist(result["expect"],result["destination"]) > .005,"DAG_INDICATOR_BINDING")
        targets.add((entity,marker,compiled[event]["range"][1]))
    validate_equipment(brief, world, compiled, entities, catalog["assets"])
    validate_rhythm(brief, compiled, ancestry)
    validate_arrival_attention(brief, compiled)
    validate_carries(compiled, ancestry)
    validate_causality(brief, compiled, ancestry, entities, catalog["assets"], world)
    if "production_references" in brief:
        validate_production_references(brief["production_references"], entities)
    return seal(dict(proposal_digest=digest(proposal), brief=brief, registration=catalog,
                     entities=entities, world=world, nodes=list(compiled.values())), "admission_digest")




def validate_production_references(package, entities):
    code = "DAG_PRODUCTION_REFERENCES"
    fields(package, "assets")
    assets = package["assets"]
    require(isinstance(assets, list) and assets, code)
    names = set()
    for item in assets:
        fields(item, "id kind targets sha256")
        name = key(item["id"])
        targets = item["targets"]
        kind = item["kind"]
        sha = item["sha256"]
        require(name not in names and isinstance(sha, str) and len(sha) == 64
                and all(char in "0123456789abcdef" for char in sha)
                and kind in ("identity", "set", "equipment", "audio")
                and isinstance(targets, list) and all(isinstance(target, str) and target in entities for target in targets)
                and len(set(targets)) == len(targets)
                and ((kind == "identity" and len(targets) == 1) or
                     (kind == "equipment" and bool(targets)) or (kind in ("set", "audio") and not targets)), code)
        names.add(name)


def validate_arrival_attention(brief, nodes):
    code = "DAG_ARRIVAL_ATTENTION"
    rules = brief.get("arrival_attention", [])
    require(isinstance(rules, list), code)
    seen = set()
    for rule in rules:
        optional_fields(rule, "arrival response target marker maximum_turn_frames", {"hold"})
        arrival, response = (nodes.get(key(rule[name])) for name in ("arrival", "response"))
        require(arrival and response and arrival["id"] not in seen, code)
        seen.add(arrival["id"])
        predecessor = arrival
        if "hold" in rule:
            hold = nodes.get(key(rule["hold"]))
            require(hold and hold["subject"] == arrival["subject"]
                    and arrival["id"] in hold["after"]
                    and hold["range"][0] == arrival["range"][1]
                    and hold["expect"] == hold["destination"] == arrival["destination"]
                    and any(row["event"] == hold["id"] and row["kind"] == "hold"
                            for row in brief.get("rhythm", [])), code)
            predecessor = hold
        require(response["subject"] == arrival["subject"]
                and predecessor["id"] in response["after"]
                and response["range"][0] == predecessor["range"][1]
                and response["expect"] == predecessor["destination"], code)
        performance = response.get("performance", {})
        facing, gaze = performance.get("facing", {}), performance.get("gaze", {})
        require(all(spec.get("target") == rule["target"] and spec.get("marker") == rule["marker"]
                    for spec in (facing, gaze)), code)
        start, end = response["range"]
        turn, budget = facing["turn_frames"], rule["maximum_turn_frames"]
        require(type(budget) is int and 0 <= turn <= budget and start + turn < end
                and gaze.get("range", response["range"]) == [start + turn, end], code)


def validate_equipment(brief, world, nodes, entities, assets):
    from urllib.parse import urlsplit

    def slot(reference):
        fields(reference,"entity marker")
        entity, marker = reference["entity"],reference["marker"]
        require(entity in entities and isinstance(marker,str) and any(p.get("role") == marker
                for p in assets[entities[entity]["asset"]]["parts"]),"DAG_EQUIPMENT_SLOT")

    rows=world.get("columns",[])
    require(isinstance(rows,list),"DAG_EQUIPMENT_COLUMN")
    for row in rows:
        fields(row,"entity marker bottom_z width depth color")
        slot({key:row[key] for key in ("entity","marker")})
        number(row["bottom_z"],-100,100)
        number(row["width"],.005,2)
        number(row["depth"],.005,1)
        require(all(0 <= item <= 1 for item in vector(row["color"])),"DAG_ASSET_COLOR")
    if "equipment" not in brief:
        return
    require("causality" in brief,"DAG_EQUIPMENT_WITNESS")
    equipment=brief["equipment"]
    fields(equipment,"mode setting devices mounts")
    require(equipment["mode"] in ("grounded","fictional","stylized")
            and isinstance(equipment["setting"],str) and equipment["setting"].strip(),
            "DAG_EQUIPMENT_SETTING")
    devices=equipment["devices"]
    require(isinstance(devices,list) and devices,"DAG_EQUIPMENT_DEVICE")
    seen=set()
    for device in devices:
        optional_fields(device,"entity family markers evidence explanation",{"reference"})
        entity=device["entity"]
        require(entity not in seen and isinstance(device["family"],str) and device["family"].strip()
                and isinstance(device["explanation"],str) and device["explanation"].strip(),
                "DAG_EQUIPMENT_DEVICE")
        seen.add(entity)
        markers=device["markers"]
        require(isinstance(markers,list) and markers,"DAG_EQUIPMENT_SLOT")
        for marker in markers:
            slot({"entity":entity,"marker":marker})
        if equipment["mode"]=="grounded" or "reference" in device:
            link=urlsplit(device.get("reference",""))
            require(link.scheme=="https" and link.hostname and link.username is None
                    and link.password is None,"DAG_EQUIPMENT_REFERENCE")
        evidence=device["evidence"]
        require(isinstance(evidence,list) and evidence and all(event in nodes
                and nodes[event].get("performance",{}).get("reveal") for event in evidence),
                "DAG_EQUIPMENT_WITNESS")
    mounts=equipment["mounts"]
    require(isinstance(mounts, list), "DAG_EQUIPMENT_MOUNT")
    if equipment["mode"] == "grounded":
        require(bool(mounts), "DAG_EQUIPMENT_MOUNT")
    for mount in mounts:
        fields(mount,"from to maximum_gap")
        slot(mount["from"])
        slot(mount["to"])
        require(mount["from"]!=mount["to"],"DAG_EQUIPMENT_MOUNT")
        number(mount["maximum_gap"],.001,1)

def rhythm_gaps(brief, nodes):
    intervals = sorted(node["range"] for node in nodes if node.get("performance", {}).get("reveal"))
    end = 0
    gaps = []
    for left, right in intervals:
        if left > end:
            gaps.append([end, left])
        end = max(end, right)
    if end < brief["frames"]:
        gaps.append([end, brief["frames"]])
    return gaps


def validate_rhythm(brief, nodes, ancestry):
    if "rhythm" not in brief:
        return
    rhythm = brief["rhythm"]
    require(isinstance(rhythm, list) and rhythm, "DAG_RHYTHM_REQUIRED")
    cursor = 0
    revealed = set()
    seen_reveals = set()
    used = set()
    for row in rhythm:
        optional_fields(row, "range event kind reason", {"payoff"})
        start, end = span(row["range"], brief["frames"])
        event = row["event"]
        require(event in nodes and event not in used and start == cursor, "DAG_RHYTHM_COVERAGE")
        cursor = end
        used.add(event)
        node = nodes[event]
        reveal = node.get("performance", {}).get("reveal")
        require(reveal and node["range"] == row["range"], "DAG_RHYTHM_WITNESS_REQUIRED")
        require(isinstance(row["reason"], str) and row["reason"].strip(), "DAG_RHYTHM_REASON")
        cue = (reveal["target"], reveal["marker"])
        kind = row["kind"]
        require(kind in {"reveal", "progress", "hold"}, "DAG_RHYTHM_KIND")
        require(reveal["minimum_frames"] <= end-start, "DAG_RHYTHM_WITNESS_REQUIRED")
        if kind == "progress":
            require(reveal["target"] == node["subject"] and
                    math.dist(node["expect"], node["destination"]) > .005, "DAG_RHYTHM_NO_PROGRESS")
        if kind == "reveal":
            state = tuple(sorted(key for key, prior in nodes.items() if prior["subject"] == reveal["target"]
                                 and prior["range"][1] <= start and prior["expect"] != prior["destination"]))
            observed = (cue, node["subject"], state)
            require(observed not in seen_reveals and end-start <= 2 * reveal["minimum_frames"],
                    "DAG_RHYTHM_REVEAL_PADDED")
            seen_reveals.add(observed)
        if kind == "hold":
            payoff = row.get("payoff")
            require(cue in revealed and payoff in nodes and event in ancestry[payoff]
                    and nodes[payoff].get("performance", {}).get("reveal")
                    and math.dist(nodes[payoff]["expect"], nodes[payoff]["destination"]) > .005,
                    "DAG_RHYTHM_HOLD_WITHOUT_PAYOFF")
        else:
            require("payoff" not in row, "DAG_RHYTHM_KIND")
        revealed.add(cue)
    require(cursor == brief["frames"], "DAG_RHYTHM_COVERAGE")


def validate_carries(nodes, ancestry):
    for event, node in nodes.items():
        carry = node.get("performance", {}).get("carry")
        if not carry:
            continue
        previous = [nodes[p] for p in ancestry[event] if nodes[p]["subject"] == node["subject"]]
        prior = max(previous, key=lambda row: row["range"][1]) if previous else None
        if prior and prior.get("performance", {}).get("carry") == carry:
            require(prior["range"][1] == node["range"][0], "DAG_CARRY_DISCONTINUITY")
            continue
        contacts = [nodes[p] for p in ancestry[event] if nodes[p]["subject"] == carry["holder"]]
        require(any(contact["range"][1] == node["range"][0]
                    and contact.get("performance", {}).get("contact", {}).get("target") == node["subject"]
                    and contact["performance"]["contact"]["source"] == carry["grip"]
                    and contact["performance"]["contact"]["marker"] == carry["marker"]
                    for contact in contacts), "DAG_CARRY_WITHOUT_CONTACT")

def compile_graph(admission, takes, prior=None, changed=None):
    nodes = admission["nodes"]
    ids = {node["id"] for node in nodes}
    require(isinstance(takes, dict) and takes.keys() == ids, "DAG_OBLIGATION_MISSING")
    previous = prior or {}
    references = admission["brief"].get("production_references")
    result = {}
    affected = set()
    for node in nodes:
        identifier = node["id"]
        fields(takes[identifier], "endpoint")
        endpoint = vector(takes[identifier]["endpoint"])
        if not changed or identifier == changed or any(p in affected for p in node["after"]):
            affected.add(identifier)
            record = {"node": node, "endpoint": endpoint,
                      "parents": {p: result[p]["node_digest"] for p in node["after"]}}
            if references:
                record["production_references"] = references
            result[identifier] = seal(record, "node_digest")
        else:
            kept = previous[identifier]
            require(kept["node"] == node and kept["endpoint"] == endpoint
                    and seal(kept, "node_digest") == kept, "DAG_REPAIR_SPILLOVER")
            result[identifier] = kept
    return result, affected


def measurement_scope(compiled, edited, causality=None):
    """Include scene readers whose measured geometry may change after an edit."""
    if not edited:
        return set()
    first_change = min(compiled[event]["node"]["range"][0] for event in edited)
    readers = set()
    for event, record in compiled.items():
        node = record["node"]
        performance = node.get("performance", {})
        if node["range"][1] > first_change and {"contact", "carry", "gaze", "reveal", "facing"} & performance.keys():
            readers.add(event)
    if causality:
        # Every visual result shares evaluated world geometry with equipment and cast witnesses.
        witnesses = {causality["conclusion"]["event"]}
        for mechanism in causality["mechanisms"]:
            witnesses.update((mechanism["stroke"], mechanism["effect"]))
        witnesses.update(row["event"] for row in causality["exchanges"])
        witnesses.update(row[key] for row in causality.get("revisits", []) for key in ("departure","return"))
        witnesses.update(row["event"] for row in causality["conclusion"]["participants"].values()
                         if row["mode"] == "exit")
        readers |= {event for event in witnesses if compiled[event]["node"]["range"][1] > first_change}
    return readers | edited
