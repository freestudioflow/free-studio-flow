"""Run the local director compile and trusted Blender preflight."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

from fsf.core.edit_store import read_json
from fsf.production.contracts import ProductionError, digest, publish, seal
from fsf.production.director_compile import ACTIONS, CAMERAS, compile_director, fields, require


def file_sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def preview_egl_failure(log_path):
    with log_path.open("rb") as log:
        detail = log.read(65536).lower()
    return any(marker in detail for marker in
               (b"libegl", b"egl_not_initialized", b"failed to create egl"))


def preview_egl_steps():
    return ["Run fsf agent doctor.",
            "On Debian or Ubuntu install libegl1 and a working EGL driver, then retry preview.",
            "Omit --preview to run measurements without rendering."]


def repair(stage, intent, receipt, patch, scene_sha):
    fields(patch, "expect action aim")
    require(seal(receipt, "receipt_digest") == receipt and receipt["receipt_digest"] == patch["expect"]
            and receipt["status"] == "blocked" and receipt["scene_sha256"] == scene_sha,
            "DIRECTOR_REPAIR_CAS")
    before = compile_director(stage, intent)
    require(receipt["compile_digest"] == before["compile_digest"], "DIRECTOR_REPAIR_CAS")
    action = patch["action"]
    require(any(row.get("code") == "DIRECTOR_GAZE_MISSED" and row.get("action") == action
                for row in receipt["findings"]), "DIRECTOR_REPAIR_SCOPE")
    require(action in before["action_spans"], "DIRECTOR_REPAIR_SCOPE")
    replacement = {**intent, "actions": [dict(row, aim=patch["aim"]) if row["id"] == action else row
                                         for row in intent["actions"]]}
    after = compile_director(stage, replacement)
    start, stop = before["action_spans"][action]
    unchanged = before["frames"][:start] + before["frames"][stop:]
    require(unchanged == after["frames"][:start] + after["frames"][stop:], "DIRECTOR_REPAIR_SPILLOVER")
    return after, {"prior_receipt": receipt["receipt_digest"], "range": [start, stop],
                   "outside_frame_count": len(unchanged), "outside_frames_digest": digest(unchanged)}


def execute(args):
    require(args.trusted_scene, "DIRECTOR_TRUSTED_SCENE_REQUIRED")
    stage = read_json(args.stage)
    intent = read_json(args.intent)
    scene = args.scene.resolve(strict=True)
    require(scene.suffix.lower() == ".blend", "DIRECTOR_SCENE_REQUIRED")
    scene_sha = file_sha(scene)
    require(scene_sha == args.scene_sha256, "DIRECTOR_SCENE_CHANGED")
    require(bool(args.prior) == bool(args.patch), "DIRECTOR_REPAIR_ARGS")
    if args.patch:
        take, repair_data = repair(stage, intent, read_json(args.prior), read_json(args.patch), scene_sha)
    else:
        take, repair_data = compile_director(stage, intent), None
    require(not args.preview or len(take["frames"]) % 2 == 0, "DIRECTOR_PREVIEW_FRAME_COUNT")
    out = args.out.resolve()
    out.mkdir()
    findings = take["findings"]
    metrics = {}
    ownership = None
    blender_version = None
    movie = None
    if not findings:
        with TemporaryDirectory(prefix=".director-", dir=out) as scratch:
            scratch = Path(scratch)
            compiled = scratch / "take.json"
            compiled.write_text(json.dumps(take, allow_nan=False), encoding="utf-8")
            driver = Path(__file__).resolve().parents[1] / "runtime" / "director_blender.py"
            command = [str(args.blender.resolve(strict=True)), "--background", "--disable-autoexec",
                       str(scene), "--python-exit-code", "1", "--python", str(driver), "--",
                       str(compiled), str(scratch), "preview" if args.preview else "measure"]
            log_path = out / "blender.log"
            try:
                with log_path.open("wb") as log:
                    subprocess.run(command, check=True, stdout=log, stderr=subprocess.STDOUT, timeout=900)
            except subprocess.CalledProcessError:
                if args.preview and preview_egl_failure(log_path):
                    require(False, "DIRECTOR_PREVIEW_EGL_UNAVAILABLE")
                raise
            require(file_sha(scene) == scene_sha, "DIRECTOR_SCENE_CHANGED")
            measurement = read_json(scratch / "blender-measurement.json")
            require(measurement["frames"] == len(take["frames"]), "DIRECTOR_BLENDER_COVERAGE")
            findings, metrics = measurement["findings"], measurement["measurements"]
            ownership = measurement["ownership"]
            blender_version = measurement["blender"]
            if args.preview and not findings:
                ffmpeg = shutil.which("ffmpeg")
                require(ffmpeg, "DIRECTOR_FFMPEG_REQUIRED")
                temp_movie = scratch / "preview.mp4"
                subprocess.run([ffmpeg, "-v", "error", "-framerate", "12", "-i",
                                str(scratch / "frames" / "%06d.png"), "-c:v", "libx264", "-threads", "2",
                                "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(temp_movie)],
                               check=True, timeout=180)
                subprocess.run([ffmpeg, "-v", "error", "-xerror", "-i", str(temp_movie), "-f", "null", "-"],
                               check=True, timeout=180)
                temp_movie.replace(out / "preview.mp4")
                movie = {"file": "preview.mp4", "sha256": file_sha(out / "preview.mp4"), "fps": 12}
    status = "blocked" if findings else "local_preflight_passed"
    receipt = seal(dict(status=status, compile_digest=take["compile_digest"], scene_sha256=scene_sha,
                        stage_digest=take["stage_digest"], blender=blender_version, findings=findings,
                        measurements=metrics, walking=take["walking"], ownership=ownership, repair=repair_data,
                        preview=movie, remote_dispatches=0),
                   "receipt_digest")
    publish(out / "receipt.json", receipt)
    print(json.dumps({"status": status, "receipt": str(out / "receipt.json")}))
    return 2 if findings else 0


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "dag":
        from fsf.cli.director_dag import main as dag_main
        return dag_main(argv[1:])
    parser = argparse.ArgumentParser(prog="fsf director", epilog="Use fsf director dag --help for the story DAG workflow.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("describe", help="List supported semantic tools and their fields")
    run = commands.add_parser("compile", help="Compile and verify with a pinned local Blender scene")
    for name in ("stage", "intent"):
        run.add_argument(name, type=Path)
    for name in ("scene", "blender", "out"):
        run.add_argument("--" + name, required=True, type=Path)
    run.add_argument("--scene-sha256", required=True)
    run.add_argument("--trusted-scene", action="store_true")
    run.add_argument("--preview", action="store_true")
    run.add_argument("--prior", type=Path)
    run.add_argument("--patch", type=Path)
    args = parser.parse_args(argv)
    if args.command == "describe":
        print(json.dumps(dict(actions=sorted(ACTIONS), camera=sorted(CAMERAS),
            action_fields=["id", "kind", "subject", "target", "range"],
            camera_fields=["primitive", "subject", "framing", "range"],
            look_optional=["aim"], qualification="local_preflight")))
        return 0
    try:
        return execute(args)
    except (OSError, TypeError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        code=getattr(exc, "code", "DIRECTOR_LOCAL_ERROR")
        result={"status":"blocked","code":code}
        if code=="DIRECTOR_PREVIEW_EGL_UNAVAILABLE":
            result["next_steps"]=preview_egl_steps()
        print(json.dumps(result))
        return 2
