"""Bind visual and audio narrative evidence to a measured director take."""

from array import array
from fractions import Fraction
import hmac
import json
import shutil
import subprocess
import sys
from time import monotonic

from fsf.cli.director import file_sha
from fsf.core.edit_store import read_json
from fsf.production.contracts import seal
from fsf.production.director_compile import fields, require, span


def stream_sha(ffmpeg, path):
    return subprocess.check_output(
        [ffmpeg, "-v", "error", "-i", str(path), "-map", "0:v:0", "-c", "copy",
         "-f", "hash", "-hash", "sha256", "-"], timeout=90
    ).decode().strip()


def video_clock(ffprobe, path):
    return json.loads(subprocess.check_output(
        [ffprobe, "-v", "error", "-select_streams", "v:0", "-show_packets",
         "-show_entries", "packet=pts_time,dts_time,duration_time", "-of", "json", str(path)],
        timeout=90
    ))["packets"]


def verify_visual(row, observation):
    fields(row, "id node medium evidence")
    progress = observation["performance"]
    check = row["evidence"]
    if check == "custody":
        return progress.get("carry_frames", 0) > 0 and any(
            run["longest"] > 0 for run in progress.get("visual_window_runs", {}).values())
    if check == "exchange":
        return progress.get("exchange_in_frame") is True and any(
            run["longest"] > 0 for run in progress.get("visual_window_runs", {}).values())
    if check == "revisit":
        return progress.get("revisit_landmarks_unchanged") is True and progress.get("revisit_landmarks_in_frame") is True
    if check == "gesture":
        return progress.get("gesture_max_travel_m", 0) > 0 and any(
            run["longest"] > 0 for run in progress.get("visual_window_runs", {}).values())
    return False


def review(args):
    lock = read_json(args.admission)
    policy = read_json(args.policy)
    policy_sha = file_sha(args.policy)
    fields(policy, "admission_digest obligations")
    require(seal(lock, "admission_digest") == lock
            and policy["admission_digest"] == lock["admission_digest"], "DAG_MEDIA_ADMISSION")
    receipt = read_json(args.receipt)
    mac = receipt.pop("verifier_mac", "")
    key = args.authority.read_bytes()
    require(len(key) == 32 and isinstance(mac,str) and hmac.compare_digest(mac,
        hmac.digest(key, receipt["receipt_digest"].encode(), "sha256").hex()), "DAG_RECEIPT_AUTHORITY")
    master_sha = file_sha(args.video)
    require(seal(receipt, "receipt_digest") == receipt and receipt["admission_digest"] == lock["admission_digest"]
            and receipt["status"] == "local_dag_passed" and receipt["preview"]
            and receipt["preview"]["sha256"] == master_sha, "DAG_MEDIA_VIDEO_BINDING")
    nodes = {node["id"]:node for node in lock["nodes"]}
    rows = policy["obligations"]
    require(isinstance(rows,list) and rows, "DAG_MEDIA_OBLIGATION")
    causality = lock["brief"].get("causality", {})
    required = set()
    for exchange in causality.get("exchanges", []):
        required.add((exchange["event"], "exchange"))
        required.update((node, "custody") for node in exchange.get("custody_windows", {}).values())
    for revisit in causality.get("revisits", []):
        required.update((revisit[key], "revisit") for key in ("departure", "return"))
    provided = {(row.get("node"), row.get("evidence")) for row in rows if row.get("medium") == "visual"}
    require(required <= provided, "DAG_MEDIA_VISUAL_REQUIRED")
    observations = {}
    full_frames, fps = lock["brief"]["frames"], lock["brief"]["fps"]
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    mux_sha = None
    if args.mix:
        mux_sha = file_sha(args.mix)
        require(ffmpeg and ffprobe, "DAG_FFMPEG_REQUIRED")
        require(stream_sha(ffmpeg,args.video) == stream_sha(ffmpeg,args.mix), "DAG_MEDIA_VIDEO_CHANGED")
        require(video_clock(ffprobe,args.video) == video_clock(ffprobe,args.mix), "DAG_MEDIA_VIDEO_CLOCK_CHANGED")
        tracks = json.loads(subprocess.check_output(
            [ffprobe,"-v","error","-show_streams","-of","json",str(args.mix)],timeout=30))["streams"]
        require(sorted(track["codec_type"] for track in tracks) == ["audio","video"], "DAG_MEDIA_TRACKS")
        for track in tracks:
            length = Fraction(track["duration_ts"])*Fraction(track["time_base"])
            require(abs(length-Fraction(full_frames,fps)) <= Fraction(1,fps), "DAG_MEDIA_DURATION")
    for row in rows:
        require(row["id"] not in observations and row["node"] in nodes, "DAG_MEDIA_OBLIGATION")
        node = nodes[row["node"]]
        source = receipt["observations"][row["node"]]
        require(not source["findings"], "DAG_MEDIA_FAILED_NODE")
        if row["medium"] == "visual":
            require(verify_visual(row,source), "DAG_MEDIA_VISUAL_EVIDENCE")
            result = {"state":"passed_visual_measurement","evidence":row["evidence"]}
        else:
            fields(row,"id node medium range")
            require(row["medium"] == "audio", "DAG_MEDIA_MEDIUM")
            first,last = span(row["range"],full_frames)
            require(node["range"][0] <= first < last <= node["range"][1], "DAG_MEDIA_CUE_RANGE")
            result = {"state":"pending_audio"}
            if args.mix:
                pcm = subprocess.check_output(
                    [ffmpeg,"-v","error","-ss",f"{first/fps:.6f}","-i",str(args.mix),"-t",
                     f"{(last-first)/fps:.6f}","-map","0:a:0","-ac","1","-ar","8000","-f","s16le","-"],
                    timeout=60)
                samples = array("h")
                samples.frombytes(pcm)
                if sys.byteorder != "little":
                    samples.byteswap()
                require(samples and max(abs(sample) for sample in samples) > 256, "DAG_MEDIA_AUDIO_ABSENT")
                result = {"state":"ready_for_semantic_review","samples":len(samples)}
        observations[row["id"]] = result
    semantic = {}
    adapters_path = getattr(args,"review_adapters",None)
    pending = [key for key,value in observations.items() if value["state"]=="ready_for_semantic_review"]
    if adapters_path and pending:
        from fsf.production.review_evidence import command_reviewer, review_candidate

        config=read_json(adapters_path)
        require(isinstance(config,dict) and bool(config), "DAG_MEDIA_REVIEW_ADAPTERS")
        media=(args.mix or args.video).resolve(strict=True)
        semantic=review_candidate(mux_sha or master_sha,policy_sha,pending,
                                  {name:command_reviewer(argv,media) for name,argv in config.items()},
                                  monotonic()+180)
    require(file_sha(args.policy)==policy_sha and file_sha(args.video) == master_sha
            and (not args.mix or file_sha(args.mix) == mux_sha),
            "DAG_MEDIA_CHANGED_DURING_REVIEW")
    return seal(dict(admission_digest=lock["admission_digest"], policy_sha256=policy_sha,
        visual_receipt_digest=receipt["receipt_digest"], video_sha256=receipt["preview"]["sha256"],
        mix_sha256=mux_sha, observations=observations, dispatches=0, **({"semantic":semantic} if semantic else {})),
        "media_review_digest")
