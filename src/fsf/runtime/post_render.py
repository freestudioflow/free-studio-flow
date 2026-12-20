"""Bounded FFmpeg editing with rational clocks, no looping or freeze padding."""
from fractions import Fraction
from contextvars import ContextVar
from pathlib import Path
import os
import shutil
from tempfile import TemporaryDirectory

from fsf.assembly.fast_assembly import require_ffmpeg
from fsf.conformance.digest import canonical_contract_digest as digest
from fsf.core.asset_library import _no_links
from fsf.core.edit_store import EditStoreError, edit_lock, read_json
from fsf.core.editing import inspect_edit
from fsf.executors.subprocess_safety import run_safe_subprocess
from fsf.runtime.post_sources import PostError, file_sha, safe_file

FFMPEG_CALLS = ContextVar("post_ffmpeg_calls", default=None)


def run_ffmpeg(arguments, cwd):
    counter = FFMPEG_CALLS.get()
    if counter is not None:
        counter["ffmpeg_calls"] += 1
    from fsf.runtime.audio_mix import ACTIVE_DEADLINE
    from fsf.core.audio_edit import AudioError
    deadline = ACTIVE_DEADLINE.get()
    try:
        result = run_safe_subprocess([require_ffmpeg(), "-nostdin", "-y", *map(str, arguments)],
                                     cwd=cwd, timeout_seconds=deadline.remaining() if deadline else 120)
        if getattr(result, "timed_out", False):
            raise AudioError("AUDIO_DEADLINE_EXCEEDED") if deadline else PostError("POST_RENDER")
        if result.returncode != 0:
            if deadline and ("no such filter" in result.stderr.casefold() or "filter not found" in result.stderr.casefold()):
                raise AudioError("AUDIO_FILTER_UNAVAILABLE")
            raise AudioError("AUDIO_ANALYSIS_FAILED") if deadline else PostError("POST_RENDER")
        font_log = result.stderr.casefold()
        if ("glyph" in font_log and "not found" in font_log or "failed to find any fallback" in font_log):
            raise PostError("POST_SUBTITLE_FONT")
        return result
    except (PostError, AudioError):
        raise
    except TimeoutError:
        raise AudioError("AUDIO_DEADLINE_EXCEEDED") if deadline else PostError("POST_RENDER") from None
    except Exception:
        raise AudioError("AUDIO_ANALYSIS_FAILED") if deadline else PostError("POST_RENDER") from None


def tool_version():
    return run_ffmpeg(["-version"], None).stdout.splitlines()[0]


def _stamp(frame, clock):
    ms = round(Fraction(frame * clock["den"] * 1000, clock["num"]))
    seconds, milli = divmod(ms, 1000)
    minutes, sec = divmod(seconds, 60)
    hours, minute = divmod(minutes, 60)
    return f"{hours:02}:{minute:02}:{sec:02},{milli:03}"


def _render_segment(args, destination, cache, key):
    entry = cache / key
    with edit_lock(entry.with_suffix(".json")):
        try:
            video = safe_file(entry, "clip.mp4")
            recorded = read_json(safe_file(entry, "identity.json"))
            if recorded == {"sha256": file_sha(video)}:
                shutil.copyfile(video, destination)
                if file_sha(destination) == recorded["sha256"]:
                    return recorded["sha256"], True
        except (OSError, PostError, EditStoreError, ValueError):
            pass
        run_ffmpeg([*args, destination], destination.parent)
        actual = file_sha(destination)
        with TemporaryDirectory(prefix=".clip-", dir=cache) as temporary:
            stage = Path(temporary) / "entry"
            stage.mkdir()
            shutil.copyfile(destination, stage / "clip.mp4")
            (stage / "identity.json").write_text(f'{{"sha256":"{actual}"}}', encoding="ascii")
            if not entry.exists() and not entry.is_symlink():
                stage.rename(entry)
            elif entry.is_dir():
                try:
                    _no_links(entry)
                    os.replace(stage / "clip.mp4", entry / "clip.mp4")
                    os.replace(stage / "identity.json", entry / "identity.json")
                except (OSError, ValueError):
                    # The rendered destination can still be used for this delivery.
                    pass
        return actual, False


def render(edit, settings, sources, folder, *, preview_range=None, segment_cache=None, segment_receipts=None):
    folder.mkdir(parents=True, exist_ok=True)
    clock = edit["clock_rate"]
    fps = Fraction(clock["num"], clock["den"])
    rate = f"{clock['num']}/{clock['den']}"
    view = inspect_edit(edit)
    clips = edit["clips"]
    preview_start = None
    if preview_range:
        clip_id, start, end = preview_range
        selected = [c for c in view["clips"] if c["clip_id"] == clip_id]
        if len(selected) != 1 or type(start) is not int or type(end) is not int or not 0 <= start < end <= selected[0]["out_frame"] - selected[0]["in_frame"]:
            raise PostError("POST_PREVIEW_RANGE")
        preview_start = selected[0]["timeline_start_frame"] + start
        clips = [{**selected[0], "in_frame": selected[0]["in_frame"] + start, "out_frame": selected[0]["in_frame"] + end}]
    has_audio = lambda source_id: any(s.get("codec_type") == "audio" for s in sources[source_id]["raw"].get("streams", []))
    audio = settings["audio"] != "strip" and (settings["audio"] == "require" or any(has_audio(c["source_id"]) for c in clips))
    segments, frame_counts = [], []
    if segment_cache is not None:
        encoder_sha = file_sha(Path(require_ffmpeg()).resolve())
        source_hashes = {str(source["path"]): source["binding"]["sha256"] for source in sources.values()}
    layers = sorted(edit.get("video_layers", []), key=lambda layer: (layer["z"], layer["layer_id"]))
    for index, clip in enumerate(clips):
        source = sources[clip["source_id"]]
        count = clip["out_frame"] - clip["in_frame"]
        duration = float(count / fps)
        destination = folder / f"clip_{index:04}.mp4"
        args = ["-i", source["path"]]
        present = has_audio(clip["source_id"])
        if audio and not present:
            args += ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]
        vf = f"fps={rate},trim=start_frame={clip['in_frame']}:end_frame={clip['out_frame']},setpts=PTS-STARTPTS,scale={settings['width']}:{settings['height']}:force_original_aspect_ratio=decrease,pad={settings['width']}:{settings['height']}:(ow-iw)/2:(oh-ih)/2,setsar=1"
        clip_offset = preview_range[1] if preview_range else 0
        graphics = []
        for layer in layers:
            if layer["clip_id"] != clip["clip_id"]:
                continue
            left = max(layer["start_frame"], clip_offset)
            right = min(layer["end_frame"], clip_offset + count)
            if left < right:
                graphics.append((layer, left, right))
        if graphics:
            chains = [f"[0:v:0]{vf}[base0]"]
            first_input = 2 if audio and not present else 1
            for number, (layer, left, right) in enumerate(graphics):
                args += ["-i", sources[layer["source_id"]]["path"]]
                first = layer["source_in"] + left - layer["start_frame"]
                last = first + right - left
                offset = left - clip_offset
                chains.append(
                    f"[{first_input + number}:v:0]fps={rate},trim=start_frame={first}:end_frame={last},"
                    f"setpts=PTS-STARTPTS+{offset}*{clock['den']}/{clock['num']}/TB,"
                    f"scale={layer['width']}:{layer['height']}[layer{number}]"
                )
                chains.append(
                    f"[base{number}][layer{number}]overlay=x={layer['x']}:y={layer['y']}:"
                    f"eof_action=pass:repeatlast=0:enable='gte(n,{offset})*lt(n,{right - clip_offset})'"
                    f"[base{number + 1}]"
                )
            args += ["-filter_complex_threads", "1", "-filter_complex", ";".join(chains),
                     "-map", f"[base{len(graphics)}]"]
        else:
            args += ["-map", "0:v:0", "-vf", vf]
        args += ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-r", rate, "-t", f"{duration:.9f}"]
        if audio:
            start_seconds = float(clip["in_frame"] / fps) if present else 0
            args += ["-map", "0:a:0" if present else "1:a:0", "-af", f"atrim=start={start_seconds:.9f}:end={start_seconds + duration:.9f},asetpts=PTS-STARTPTS,apad=whole_dur={duration:.9f}", "-ar", "48000", "-ac", "2", "-c:a", "aac"]
        else:
            args += ["-an"]
        if segment_cache is None:
            run_ffmpeg([*args, destination], folder)
        else:
            key = digest({"version": 1, "encoder_sha256": encoder_sha,
                          "arguments": [source_hashes.get(str(arg), str(arg)) for arg in args]})
            output_sha, reused = _render_segment(args, destination, segment_cache, key)
            segment_receipts.append({"clip_id": clip["clip_id"], "render_digest": key,
                                     "output_sha256": output_sha, "reused": reused})
        segments.append(destination)
        frame_counts.append(count)
    captions = None
    if settings["subtitles"] != "none":
        selected_cues = [cue for cue in view["cues"] if cue["track_id"] == settings["subtitle_track"]]
        lines, number = [], 1
        for cue in selected_cues:
            start, end = cue["timeline_start_frame"], cue["timeline_end_frame"]
            if preview_start is not None:
                start, end = max(start, preview_start) - preview_start, min(end, preview_start + sum(frame_counts)) - preview_start
            if end <= start:
                continue
            text = "\n".join(line for line in cue["text"].splitlines() if line.strip())
            if not text or "\0" in text:
                raise PostError("POST_SUBTITLE_TEXT")
            lines += [str(number), f"{_stamp(start, clock)} --> {_stamp(end, clock)}", text, ""]
            number += 1
        captions = folder / "captions.srt"
        captions.write_text("\n".join(lines) + "\n", encoding="utf-8")
    args, filters, inputs = [], [], []
    for index, (segment, count) in enumerate(zip(segments, frame_counts)):
        args += ["-i", segment]
        filters.append(f"[{index}:v]fps={rate},trim=end_frame={count},setpts=PTS-STARTPTS[v{index}]")
        inputs.append(f"[v{index}]")
        if audio:
            duration = float(count / fps)
            filters.append(f"[{index}:a]apad=whole_dur={duration:.9f},atrim=duration={duration:.9f},asetpts=PTS-STARTPTS[a{index}]")
            inputs.append(f"[a{index}]")
    filters.append("".join(inputs) + f"concat=n={len(segments)}:v=1:a={int(audio)}[vc]" + ("[ac]" if audio else ""))
    video_label = "[vc]"
    if settings["subtitles"] == "burned" and captions is not None:
        filters.append("[vc]subtitles=filename=captions.srt[burned]")
        video_label = "[burned]"
    destination = folder / "movie.mp4"
    args += ["-filter_complex", ";".join(filters), "-map", video_label, "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-r", rate,
             "-t", f"{float(sum(frame_counts) / fps):.9f}"]
    args += ["-map", "[ac]", "-c:a", "aac", "-ar", "48000", "-ac", "2"] if audio else ["-an"]
    run_ffmpeg([*args, destination], folder)
    from fsf.conformance.media import SafeFfprobeRunner
    raw = SafeFfprobeRunner().probe(destination)
    video = next((s for s in raw.get("streams", []) if s.get("codec_type") == "video"), {})
    if int(video.get("nb_frames", -1)) != sum(frame_counts):
        raise PostError("POST_FRAME_COUNT")
    return destination, captions
