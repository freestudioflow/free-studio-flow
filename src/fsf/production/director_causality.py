"""Validate observable equipment and cast obligations in a sealed story DAG."""
import math

from fsf.production.director_compile import fields, require, vector


def options(row, required, optional):
    require(isinstance(row, dict), "DIRECTOR_FIELDS")
    fields({key: value for key, value in row.items() if key not in optional}, required)


def positive(value, maximum=100):
    require(type(value) in (int, float) and math.isfinite(value) and 0 < value <= maximum,
            "DAG_CAUSALITY_VALUE")


def validate(brief, nodes, ancestry, entities, assets, world=None):
    contract = brief.get("causality")
    if "causality" not in brief:
        return
    options(contract, "cast mechanisms exchanges conclusion",
            {"revisits", "coordination", "visual_windows", "visible_cause_chains", "visible_waits"})
    cast = contract["cast"]
    require(isinstance(cast, list) and len(set(cast)) == len(cast)
            and set(cast) <= entities.keys(), "DAG_CAST_UNACCOUNTED")

    def marker(entity, role):
        require(isinstance(role, str) and entity in entities and any(part.get("role") == role
                for part in assets[entities[entity]["asset"]]["parts"]), "DAG_CAUSALITY_MARKER")

    def reference(reference):
        fields(reference, "entity marker")
        marker(reference["entity"], reference["marker"])

    def witnessed(event):
        require(event in nodes and nodes[event].get("performance", {}).get("reveal"),
                "DAG_CAUSALITY_WITNESS")
        return nodes[event]

    def moving(node):
        return math.dist(node["expect"], node["destination"]) > .005

    effects = set()
    strokes = set()
    mechanisms = contract["mechanisms"]
    require(isinstance(mechanisms, list), "DAG_CAUSALITY_VALUE")
    for item in mechanisms:
        options(item, "operation stroke effect axis minimum_travel guide", {"links", "held", "trigger"})
        driver, stroke, effect = (item[key] for key in ("operation", "stroke", "effect"))
        require(driver in nodes and stroke in nodes and effect in nodes
                and driver in ancestry[stroke] and stroke in ancestry[effect], "DAG_CAUSALITY_EDGE")
        contact = witnessed(driver)["performance"].get("contact", {})
        actuator = witnessed(stroke)
        consequence = witnessed(effect)
        trigger = item.get("trigger","contact")
        if trigger == "contact":
            valid_trigger = nodes[driver]["subject"] in cast and contact.get("target") == actuator["subject"]
        else:
            signal = witnessed(driver)
            valid_trigger = (trigger == "signal" and moving(signal)
                             and signal["performance"]["reveal"]["target"] == signal["subject"])
        require(valid_trigger and stroke not in strokes and effect not in effects, "DAG_CAUSALITY_ACTUATION")
        require(actuator["subject"] != consequence["subject"] and moving(actuator) and moving(consequence)
                and consequence["performance"]["reveal"]["target"] == consequence["subject"],
                "DAG_CAUSALITY_EFFECT")
        axis = vector(item["axis"])
        require(abs(math.sqrt(sum(x*x for x in axis))-1) <= .0001, "DAG_CAUSALITY_AXIS")
        positive(item["minimum_travel"])
        guide = item["guide"]
        fields(guide, "entity marker moving_marker maximum_offset")
        marker(guide["entity"], guide["marker"])
        marker(actuator["subject"], guide["moving_marker"])
        require(guide["entity"] != actuator["subject"]
                and all(node["subject"] != guide["entity"] or not moving(node) for node in nodes.values()),
                "DAG_CAUSALITY_GUIDE")
        positive(guide["maximum_offset"], 1)
        for link in item.get("links", []):
            fields(link, "from to maximum_gap")
            reference(link["from"])
            reference(link["to"])
            require(link["from"] != link["to"], "DAG_CAUSALITY_LINK")
            positive(link["maximum_gap"], 1)
        if "held" in item:
            held = item["held"]
            fields(held, "entity marker maximum_travel")
            marker(held["entity"], held["marker"])
            positive(held["maximum_travel"], 1)
        strokes.add(stroke)
        effects.add(effect)

    windows = contract.get("visual_windows", [])
    require(isinstance(windows, list), "DAG_VISUAL_WINDOW")
    exchanges = contract["exchanges"]
    require(isinstance(exchanges, list), "DAG_CAUSALITY_VALUE")
    connected = set()
    for exchange in exchanges:
        options(exchange, "event giver receiver object before after", {"custody_windows", "readable_handoff"})
        event, before, after = (exchange[key] for key in ("event", "before", "after"))
        giver, receiver, item = (exchange[key] for key in ("giver", "receiver", "object"))
        require(event in nodes and before in nodes and after in nodes and giver != receiver
                and giver in cast and receiver in cast and item not in cast, "DAG_INTERACTION_BINDING")
        incoming, outgoing = nodes[before], nodes[after]
        first = incoming.get("performance", {}).get("carry", {})
        second = outgoing.get("performance", {}).get("carry", {})
        receiver_event = witnessed(event)
        contact = receiver_event.get("performance", {}).get("contact", {})
        require(receiver_event["subject"] == receiver and contact.get("target") == item
                and receiver_event["performance"]["reveal"]["target"] == item
                and incoming["subject"] == outgoing["subject"] == item
                and first.get("holder") == giver and second.get("holder") == receiver
                and contact.get("marker") == second.get("marker")
                and incoming["range"][0] <= contact["frame"] < incoming["range"][1]
                and incoming["range"][1] == outgoing["range"][0]
                and event in ancestry[after], "DAG_INTERACTION_BINDING")
        if "custody_windows" in exchange:
            phases = exchange["custody_windows"]
            fields(phases, "before after")
            for phase, owner in (("before", giver), ("after", receiver)):
                phase_event = phases[phase]
                phase_node = witnessed(phase_event)
                require(phase_node["subject"] == item
                        and phase_node.get("performance", {}).get("carry", {}).get("holder") == owner,
                        "DAG_CUSTODY_WITNESS")
                same_chain = (phase_event == before or phase_event in ancestry[before]) if phase == "before" else (
                    phase_event == after or after in ancestry[phase_event])
                require(same_chain, "DAG_CUSTODY_WITNESS")
                left, right = (phase_node, incoming) if phase == "before" else (outgoing, phase_node)
                for between in nodes.values():
                    if (between["subject"] == item and left["range"][0] <= between["range"][0]
                            and between["range"][1] <= right["range"][1]):
                        require(between.get("performance", {}).get("carry", {}).get("holder") == owner,
                                "DAG_CUSTODY_WITNESS")
                qualified = False
                for window in contract.get("visual_windows", []):
                    if window.get("event") != phase_event or "anchor_frame" not in window:
                        continue
                    anchor = window["anchor_frame"]
                    if type(anchor) is not int:
                        continue
                    side = anchor < contact["frame"] if phase == "before" else anchor >= outgoing["range"][0]
                    visible = {target.get("entity") for target in window.get("targets", [])}
                    qualified |= side and {owner, item} <= visible
                require(qualified, "DAG_CUSTODY_WITNESS")
        if "readable_handoff" in exchange:
            phases = exchange["readable_handoff"]
            fields(phases, "reach release retain")
            transfer = outgoing["range"][0]
            for phase in ("reach", "release", "retain"):
                index = phases[phase]
                require(type(index) is int and 0 <= index < len(windows), "DAG_HANDOFF_READABILITY")
                window = windows[index]
                require(isinstance(window, dict) and isinstance(window.get("targets"), list),
                        "DAG_HANDOFF_READABILITY")
                anchor = window.get("anchor_frame")
                targets = set()
                for target in window["targets"]:
                    fields(target, "entity marker minimum_screen_span")
                    marker(target["entity"], target["marker"])
                    targets.add((target["entity"], target["marker"]))
                item_face = (item, receiver_event["performance"]["reveal"]["marker"])
                hands = {(giver, first["grip"]), (receiver, second["grip"])}
                if phase == "reach":
                    valid = window["event"] == event and type(anchor) is int and anchor < contact["frame"]
                else:
                    valid = window["event"] == after and type(anchor) is int and anchor >= transfer
                required = hands if phase != "retain" else {(receiver, second["grip"])}
                require(valid and item_face in targets and required <= targets
                        and "scale_limit" in window, "DAG_HANDOFF_READABILITY")
            require(windows[phases["release"]]["anchor_frame"] < windows[phases["retain"]]["anchor_frame"],
                    "DAG_HANDOFF_READABILITY")
        connected.update((giver, receiver))

    conclusion = contract["conclusion"]
    options(conclusion, "event results participants", {"distinct_responses"})
    event = conclusion["event"]
    final = witnessed(event)
    results = conclusion["results"]
    require(isinstance(results, list) and results and set(results) <= ancestry[event]
            and effects <= set(results) and all(nodes[result].get("performance", {}).get("reveal") for result in results),
            "DAG_CONCLUSION_RESULT")
    require(final["range"][1] == brief["frames"], "DAG_CONCLUSION_TERMINAL")
    participants = conclusion["participants"]
    require(isinstance(participants, dict) and participants.keys() == set(cast), "DAG_CAST_UNACCOUNTED")
    outcome_targets = {nodes[result]["subject"] for result in results}
    require(final["performance"]["reveal"]["target"] in outcome_targets, "DAG_CONCLUSION_RESULT")
    for actor, row in participants.items():
        require(isinstance(row, dict), "DIRECTOR_FIELDS")
        if row.get("mode") == "present":
            fields(row, "mode marker response")
            marker(actor, row["marker"])
            response = nodes.get(row["response"], {})
            performance = response.get("performance", {})
            target = (performance.get("gaze") or performance.get("contact") or {}).get("target")
            require(response.get("subject") == actor and target in (outcome_targets | set(cast)) - {actor}
                    and all(nodes[result]["range"][1] <= response["range"][0] for result in results),
                    "DAG_CONCLUSION_RESPONSE")
            if target in cast:
                connected.update((actor, target))
        else:
            fields(row, "mode event marker destination")
            require(row["mode"] == "exit", "DAG_CAST_UNACCOUNTED")
            marker(actor, row["marker"])
            destination = row["destination"]
            fields(destination, "entity marker maximum_distance")
            marker(destination["entity"], destination["marker"])
            positive(destination["maximum_distance"])
            departure = witnessed(row["event"])
            require(departure["subject"] == actor and departure["range"][1] <= final["range"][0]
                    and moving(departure) and all(other["range"][0] < departure["range"][1]
                        for other in nodes.values() if other["subject"] == actor), "DAG_CAST_EXIT")
    coordination = contract.get("coordination", [])
    require(isinstance(coordination,list), "DAG_INTERACTION_BINDING")
    for interaction in coordination:
        fields(interaction,"cue response")
        cue, response = interaction["cue"], interaction["response"]
        observed = witnessed(cue)
        require(response in nodes and cue in ancestry[response], "DAG_INTERACTION_BINDING")
        answer = nodes[response]
        performance = answer.get("performance", {})
        target = (performance.get("gaze") or performance.get("contact") or {}).get("target")
        require(observed["subject"] in cast and answer["subject"] in cast and observed["subject"] != answer["subject"]
                and target in {observed["subject"],observed["performance"]["reveal"]["target"]},
                "DAG_INTERACTION_BINDING")
        connected.update((observed["subject"],answer["subject"]))
    require(len(cast) < 2 or connected == set(cast), "DAG_INTERACTION_MISSING")

    for window in windows:
        options(window, "event minimum_frames targets",
                {"anchor_frame", "minimum_center_separation", "scale_limit", "sample_visible_surface", "exclude"})
        require(type(window.get("sample_visible_surface", False)) is bool, "DAG_VISUAL_WINDOW")
        start, end = witnessed(window["event"])["range"]
        count = window["minimum_frames"]
        require(type(count) is int and 0 < count <= end-start, "DAG_VISUAL_WINDOW")
        anchor = window.get("anchor_frame", start)
        require(type(anchor) is int and start <= anchor < end, "DAG_VISUAL_WINDOW")
        if "minimum_center_separation" in window:
            positive(window["minimum_center_separation"], 1)
        if "scale_limit" in window:
            limit = window["scale_limit"]
            fields(limit, "frames maximum_ratio")
            require(type(limit["frames"]) is int and 0 < limit["frames"] < end-start,
                    "DAG_FOCUS_SCALE")
            positive(limit["maximum_ratio"])
            require(limit["maximum_ratio"] > 1, "DAG_FOCUS_SCALE")
        targets = window["targets"]
        require(isinstance(targets, list) and targets, "DAG_VISUAL_WINDOW")
        pairs = set()
        for target in targets:
            fields(target, "entity marker minimum_screen_span")
            marker(target["entity"], target["marker"])
            positive(target["minimum_screen_span"], 1)
            pairs.add((target["entity"], target["marker"]))
        require(len(pairs) == len(targets), "DAG_VISUAL_WINDOW")
        excluded = window.get("exclude", [])
        require(isinstance(excluded, list), "DAG_VISUAL_WINDOW")
        for reference_row in excluded:
            reference(reference_row)
            require((reference_row["entity"], reference_row["marker"]) not in pairs, "DAG_VISUAL_WINDOW")

    if "distinct_responses" in conclusion:
        selected = conclusion["distinct_responses"]
        require(isinstance(selected, dict) and set(selected) ==
                {actor for actor, row in participants.items() if row["mode"] == "present"},
                "DAG_DISTINCT_RESPONSE")
        actions = []
        kinds = set()
        for actor, selection in selected.items():
            options(selection, "kind window", {"screen_axis"})
            kind, index = selection["kind"], selection["window"]
            event = participants[actor]["response"]
            axis = selection.get("screen_axis")
            signature = (kind, axis)
            require((axis is None or (kind == "gesture" and axis in ("horizontal", "vertical")))
                    and kind in ("nod", "gesture") and signature not in kinds
                    and type(index) is int and 0 <= index < len(windows), "DAG_DISTINCT_RESPONSE")
            kinds.add(signature)
            action = nodes[event]["performance"].get(kind)
            require(action, "DAG_DISTINCT_RESPONSE")
            start, end = action["frame"], action["frame"] + action["frames"]
            window = windows[index]
            slot = action["sensor" if kind == "nod" else "marker"]
            require(window["event"] == event and start <= window.get("anchor_frame", -1) < end
                    and any(target["entity"] == actor and target["marker"] == slot for target in window["targets"]),
                    "DAG_DISTINCT_RESPONSE")
            actions.append((start, end))
        ordered = sorted(actions)
        require(all(left[1] <= right[0] for left, right in zip(ordered, ordered[1:])), "DAG_DISTINCT_RESPONSE")

    chains = contract.get("visible_cause_chains", [])
    require(isinstance(chains, list), "DAG_VISIBLE_CAUSE")
    for chain in chains:
        require(isinstance(chain, list) and len(chain) >= 2, "DAG_VISIBLE_CAUSE")
        previous_event = None
        for step in chain:
            fields(step, "event window")
            event, index = step["event"], step["window"]
            node = witnessed(event)
            require(type(index) is int and 0 <= index < len(windows), "DAG_VISIBLE_CAUSE")
            window = windows[index]
            cue = node["performance"]["reveal"]
            targets = {(target["entity"], target["marker"]) for target in window["targets"]}
            require(window["event"] == event and len(targets) >= 2
                    and (cue["target"], cue["marker"]) in targets
                    and "anchor_frame" in window, "DAG_VISIBLE_CAUSE")
            if contact := node["performance"].get("contact"):
                lead = contact["frame"] - window["anchor_frame"]
                require(0 <= lead <= window["minimum_frames"]
                        and (node["subject"], contact["source"]) in targets
                        and (contact["target"], contact["marker"]) in targets, "DAG_VISIBLE_CAUSE")
            if previous_event is not None:
                require(previous_event in ancestry[event], "DAG_VISIBLE_CAUSE")
            previous_event = event

    waits = contract.get("visible_waits", [])
    require(isinstance(waits, list), "DAG_VISIBLE_WAIT")
    for wait in waits:
        options(wait, "watch prerequisite operation window", {"release_signal"})
        watch, prerequisite, operation = (wait[name] for name in ("watch", "prerequisite", "operation"))
        require(watch in nodes and prerequisite in nodes and operation in nodes
                and {watch, prerequisite} <= ancestry[operation], "DAG_VISIBLE_WAIT")
        gaze = nodes[watch].get("performance", {}).get("gaze", {})
        cue = witnessed(prerequisite)["performance"]["reveal"]
        before, after = gaze.get("range", nodes[watch]["range"])
        index = wait["window"]
        require(type(index) is int and 0 <= index < len(windows), "DAG_VISIBLE_WAIT")
        window = windows[index]
        actor = nodes[watch]["subject"]
        require(gaze and (gaze["target"], gaze["marker"]) == (cue["target"], cue["marker"])
                and actor == nodes[operation]["subject"] and window["event"] == prerequisite
                and before <= window.get("anchor_frame", -1) < after
                and after >= nodes[prerequisite]["range"][1]
                and any(t["entity"] == actor for t in window["targets"])
                and any((t["entity"], t["marker"]) == (cue["target"], cue["marker"])
                        for t in window["targets"]), "DAG_VISIBLE_WAIT")
        if "release_signal" in wait:
            signal = wait["release_signal"]
            fields(signal, "entity marker window")
            marker(signal["entity"], signal["marker"])
            signal_index = signal["window"]
            require(type(signal_index) is int and 0 <= signal_index < len(windows), "DAG_VISIBLE_WAIT")
            witness = windows[signal_index]
            require(witness["event"] == operation and any(
                (signal["entity"], signal["marker"]) == (t["entity"], t["marker"])
                for t in witness["targets"]), "DAG_VISIBLE_WAIT")
            assert world is not None
            transitions = [row for row in world.get("indicators", [])
                           if (row["entity"], row["marker"]) == (signal["entity"], signal["marker"])]
            unlock = [row for row in transitions if row["after"] == prerequisite]
            previous = [row for row in transitions if nodes[row["after"]]["range"][1]
                        < nodes[prerequisite]["range"][1]]
            require(len(unlock) == 1 and previous and math.dist(
                max(previous, key=lambda row: nodes[row["after"]]["range"][1])["color"],
                unlock[0]["color"]) >= .25, "DAG_VISIBLE_WAIT")

    revisits = contract.get("revisits", [])
    require(isinstance(revisits, list), "DAG_REVISIT_CONTRACT")
    for visit in revisits:
        fields(visit, "departure return anchor landmarks maximum_return_distance minimum_excursion")
        depart, arrive = visit["departure"], visit["return"]
        require(depart in nodes and arrive in nodes and depart in ancestry[arrive]
                and nodes[depart]["subject"] == nodes[arrive]["subject"] and nodes[depart]["subject"] in cast
                and moving(nodes[depart]) and moving(nodes[arrive]), "DAG_REVISIT_CONTRACT")
        anchors = visit["landmarks"]
        require(isinstance(anchors, list) and len(anchors) >= 2, "DAG_REVISIT_LANDMARKS")
        distinct = set()
        for landmark in [visit["anchor"], *anchors]:
            reference(landmark)
            entity = landmark["entity"]
            distinct.add((entity, landmark["marker"]))
            require(all(row["subject"] != entity or not moving(row) for row in nodes.values()),
                    "DAG_REVISIT_LANDMARK_MOVED")
        require(len(distinct) == len(anchors)+1, "DAG_REVISIT_LANDMARKS")
        positive(visit["maximum_return_distance"])
        positive(visit["minimum_excursion"])
        require(visit["minimum_excursion"] > visit["maximum_return_distance"], "DAG_REVISIT_CONTRACT")
