"""Review and verify prepared local RC16 showcase artifacts."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
from shutil import which

from fsf.core.edit_store import edit_lock, read_json
from fsf.production.contracts import ProductionError, publish, seal
from fsf.runtime.post_runtime import verify_post_receipt


def identity(path):
    with path.open("rb") as stream:
        size = stream.seek(0, 2)
        stream.seek(0)
        sha = hashlib.file_digest(stream, "sha256").hexdigest()
    return {"sha256": sha, "bytes": size}


def require(condition, code="SHOWCASE_INPUT_INVALID"):
    if not condition:
        raise ProductionError(code)


def prepare(profile, manifest):
    spec = read_json(manifest)
    require(set(spec) == {"media", "evidence", "reference"})
    paths = {key: (manifest.parent / value).resolve(strict=True)
             for key, value in spec.items() if value is not None}
    require(set(paths) == ({"media", "evidence", "reference"} if profile == "rea" else {"media", "evidence"}))
    files = {key: identity(path) for key, path in paths.items()}
    evidence = read_json(paths["evidence"])
    if profile == "rea":
        require(evidence.get("schema_version") == "reference_comparison_v1")
        require(seal(evidence, "comparison_digest") == evidence)
        require(evidence["source_sha256"] == files["reference"]["sha256"])
        require(evidence["comparison_sheet"]["delivery_movie"]["sha256"] == files["media"]["sha256"])
    elif profile == "continuous_take":
        require(evidence["scope"] == "evaluated_blender_wireframe_proxy")
        require(evidence["frames"] == 4320 and evidence["fps"] == 24)
    else:
        require(evidence.get("schema_version") == "fsf_feature_delivery_v1")
        require(seal(evidence, "receipt_digest") == evidence)
        require(evidence["scope"] == "technical_video_only" and evidence["quality_qualified"] is False)
        require(evidence["artifact"] == {"sha256": files["media"]["sha256"], "size_bytes": files["media"]["bytes"]})
    return paths, seal({"profile": profile, "inputs": files, "qualification": "technical",
                        "paths": {key: str(path) for key, path in paths.items()}}, "review_digest")


def verify_media(profile, paths, inputs):
    ffmpeg, ffprobe = which("ffmpeg"), which("ffprobe")
    require(ffmpeg and ffprobe, "SHOWCASE_MEDIA_TOOLS_REQUIRED")
    require(paths["media"].suffix.lower() == ".mp4", "SHOWCASE_MEDIA_INVALID")
    tools = ["-protocol_whitelist", "file", "-format_whitelist", "mov,mp4,m4a,3gp,3g2,mj2"]
    result = subprocess.run(
        [ffprobe, "-v", "error", *tools, "-count_frames", "-select_streams", "v",
         "-show_entries", "stream=codec_name,width,height,r_frame_rate,nb_read_frames", "-of", "json",
         str(paths["media"])], check=True, capture_output=True, timeout=300)
    streams = json.loads(result.stdout)["streams"]
    require(len(streams) == 1, "SHOWCASE_MEDIA_INVALID")
    video = streams[0]
    expected_frames = {"rea": 144, "continuous_take": 4320, "feature": 172800}[profile]
    expected_codec = "mpeg4" if profile == "feature" else "h264"
    require(video["r_frame_rate"] == "24/1" and int(video["nb_read_frames"]) == expected_frames
            and video["codec_name"] == expected_codec, "SHOWCASE_MEDIA_INVALID")
    if profile == "rea":
        delivery = paths["media"].parent
        receipt = read_json(delivery / "receipt.json")
        comparison = read_json(paths["evidence"])
        require(paths["media"].name == "movie.mp4" and verify_post_receipt(delivery)
                and receipt["receipt_digest"] == comparison["comparison_sheet"]["delivery_receipt_digest"],
                "SHOWCASE_DELIVERY_INVALID")
    subprocess.run([ffmpeg, "-nostdin", "-v", "error", "-xerror", *tools, "-i", str(paths["media"]),
                    "-map", "0:v:0", "-map", "0:a?", "-f", "null", "-"],
                   check=True, capture_output=True, timeout=300)
    require(all(identity(path) == inputs[key] for key, path in paths.items()), "SHOWCASE_INPUT_CHANGED")
    return {**video, "decoded": True}


def main(argv=None):
    parser = argparse.ArgumentParser(prog="fsf showcase")
    parser.add_argument("profile", choices=("rea", "continuous_take", "feature"))
    parser.add_argument("manifest", type=Path, help="Prepared local demo artifact manifest")
    parser.add_argument("--out", type=Path, required=True, help="Local execution receipt")
    parser.add_argument("--approve", help="Review digest displayed by the paused execution")
    args = parser.parse_args(argv)
    try:
        paths, request = prepare(args.profile, args.manifest.resolve(strict=True))
        target = args.out.resolve()
        require(target not in {*paths.values(), args.manifest.resolve()}, "SHOWCASE_OUTPUT_CONFLICT")
        with edit_lock(target):
            counters = {"new_dispatches": 0, "new_charge_units": 0}
            pending = {**request, "status": "waiting_review", **counters}
            if not target.exists():
                require(args.approve is None, "SHOWCASE_REVIEW_REQUIRED")
                publish(target, pending)
            saved = read_json(target)
            require(all(saved.get(key) == value for key, value in request.items()), "SHOWCASE_INPUT_CHANGED")
            if saved.get("status") == "verified":
                require(seal(saved, "receipt_digest") == saved, "SHOWCASE_RECEIPT_INVALID")
                result = {**saved, "reused": True}
            else:
                require(saved == pending, "SHOWCASE_RECEIPT_INVALID")
                if args.approve is None:
                    print(json.dumps(pending))
                    return 10
                require(args.approve == request["review_digest"], "SHOWCASE_REVIEW_MISMATCH")
                media = verify_media(args.profile, paths, request["inputs"])
                result = seal({**request, **counters, "status": "verified", "media": media}, "receipt_digest")
                publish(target, result)
        print(json.dumps(result))
        return 0
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError) as exc:
        print(json.dumps({"status": "blocked", "error": getattr(exc, "code", "SHOWCASE_VERIFICATION_FAILED")}))
        return 2
