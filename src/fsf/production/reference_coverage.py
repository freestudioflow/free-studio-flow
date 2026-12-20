"""Resumable reference timeline and visual cut observations."""
from fractions import Fraction
from pathlib import Path
import re
import tempfile
import time

from fsf.conformance.media import ensure_media_tools_on_path
from fsf.core.edit_store import edit_lock, read_json
from fsf.production.contracts import ProductionError, publish, seal
from fsf.production.control import file_identity
from fsf.production import reference_events
from fsf.production.reference_analysis import SIDE, _changes, _run, gradual_spans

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


def _observe_audio(source, ffmpeg, pcm, window, clock, deadline):
    start, stop = window["core_pts"]
    if stop is None:
        return {"status": "unknown", "reason": "terminal_pts_unavailable"}
    # Each half-open PTS boundary owns samples at or after its exact time.
    begin_sample = -(-start * clock * 48000 // 1)
    end_sample = -(-stop * clock * 48000 // 1)
    if end_sample <= begin_sample:
        return {"status": "unknown", "reason": "empty_sample_interval"}
    filters = (f"aresample=48000,aformat=sample_fmts=s16:channel_layouts=mono,"
               f"asettb=1/48000,atrim=start_pts={begin_sample}:end_pts={end_sample},ashowinfo")
    log = _run([ffmpeg, "-nostdin", "-v", "info", *INPUT_POLICY, "-copyts",
                "-i", str(source), "-map", "0:a:0", "-af", filters,
                "-c:a", "pcm_s16le", str(pcm)], deadline, stderr=True)
    cursor = begin_sample
    for pts, count in re.findall(r"ashowinfo[^\n]*? pts:(-?\d+)[^\n]*? nb_samples:(\d+)", log):
        if int(pts) != cursor:
            return {"status": "unknown", "reason": "audio_pts_discontinuous"}
        cursor += int(count)
    if cursor != end_sample:
        return {"status": "unknown", "reason": "audio_interval_uncovered"}
    result = reference_events.audio_events(pcm)
    if result["sample_count"] != end_sample - begin_sample or result["sample_rate"] != 48000:
        raise ProductionError("REFERENCE_AUDIO_TRUNCATED")
    return {**result, "core_samples": [begin_sample, end_sample],
            "clock_origin": "source_pts_zero"}


def _observe(source, ffmpeg, window, frames, output, deadline, observe_fades=False, media=None):
    first, last = window["context_frames"]
    start, end = window["core_frames"]
    with tempfile.TemporaryDirectory(prefix=".reference-", dir=output.parent) as tmp:
        pixels = Path(tmp) / "pixels.rgb"
        _run([ffmpeg, "-nostdin", "-v", "error", *INPUT_POLICY,
              "-i", str(source), "-map", "0:v:0",
              "-vf", f"trim=start_frame={first}:end_frame={last},scale={SIDE}:{SIDE}:flags=area,format=rgb24",
              "-fps_mode", "passthrough", "-threads", "1", "-frames:v", str(last - first),
              "-f", "rawvideo", str(pixels)], deadline)
        edges = []

        def collect(index, magnitude):
            if start <= first + index < end:
                edges.append([first + index, magnitude])

        with pixels.open("rb") as stream:
            cuts, _, count = _changes(stream, collect if observe_fades else None)
        if count != last - first:
            raise ProductionError("REFERENCE_FRAME_MAPPING")
        modalities = {}
        if media is not None:
            layers = reference_events.layers(pixels, SIDE, SIDE, count)
            modalities["layers"] = [
                {**event, "range": [max(start, first + left), min(end, first + right)]}
                for event in layers for left, right in [event["range"]]
                if first + left < end and first + right > start
            ]
            clock, has_audio = media
            modalities["audio"] = (
                _observe_audio(source, ffmpeg, Path(tmp) / "audio.wav", window, clock, deadline)
                if has_audio else {"status": "not_applicable", "reason": "no_audio_stream"}
            )
    observation = {**window, **modalities, "cuts": [{"frame": first + cut, "pts": frames[first + cut][0]}
                                     for cut in cuts if start <= first + cut < end]}
    if observe_fades:
        observation["gradual_edges"] = edges
    return observation


def analyze_windows(source, output, *, seconds, window_seconds, observe_fades=False, observe_media=False):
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
                   "analyzer": "scaled-cut-fade-v1" if observe_fades else "scaled-cut-v1", "ffmpeg": file_identity(ffmpeg),
                   "ffprobe": file_identity(ffprobe)}
        media = None
        if observe_media:
            audio_stream = _run([ffprobe, "-v", "error", *INPUT_POLICY, "-select_streams", "a:0",
                                 "-show_entries", "stream=index", "-of", "csv=p=0", str(source)], deadline)
            media = (clock, bool(audio_stream.strip()))
            binding["media_analyzer"] = "pcm-pts-48k-scaled-insert-v1"
        existing = read_json(output) if output.exists() else None
        observed = []
        if existing is not None:
            observed = existing.get("observations", [])
            if (existing.get("binding") != binding
                    or not isinstance(observed, list) or len(observed) > len(windows)
                    or existing != _report(binding, observed)
                    or any(any(observation.get(k) != v for k, v in window.items())
                           for observation, window in zip(observed, windows))):
                raise ProductionError("REFERENCE_COVERAGE_CONFLICT")
        reused = len(observed)
        for window in windows[reused:]:
            options = (observe_fades, media) if media is not None else (True,) if observe_fades else ()
            observed.append(_observe(source, ffmpeg, window, frames, output, deadline, *options))
            if file_identity(source) != identity:
                raise ProductionError("REFERENCE_SOURCE_CHANGED")
            publish(output, _report(binding, observed))
        if file_identity(source) != identity:
            raise ProductionError("REFERENCE_SOURCE_CHANGED")
        return _report(binding, observed), reused


def _report(binding, observations):
    complete = len(observations) == len(binding["windows"]) and binding["terminal_pts"] is not None
    fades_enabled = binding["analyzer"] == "scaled-cut-fade-v1"
    transitions = {}
    if fades_enabled:
        edges = (edge for row in observations for edge in row.get("gradual_edges", ()))
        stop = observations[-1]["core_frames"][1] if observations else 0
        transitions["fades"] = [span for span in gradual_spans(edges) if complete or span[1] < stop - 1]
    audio, layers = "unknown", "unknown"
    audio_reason, layers_reason = "window_audio_not_implemented", "window_layers_not_implemented"
    if "media_analyzer" in binding:
        layers, layers_reason = ("complete" if complete else "partial"), None
        statuses = {row.get("audio", {}).get("status", "unknown") for row in observations}
        if statuses == {"not_applicable"}:
            audio = "not_applicable"
        elif statuses == {"unknown"}:
            audio = "unknown"
        elif complete and statuses == {"observed"}:
            audio = "complete"
        else:
            audio = "partial"
        reasons = {row["audio"].get("reason") for row in observations
                   if row.get("audio", {}).get("status") == "unknown"}
        if reasons:
            audio_reason = reasons.pop() if len(reasons) == 1 else "audio_window_unknown"
        else:
            audio_reason = None
    return seal({"schema_version": "reference_coverage_v1", **transitions, "binding": binding,
                 "observations": observations,
                 "coverage": {"timeline": "complete" if complete else "partial",
                              "cuts": "complete" if complete else "partial",
                              "audio": audio, "layers": layers,
                              "fades": ("complete" if complete else "partial") if fades_enabled else "unknown"},
                 "missing_reasons": {"audio": audio_reason,
                                     "layers": layers_reason,
                                     "fades": None if fades_enabled else "cross_window_fades_not_implemented",
                                     "terminal_pts": "duration_unavailable" if binding["terminal_pts"] is None else None}},
                "coverage_digest")
