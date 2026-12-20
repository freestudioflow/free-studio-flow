"""Provider-neutral first-person viewpoint conversion preflight and technical delivery verification."""
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory
import re
import time

from fsf.conformance.media import ensure_media_tools_on_path
from fsf.core.edit_store import edit_lock
from fsf.production.contracts import ProductionError, integer, key, seal
from fsf.production.control import file_identity
from fsf.production.feature_delivery import _tool, video_timing
from fsf.production.reference_coverage import _probe


CHANNELS = {"camera_path", "depth", "pose", "mask", "reference_frames"}
OCCLUSION = {"estimated", "unknown", "not_applicable"}


def require(condition, code="VIEWPOINT_CONTRACT"):
    if not condition:
        raise ProductionError(code)


def fields(value, names):
    require(isinstance(value, dict) and set(value) == set(names.split()))


def checksum(value):
    require(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value))


def clock(value):
    fields(value, "num den")
    num, den = integer(value["num"], 1), integer(value["den"], 1)
    ratio = Fraction(num, den)
    require((ratio.numerator, ratio.denominator) == (num, den))
    return ratio


def dimensions(value):
    require(isinstance(value, list) and len(value) == 2)
    return [integer(item, 1, 16384) for item in value]


def span(value, minimum=0):
    require(isinstance(value, list) and len(value) == 2)
    begin, end = (integer(item, minimum) for item in value)
    require(begin < end)
    return begin, end


def _plan(brief, adapter):
    fields(brief, "schema_version source_sha256 source_frames source_pts source_time_base subject_id target_view controls delivery")
    require(brief["schema_version"] == "fsf_viewpoint_brief_v1")
    checksum(brief["source_sha256"])
    span(brief["source_frames"])
    start, stop = span(brief["source_pts"], -(2**63))
    time_base = clock(brief["source_time_base"])
    key(brief["subject_id"])
    require(brief["target_view"] == "first_person")
    controls = brief["controls"]
    require(isinstance(controls, dict) and bool(controls) and controls.keys() <= CHANNELS)
    require("camera_path" in controls)
    for value in controls.values():
        checksum(value)
    delivery = brief["delivery"]
    fields(delivery, "frames clock resolution")
    frames = integer(delivery["frames"], 1, 10000)
    rate = clock(delivery["clock"])
    resolution = dimensions(delivery["resolution"])
    require(Fraction(frames, 1) / rate == (stop - start) * time_base, "VIEWPOINT_CLOCK")

    fields(adapter, "schema_version adapter_id model_id model_sha256 controls clocks max_frames max_resolution")
    require(adapter["schema_version"] == "fsf_viewpoint_adapter_v1")
    key(adapter["adapter_id"])
    require(isinstance(adapter["model_id"], str) and 0 < len(adapter["model_id"].strip()) <= 128)
    checksum(adapter["model_sha256"])
    accepted = adapter["controls"]
    require(isinstance(accepted, list) and all(isinstance(item, str) and item in CHANNELS for item in accepted))
    require(len(accepted) == len(set(accepted)))
    rates = adapter["clocks"]
    require(isinstance(rates, list) and bool(rates))
    values = [clock(item) for item in rates]
    require(len(values) == len(set(values)))
    max_frames = integer(adapter["max_frames"], 1, 10000)
    max_size = dimensions(adapter["max_resolution"])
    require(controls.keys() <= set(accepted) and rate in values and frames <= max_frames
            and all(actual <= limit for actual, limit in zip(resolution, max_size)),
            "VIEWPOINT_CAPABILITY_GAP")
    return seal({"schema_version": "fsf_viewpoint_plan_v1", "brief": brief, "adapter": adapter}, "plan_digest")


def plan(brief, adapter, source):
    result = _plan(brief, adapter)
    identity = file_identity(source)
    require(identity["sha256"] == brief["source_sha256"], "VIEWPOINT_SOURCE_CHANGED")
    _, ffprobe = ensure_media_tools_on_path()
    require(ffprobe, "VIEWPOINT_SOURCE_PROBE")
    try:
        frames, time_base = _probe(source, ffprobe, time.monotonic() + 60)
    except ProductionError as exc:
        raise ProductionError("VIEWPOINT_SOURCE_PROBE") from exc

    begin, end = brief["source_frames"]
    require(end <= len(frames), "VIEWPOINT_SOURCE_TIMELINE")
    if end < len(frames):
        terminal = frames[end][0]
    else:
        last_pts, duration = frames[end - 1]
        terminal = last_pts + duration if duration and duration > 0 else None
    require(time_base == clock(brief["source_time_base"])
            and brief["source_pts"] == [frames[begin][0], terminal], "VIEWPOINT_SOURCE_TIMELINE")
    require(file_identity(source) == identity, "VIEWPOINT_SOURCE_CHANGED")
    return result


def _delivery_binding(plan_document, receipt, output):
    fields(plan_document, "schema_version brief adapter plan_digest")
    require(plan_document == _plan(plan_document["brief"], plan_document["adapter"]), "VIEWPOINT_PLAN_BINDING")
    fields(receipt, "schema_version plan_digest output_sha256 occlusion receipt_digest")
    require(receipt["schema_version"] == "fsf_viewpoint_receipt_v1" and
            receipt == seal(receipt, "receipt_digest") and
            receipt["plan_digest"] == plan_document["plan_digest"], "VIEWPOINT_RECEIPT_BINDING")
    require(isinstance(receipt["occlusion"], str) and receipt["occlusion"] in OCCLUSION)
    checksum(receipt["output_sha256"])
    require(file_identity(output)["sha256"] == receipt["output_sha256"], "VIEWPOINT_OUTPUT_CHANGED")
    return plan_document["brief"]["delivery"]


def verify(plan_document, receipt, output):
    expected = _delivery_binding(plan_document, receipt, output)
    _, ffprobe = ensure_media_tools_on_path()
    require(ffprobe, "VIEWPOINT_OUTPUT_PROBE")
    observed = video_timing(output, ffprobe, clock=expected["clock"], frames=expected["frames"],
                            deadline=time.monotonic() + 60)
    require(observed["resolution"] == expected["resolution"], "VIEWPOINT_RESOLUTION")
    require(file_identity(output)["sha256"] == receipt["output_sha256"], "VIEWPOINT_OUTPUT_CHANGED")
    return {"receipt_digest": receipt["receipt_digest"], "timing": observed, "occlusion": receipt["occlusion"],
            "scope": "technical_delivery"}


def remux(plan_document, receipt, source, output):
    """Fix sub-millisecond container rounding while preserving decoded frames."""
    expected = _delivery_binding(plan_document, receipt, source)
    ffmpeg, ffprobe = ensure_media_tools_on_path()
    require(ffmpeg and ffprobe, "VIEWPOINT_OUTPUT_PROBE")
    deadline = time.monotonic() + 60
    source, output = Path(source).absolute(), Path(output).absolute()
    require(output.suffix.lower() == ".mp4" and source.resolve() != output.resolve(),
            "VIEWPOINT_REMUX_OUTPUT")
    observed = video_timing(source, ffprobe, clock=expected["clock"], frames=expected["frames"],
                            deadline=deadline, terminal_tolerance=Fraction(1, 1000))
    require(observed["resolution"] == expected["resolution"], "VIEWPOINT_RESOLUTION")
    timescale = clock(expected["clock"]).numerator
    require(timescale <= 2**31 - 1, "VIEWPOINT_CLOCK")
    base = [ffmpeg, "-nostdin", "-v", "error", "-protocol_whitelist", "file"]
    with edit_lock(output):
        require(not output.exists() and not output.is_symlink(), "VIEWPOINT_REMUX_OUTPUT")
        with TemporaryDirectory(dir=output.parent) as temporary:
            staged = Path(temporary) / "delivery.mp4"
            _tool([*base, "-i", str(source), "-map", "0:v:0", "-c", "copy",
                   "-movie_timescale", str(timescale), "-video_track_timescale", str(timescale),
                   str(staged)], deadline)

            def frames_hash(path):
                return _tool([*base, "-i", str(path), "-map", "0:v:0", "-fps_mode", "passthrough",
                              "-f", "hash", "-hash", "sha256", "-"], deadline).strip()

            source_frames = frames_hash(source)
            require(source_frames == frames_hash(staged), "VIEWPOINT_REMUX_PIXELS")
            require(file_identity(source)["sha256"] == receipt["output_sha256"], "VIEWPOINT_OUTPUT_CHANGED")
            repaired = seal({**receipt, "output_sha256": file_identity(staged)["sha256"]}, "receipt_digest")
            result = verify(plan_document, repaired, staged)
            staged.rename(output)
    return {"action": "remux", "source_receipt_digest": receipt["receipt_digest"],
            "decoded_video_hash": source_frames, "receipt": repaired, "verification": result}
