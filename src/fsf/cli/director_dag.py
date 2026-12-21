"""Local trusted entry points for approving, compiling and repairing director DAGs."""
import argparse
import hmac
import json
from pathlib import Path
import secrets
import shutil
import subprocess
from tempfile import TemporaryDirectory

from fsf.cli.director import file_sha, preview_egl_failure, preview_egl_steps
from fsf.core.edit_store import read_json
from fsf.production.contracts import publish, seal
from fsf.production.director_compile import fields, require
from fsf.production.director_dag import SUPPORTED, admit, compile_graph, measurement_scope, rhythm_gaps


def blender(args, request, scratch, out, mode):
    request_path = scratch / "request.json"
    request_path.write_text(json.dumps({**request, "mode": mode}, allow_nan=False), encoding="utf-8")
    worker = Path(__file__).resolve().parents[1] / "runtime" / "director_dag_blender.py"
    log_path = out / f"blender-{mode}.log"
    try:
        with log_path.open("wb") as log:
            subprocess.run([str(args.blender.resolve(strict=True)), "--background", "--factory-startup",
                "--disable-autoexec", "--python-exit-code", "1", "--python", str(worker), "--",
                str(request_path), str(scratch)], check=True, stdout=log, stderr=subprocess.STDOUT, timeout=3600 if mode == "preview" else 900)
    except subprocess.CalledProcessError:
        if mode == "preview" and preview_egl_failure(log_path):
            require(False, "DAG_PREVIEW_EGL_UNAVAILABLE")
        raise


def run(args):
    authority = args.authority.read_bytes()
    require(len(authority) == 32, "DAG_AUTHORITY_INVALID")
    worker = Path(__file__).resolve().parents[1] / "runtime" / "director_dag_blender.py"
    verifier = {"worker_sha256": file_sha(worker), "blender_sha256": file_sha(args.blender)}
    proposal = read_json(args.proposal)
    admission = admit(proposal)
    require(admission == read_json(args.admission), "DAG_ADMISSION_CHANGED")
    takes = read_json(args.takes)
    if args.workflow:
        from fsf.cli.director_workflow import verified
        require(not args.patch, "DAG_WORKFLOW_REHEARSE_AGAIN")
        locked = verified(args, args.workflow, "camera")["payload"]
        require((proposal, admission, takes) == (locked["proposal"], locked["admission"], locked["takes"]),
                "DAG_WORKFLOW_STALE_ACTION")
        require(locked["verifier"] == verifier, "DAG_WORKFLOW_REHEARSE_AGAIN")
    old_nodes, old_observations, changed = None, {}, None
    if args.prior:
        receipt = read_json(args.prior)
        patch = read_json(args.patch)
        fields(patch, "expect node endpoint")
        signature = receipt.pop("verifier_mac", None)
        require(isinstance(signature, str) and hmac.compare_digest(signature,
                hmac.digest(authority, receipt["receipt_digest"].encode(), "sha256").hex()),
                "DAG_RECEIPT_AUTHORITY")
        require(seal(receipt, "receipt_digest") == receipt and receipt["receipt_digest"] == patch["expect"]
                and receipt["admission_digest"] == admission["admission_digest"]
                and receipt.get("verifier") == verifier, "DAG_REPAIR_CAS")
        old_nodes, old_observations = receipt["nodes"], receipt["observations"]
        require(compile_graph(admission, takes)[0] == old_nodes, "DAG_REPAIR_CAS")
        changed = patch["node"]
        require(changed in old_observations and old_observations[changed]["findings"], "DAG_REPAIR_SCOPE")
        takes = {**takes, changed: {"endpoint": patch["endpoint"]}}
    compiled, affected = compile_graph(admission, takes, old_nodes, changed)
    measured = measurement_scope(compiled, affected, admission["brief"].get("causality"))
    out = args.out.resolve()
    out.mkdir()
    movie = None
    with TemporaryDirectory(prefix=".director-dag-", dir=out) as work:
        scratch = Path(work)
        request = dict(admission=admission, compiled=compiled, affected=sorted(measured))
        blender(args, request, scratch, out, "verify")
        fresh = read_json(scratch/"measurements.json")
        require(fresh.keys() == measured and all(fresh[k]["node_digest"] == compiled[k]["node_digest"]
                for k in fresh), "DAG_OBSERVATION_BINDING")
        observations = {**{k:v for k,v in old_observations.items() if k not in measured}, **fresh}
        require(observations.keys() == compiled.keys(), "DAG_OBSERVATION_MISSING")
        accepted = not any(result["findings"] for result in observations.values())
        if accepted and args.preview:
            encoder = shutil.which("ffmpeg")
            require(encoder, "DAG_FFMPEG_REQUIRED")
            blender(args, request, scratch, out, "preview")
            temp = scratch/"preview.mp4"
            fps = admission["world"].get("look", {}).get("fps",12)
            subprocess.run([encoder, "-v", "error", "-framerate", str(fps), "-i", str(scratch/"frames"/"%06d.png"),
                 "-c:v", "libx264", "-threads", "2", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(temp)],
                 check=True, timeout=180)
            subprocess.run([encoder, "-v", "error", "-xerror", "-i", str(temp), "-f", "null", "-"],
                           check=True, timeout=90)
            temp.replace(out/"preview.mp4")
            movie = dict(path="preview.mp4", sha256=file_sha(out/"preview.mp4"))
    receipt = seal(dict(status="local_dag_passed" if accepted else "blocked",
        admission_digest=admission["admission_digest"], verifier=verifier, nodes=compiled, observations=observations,
        recomputed=sorted(affected), remeasured=sorted(measured), reused=sorted(compiled.keys()-measured), preview=movie, dispatches=0),
        "receipt_digest")
    receipt["verifier_mac"] = hmac.digest(authority, receipt["receipt_digest"].encode(), "sha256").hex()
    publish(out/"receipt.json", receipt)
    print(json.dumps(dict(status=receipt["status"], receipt=str(out/"receipt.json"))))
    return 0 if accepted else 2


def require_visual_windows(receipt):
    causality = receipt["brief"].get("causality", {})
    windows = causality.get("visual_windows", [])
    require(bool(windows), "DAG_VISUAL_WINDOW_REQUIRED")
    nodes = {node["id"]: node for node in receipt["nodes"]}
    for exchange in causality["exchanges"]:
        required = {exchange[key] for key in ("giver", "receiver", "object")}
        contact_frame = nodes[exchange["event"]]["performance"]["contact"]["frame"]
        require(any(window["event"] == exchange["event"] and window.get("anchor_frame") == contact_frame and required <= {
            target["entity"] for target in window["targets"]} for window in windows),
            "DAG_VISUAL_EXCHANGE_REQUIRED")
    conclusion = causality["conclusion"]
    outcomes = {nodes[event]["subject"] for event in conclusion["results"]}
    for actor, participant in conclusion["participants"].items():
        if participant["mode"] != "present":
            continue
        response = nodes[participant["response"]]
        performance = response.get("performance", {})
        gesture = performance.get("gesture")
        action = gesture or performance.get("nod")
        candidates = ({target["entity"] for target in window["targets"]} for window in windows
                      if window["event"] == participant["response"]
                      and (gesture is None or any(target["entity"] == actor
                          and target["marker"] == gesture["marker"] for target in window["targets"]))
                      and (action is None or window.get("anchor_frame") == action["frame"] + action["frames"]//2))
        require(any(actor in targets and outcomes & targets for targets in candidates),
                "DAG_VISUAL_CONFIRMATION_REQUIRED")


def main(argv):
    parser = argparse.ArgumentParser(prog="fsf director dag")
    ops = parser.add_subparsers(dest="operation", required=True)
    ops.add_parser("describe")
    init = ops.add_parser("init-authority", help="Create a private operator-side local receipt key")
    init.add_argument("--out", type=Path, required=True)
    approval = ops.add_parser("admit", help="Validate and seal script, asset and DAG proposal")
    approval.add_argument("proposal", type=Path)
    approval.add_argument("--out", type=Path, required=True)
    approval.add_argument("--require-equipment", action="store_true",
                          help="Require a grounded or declared fictional equipment contract")
    approval.add_argument("--require-revisit", action="store_true",
                          help="Require a sealed round trip with invariant landmarks")
    approval.add_argument("--require-causality", action="store_true",
                          help="Require observable equipment, cast and ending obligations")
    approval.add_argument("--require-rhythm", action="store_true",
                          help="Require gap-free, witnessed story pacing in the sealed brief")
    approval.add_argument("--require-visual-windows", action="store_true",
                          help="Require joint framing witnesses for exchanges and confirmations")
    media = ops.add_parser("review-media", help="Verify visual and timed audio evidence for an admitted take")
    for name in ("admission", "authority", "receipt", "video", "policy", "out"):
        media.add_argument("--"+name, type=Path, required=True)
    media.add_argument("--mix", type=Path)
    media.add_argument("--review-adapters", type=Path,
                       help="JSON mapping semantic review adapter names to argv lists")
    render = ops.add_parser("compile", help="Compile and measure a locked DAG in local Blender")
    for name in ("proposal", "takes"):
        render.add_argument(name, type=Path)
    for name in ("admission", "blender", "out", "authority"):
        render.add_argument("--"+name, type=Path, required=True)
    render.add_argument("--prior", type=Path)
    render.add_argument("--patch", type=Path)
    render.add_argument("--preview", action="store_true")
    render.add_argument("--workflow", type=Path)
    for command in ("lock-story", "rehearse-action", "lock-camera"):
        step = ops.add_parser(command)
        for name in ("input", "authority", "out"):
            step.add_argument("--"+name,type=Path,required=True)
        if command == "rehearse-action":
            for name in ("story", "takes", "blender"):
                step.add_argument("--"+name,type=Path,required=True)
        elif command == "lock-camera":
            step.add_argument("--action",type=Path,required=True)
    shoot = ops.add_parser("shoot", help="Measure or render directly from a locked camera plan")
    for name in ("workflow", "authority", "blender", "out"):
        shoot.add_argument("--"+name, type=Path, required=True)
    shoot.add_argument("--preview", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.operation == "init-authority":
            with args.out.open("xb") as stream:
                stream.write(secrets.token_bytes(32))
            print(json.dumps({"status": "authority_created"}))
            return 0
        if args.operation in {"lock-story", "rehearse-action", "lock-camera"}:
            from fsf.cli.director_workflow import run as workflow, store
            report = workflow(args, blender)
            store(args.out, report)
            print(json.dumps({key:report[key] for key in ("stage","workflow_digest")}))
            return 2 if report["stage"] == "action_blocked" else 0
        if args.operation == "shoot":
            from fsf.cli.director_workflow import verified
            payload = verified(args, args.workflow, "camera")["payload"]
            with TemporaryDirectory(prefix="fsf-shoot-") as temp:
                for key in ("proposal", "admission", "takes"):
                    path = Path(temp) / (key+".json")
                    path.write_text(json.dumps(payload[key], ensure_ascii=False), encoding="utf-8")
                    setattr(args, key, path)
                args.prior = args.patch = None
                return run(args)
        if args.operation == "review-media":
            from fsf.cli.director_media_review import review
            report = review(args)
            with args.out.open("x", encoding="utf-8") as stream:
                json.dump(report, stream, ensure_ascii=False, allow_nan=False)
            print(json.dumps({"media_review_digest":report["media_review_digest"]}))
            return 0
        if args.operation == "describe":
            print(json.dumps(dict(primitives=sorted(SUPPORTED),
                proposal=["brief","assets","entities","world","nodes"], take_fields=["endpoint"],
                rhythm=dict(brief_field="rhythm", kinds=["reveal", "progress", "hold"]),
                production_references=dict(brief_field="production_references",
                    asset_fields=["id", "kind", "targets", "sha256"],
                    kinds=["identity", "set", "equipment", "audio"],
                    binding="References are included in every compiled node digest."),
                causal_readability=dict(
                    flow_and_level="Use separate visual windows for competing readings. Bind fixed scale marks and exclude the competing marker during the primary reveal.",
                    visible_waits=["watch", "prerequisite", "operation", "window"],
                    release_signal="Bind the ready indicator to the prerequisite transition and include it in the operation window.",
                    distinct_responses="Bind non-overlapping responses to readable windows. Different gesture directions may be declared with screen_axis.",
                    gate="Blender verifies projected visibility and pose. Review decoded media independently for interpretation."),
                arrival_attention=dict(brief_field="arrival_attention",
                    fields=["arrival","response","target","marker","maximum_turn_frames"],
                    optional_fields=["hold"],
                    rule="Bind arrival to a contiguous, measured facing and gaze response. A hold must have a rhythm cue and payoff."),
                equipment=dict(brief_field="equipment", modes=["grounded","fictional","stylized"],
                    fields=["mode","setting","devices","mounts"], requires="causality",
                    grounded_requires=["https_equipment_reference", "nonempty_mounts"],
                    fictional_and_stylized_allow_empty_mounts=True,
                    rule="Bind reference or declared world rules, observable events, and registered joins."),
                visual_windows=dict(required_by="--require-visual-windows",
                    fields=["event","minimum_frames","targets"], optional_fields=["anchor_frame","minimum_center_separation"],
                    target_fields=["entity","marker","minimum_screen_span"]),
                workflow=["lock-story","rehearse-action","lock-camera","shoot"],
                media_review=dict(operation="review-media", media=["visual","audio"],
                    visual_evidence=["custody","exchange","revisit","gesture"]),
                custody_windows=dict(exchange_field="custody_windows", fields=["before","after"],
                    evidence="A contiguous carry chain and anchored visual witnesses including the holder and item."),
                gesture=dict(fields=["marker","frame","frames","offset"], coordinates="parent-local metres"),
                gait_options=["arm_swing","foot_lift"],
                facing=dict(fields=["target","marker","yaw_degrees","maximum_error_degrees","turn_frames"]),
                measurement_authority="Blender", performance=["gait", "gaze", "contact", "reveal", "carry", "nod", "gesture", "facing"], max_frames=14400)))
            return 0
        if args.operation == "admit":
            receipt = admit(read_json(args.proposal))
            require(not args.require_causality or "causality" in receipt["brief"], "DAG_CAUSALITY_REQUIRED")
            require(not args.require_equipment or "equipment" in receipt["brief"], "DAG_EQUIPMENT_REQUIRED")
            require(not args.require_revisit or receipt["brief"].get("causality", {}).get("revisits"),
                    "DAG_REVISIT_REQUIRED")
            if args.require_rhythm and "rhythm" not in receipt["brief"]:
                gaps = rhythm_gaps(receipt["brief"], receipt["nodes"])
                print(json.dumps({"status": "blocked", "code": "DAG_RHYTHM_UNSUPPORTED_SPAN",
                                  "unsupported_frames": gaps, "fps": receipt["brief"]["fps"]}))
                return 2
            if args.require_visual_windows:
                require_visual_windows(receipt)
            with args.out.open("x", encoding="utf-8") as stream:
                json.dump(receipt, stream, ensure_ascii=False, allow_nan=False)
            print(json.dumps(dict(admission_digest=receipt["admission_digest"])))
            return 0
        require(bool(args.prior) == bool(args.patch), "DAG_REPAIR_ARGS")
        return run(args)
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as exc:
        code = getattr(exc, "code", "DAG_INPUT_INVALID" if not isinstance(exc, subprocess.SubprocessError)
                       else "DAG_LOCAL_TOOL_FAILED")
        result=dict(status="blocked", code=code)
        if code == "DAG_PREVIEW_EGL_UNAVAILABLE":
            result["next_steps"]=preview_egl_steps()
        print(json.dumps(result))
        return 2
