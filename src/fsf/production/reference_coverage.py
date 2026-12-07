"""Resumable reference timeline and visual cut observations."""
from fractions import Fraction
from pathlib import Path
import tempfile
import time

from fsf.conformance.media import ensure_media_tools_on_path
from fsf.core.edit_store import edit_lock, read_json
from fsf.production.contracts import ProductionError, publish, seal
from fsf.production.control import file_identity
from fsf.production.reference_analysis import SIDE, _changes, _run

INPUT_POLICY = ["-protocol_whitelist", "file", "-format_whitelist",
                "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,nut,avi,mpegts,mpeg"]


def _probe(source, ffprobe, deadline):
    raw = _run([
        ffprobe, "-v", "error", *INPUT_POLICY,
        "-select_streams", "v:0", "-show_frames", "-show_streams",
        "-show_entries", "frame=pts,duration,pkt_duration:stream=time_base",
        "-of", "compact", str(source),
    ], deadline)
    frames, clocks = [], []
    for line in (raw.decode("utf-8") if isinstance(raw, bytes) else raw).splitlines():
        kind, *fields = line.split("|")
        fields = dict(field.split("=", 1) for field in fields if "=" in field)
        if kind == "frame":
            pts = fields.get("pts", "N/A")
            if pts == "N/A":
                raise ProductionError("REFERENCE_PTS_UNAVAILABLE")
            duration = fields.get("duration", fields.get("pkt_duration", "N/A"))
            frames.append((int(pts), None if duration == "N/A" else int(duration)))
        elif kind == "stream":
            clocks.append(Fraction(fields["time_base"]))
    if (not frames or len(clocks) != 1 or clocks[0] <= 0
            or any(a[0] >= b[0] for a, b in zip(frames, frames[1:]))):
        raise ProductionError("REFERENCE_PTS_UNAVAILABLE")
    return frames, clocks[0]


def _windows(frames, clock, window_seconds):
    ticks = [frame[0] for frame in frames]
    last_duration = frames[-1][1]
    terminal = ticks[-1] + last_duration if last_duration and last_duration > 0 else None
    ends = ticks[1:] + [terminal]
    windows = []
    start = 0
    while start < len(frames):
        end = start
        while end < min(start + 9996, len(frames)):
            boundary = ends[end] if ends[end] is not None else ticks[end]
            if (boundary - ticks[start]) * clock > window_seconds:
                break
            end += 1
        if end == start or len(windows) == 128:
            raise ProductionError("REFERENCE_WINDOW_LIMIT")
        windows.append({"core_frames": [start, end], "core_pts": [ticks[start], ends[end - 1]],
                        "context_frames": [max(0, start - 2), min(len(frames), end + 2)]})
        start = end
    return windows, terminal


def _observe(source, ffmpeg, window, frames, output, deadline):
    first, last = window["context_frames"]
    start, end = window["core_frames"]
    with tempfile.TemporaryDirectory(prefix=".reference-", dir=output.parent) as tmp:
        pixels = Path(tmp) / "pixels.rgb"
        _run([ffmpeg, "-nostdin", "-v", "error", *INPUT_POLICY,
              "-i", str(source), "-map", "0:v:0",
              "-vf", f"trim=start_frame={first}:end_frame={last},scale={SIDE}:{SIDE}:flags=area,format=rgb24",
              "-fps_mode", "passthrough", "-threads", "1", "-frames:v", str(last - first),
              "-f", "rawvideo", str(pixels)], deadline)
        with pixels.open("rb") as stream:
            cuts, _, count = _changes(stream)
    if count != last - first:
        raise ProductionError("REFERENCE_FRAME_MAPPING")
    return {**window, "cuts": [{"frame": first + cut, "pts": frames[first + cut][0]}
                              for cut in cuts if start <= first + cut < end]}


def analyze_windows(source, output, *, seconds, window_seconds):
    """Publish an ordered checkpoint after each window under the output CAS lock."""
    source, output = Path(source).absolute(), Path(output).absolute()
    if source.resolve() == output.resolve():
        raise ProductionError("REFERENCE_INVALID")
    deadline = time.monotonic() + seconds
    with edit_lock(output):
        identity = file_identity(source)
        ffmpeg, ffprobe = ensure_media_tools_on_path()
        if not ffmpeg or not ffprobe:
            raise ProductionError("REFERENCE_TOOLS")
        frames, clock = _probe(source, ffprobe, deadline)
        windows, terminal = _windows(frames, clock, window_seconds)
        binding = {"source": identity, "time_base": [clock.numerator, clock.denominator],
                   "frame_count": len(frames), "terminal_pts": terminal,
                   "window_seconds": window_seconds, "windows": windows,
                   "analyzer": "scaled-cut-v1", "ffmpeg": file_identity(ffmpeg),
                   "ffprobe": file_identity(ffprobe)}
        existing = read_json(output) if output.exists() else None
        observed = []
        if existing is not None:
            observed = existing.get("observations", [])
            if (not isinstance(observed, list) or len(observed) > len(windows)
                    or existing != _report(binding, observed)
                    or any(any(observation.get(k) != v for k, v in window.items())
                           for observation, window in zip(observed, windows))):
                raise ProductionError("REFERENCE_COVERAGE_CONFLICT")
        reused = len(observed)
        for window in windows[reused:]:
            observed.append(_observe(source, ffmpeg, window, frames, output, deadline))
            if file_identity(source) != identity:
                raise ProductionError("REFERENCE_SOURCE_CHANGED")
            publish(output, _report(binding, observed))
        if file_identity(source) != identity:
            raise ProductionError("REFERENCE_SOURCE_CHANGED")
        return _report(binding, observed), reused


def _report(binding, observations):
    complete = len(observations) == len(binding["windows"]) and binding["terminal_pts"] is not None
    return seal({"schema_version": "reference_coverage_v1", "binding": binding,
                 "observations": observations,
                 "coverage": {"timeline": "complete" if complete else "partial",
                              "cuts": "complete" if complete else "partial",
                              "audio": "unknown", "layers": "unknown", "fades": "unknown"},
                 "missing_reasons": {"audio": "window_audio_not_implemented",
                                     "layers": "window_layers_not_implemented",
                                     "fades": "cross_window_fades_not_implemented",
                                     "terminal_pts": "duration_unavailable" if binding["terminal_pts"] is None else None}},
                "coverage_digest")
