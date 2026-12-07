"""Stage story, physical rehearsal, and camera design in that order."""

import hmac
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from fsf.cli.director import file_sha
from fsf.core.edit_store import read_json
from fsf.production.contracts import key, seal
from fsf.production.director_compile import fields, require, span
from fsf.production.director_dag import admit, compile_graph

CAMERA_FINDINGS = {
    "DAG_BLENDER_FRAMING", "DAG_REVEAL_OCCLUDED", "DAG_RHYTHM_HOLD_CUE_LOST",
    "DAG_RHYTHM_NO_VISIBLE_PROGRESS", "DAG_INTERACTION_OUT_OF_FRAME",
    "DAG_VISUAL_WINDOW_UNREADABLE", "DAG_CONCLUSION_NOT_SHARED",
    "DAG_CAST_EXIT_UNSEEN", "DAG_REVISIT_NOT_ESTABLISHED",
}
DIAGNOSTIC_CAMERA = {"eye": [0, -16, 6], "focus": [0, 0, 1], "lens": 24}


def store(path, report):
    with path.open("x", encoding="utf-8") as stream:
        json.dump(report, stream, ensure_ascii=False, allow_nan=False)


def authorize(args, stage, parent, payload):
    authority = args.authority.read_bytes()
    require(len(authority) == 32, "DAG_AUTHORITY_INVALID")
    record = seal(dict(stage=stage, parent=parent, payload=payload), "workflow_digest")
    record["verifier_mac"] = hmac.digest(authority, record["workflow_digest"].encode(), "sha256").hex()
    return record


def verified(args, path, expected):
    record = read_json(path)
    require(record.get("stage") == expected, "DAG_WORKFLOW_ORDER")
    require(authorize(args, expected, record["parent"], record["payload"]) == record,
            "DAG_WORKFLOW_AUTHORITY")
    return record


def story(raw):
    fields(raw, "title frames fps beats")
    require(isinstance(raw["title"], str) and raw["title"].strip()
            and type(raw["frames"]) is int and 1 <= raw["frames"] <= 14400
            and raw["fps"] == 24, "DAG_WORKFLOW_STORY")
    require(isinstance(raw["beats"], list) and raw["beats"], "DAG_WORKFLOW_STORY")
    ids, events, cursor = set(), set(), 0
    for beat in raw["beats"]:
        fields(beat, "id range objective reveal events dialogue")
        label = key(beat["id"])
        left, right = span(beat["range"], raw["frames"])
        require(left == cursor and label not in ids
                and all(isinstance(beat[k], str) and beat[k].strip() for k in ("objective", "reveal")),
                "DAG_WORKFLOW_STORY")
        ids.add(label)
        cursor = right
        require(isinstance(beat["events"], list) and beat["events"], "DAG_WORKFLOW_STORY")
        for event in beat["events"]:
            require(key(event) not in events, "DAG_WORKFLOW_STORY")
            events.add(event)
        require(isinstance(beat["dialogue"], list), "DAG_WORKFLOW_DIALOGUE")
        for line in beat["dialogue"]:
            fields(line, "event speaker text frame")
            require(line["event"] in beat["events"] and key(line["speaker"])
                    and isinstance(line["text"], str) and line["text"].strip()
                    and type(line["frame"]) is int and left <= line["frame"] < right,
                    "DAG_WORKFLOW_DIALOGUE")
    require(cursor == raw["frames"], "DAG_WORKFLOW_STORY")
    return raw


def physical_inputs(story_doc, proposal, takes):
    fields(proposal, "brief assets entities world nodes")
    require("camera" not in proposal["world"], "DAG_CAMERA_BEFORE_ACTION")
    brief = proposal["brief"]
    require(all(brief[k] == story_doc[k] for k in ("title", "frames", "fps")), "DAG_WORKFLOW_STORY_CHANGED")
    by_id = {node["id"]:node for node in proposal["nodes"]}
    require(set(by_id) == {event for beat in story_doc["beats"] for event in beat["events"]},
            "DAG_WORKFLOW_ACTION_COVERAGE")
    for beat in story_doc["beats"]:
        lo, hi = beat["range"]
        for event in beat["events"]:
            start = by_id[event]["range"][0]
            require(lo <= start < hi, "DAG_WORKFLOW_ACTION_COVERAGE")
        for line in beat["dialogue"]:
            node = by_id[line["event"]]
            cast = brief.get("causality", {}).get("cast", proposal["entities"])
            require(line["speaker"] in cast and node["range"][0] <= line["frame"] < node["range"][1],
                    "DAG_WORKFLOW_DIALOGUE")
    diagnostic = {**proposal, "world": {**proposal["world"], "camera": DIAGNOSTIC_CAMERA}}
    admission = admit(diagnostic)
    compiled, _ = compile_graph(admission, takes)
    return admission, compiled


def run(args, blender):
    raw = read_json(args.input)
    if args.operation == "lock-story":
        return authorize(args, "story", None, story(raw))
    if args.operation == "rehearse-action":
        first = verified(args, args.story, "story")
        takes = read_json(args.takes)
        admission, compiled = physical_inputs(first["payload"], raw, takes)
        args.out.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix=".rehearse-", dir=args.out.parent) as path:
            scratch = Path(path)
            blender(args, dict(admission=admission, compiled=compiled, affected=sorted(compiled)),
                    scratch, scratch, "verify")
            observed = read_json(scratch/"measurements.json")
        require(observed.keys() == compiled.keys() and all(
            observed[k]["node_digest"] == compiled[k]["node_digest"] for k in observed),
            "DAG_OBSERVATION_BINDING")
        rejected = {event: remaining for event, info in observed.items()
                    if (remaining := sorted(set(info["findings"])-CAMERA_FINDINGS))}
        result = dict(story=first["payload"], proposal=raw, takes=takes,
                      verifier=dict(blender_sha256=file_sha(args.blender),
                          worker_sha256=file_sha(Path(__file__).resolve().parents[1]/"runtime"/"director_dag_blender.py")),
                      findings=rejected,
                      observed=observed, framing="deferred")
        return authorize(args, "action_blocked" if rejected else "action", first["workflow_digest"], result)
    second = verified(args, args.action, "action")
    fields(raw, "action_digest camera coverage")
    require(raw["action_digest"] == second["workflow_digest"], "DAG_WORKFLOW_STALE_ACTION")
    payload = second["payload"]
    proposal = payload["proposal"]
    by_id = {node["id"]:node for node in proposal["nodes"]}
    beats = {beat["id"]:beat for beat in payload["story"]["beats"]}
    require(isinstance(raw["coverage"], list) and raw["coverage"], "DAG_WORKFLOW_CAMERA_COVERAGE")
    cursor, seen = 0, set()
    for cue in raw["coverage"]:
        fields(cue, "range beat event intent")
        left, right = span(cue["range"], proposal["brief"]["frames"])
        require(left == cursor and cue["beat"] in beats and cue["event"] in beats[cue["beat"]]["events"]
                and isinstance(cue["intent"], str) and cue["intent"].strip(), "DAG_WORKFLOW_CAMERA_COVERAGE")
        beat_start, beat_end = beats[cue["beat"]]["range"]
        require(beat_start <= left < right <= beat_end, "DAG_WORKFLOW_CAMERA_COVERAGE")
        start, end = by_id[cue["event"]]["range"]
        require(left < end and start < right, "DAG_WORKFLOW_CAMERA_COVERAGE")
        cursor = right
        seen.add(cue["beat"])
    require(cursor == proposal["brief"]["frames"] and seen == beats.keys(), "DAG_WORKFLOW_CAMERA_COVERAGE")
    proposal = {**proposal, "world": {**proposal["world"], "camera": raw["camera"]}}
    admission = admit(proposal)
    return authorize(args,"camera",second["workflow_digest"],dict(
        proposal=proposal,admission=admission,takes=payload["takes"],coverage=raw["coverage"],
        verifier=payload["verifier"]))
