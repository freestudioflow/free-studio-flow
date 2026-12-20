"""Coverage checkpoints preserve source PTS and resume without decoding accepted windows."""
from fractions import Fraction
import json
import subprocess

import pytest

from fsf.cli.reference import main
from fsf.conformance.media import ensure_media_tools_on_path
from fsf.production import reference_coverage as coverage


def test_vfr_core_and_context_with_missing_terminal_pts():
    windows, terminal = coverage._windows([(100, 20), (120, 50), (170, 10), (180, None)],
                                         Fraction(1, 100), Fraction(1, 2))
    assert terminal is None
    assert [window["core_frames"] for window in windows] == [[0, 1], [1, 2], [2, 4]]
    assert [window["core_pts"] for window in windows] == [[100, 120], [120, 170], [170, None]]
    assert windows[1]["context_frames"] == [0, 4]


def test_coverage_checkpoint_resume_and_source_conflict(tmp_path, monkeypatch, capsys):
    ffmpeg, ffprobe = ensure_media_tools_on_path()
    assert ffmpeg and ffprobe
    source, report = tmp_path / "colors.mp4", tmp_path / "coverage.json"
    subprocess.run([ffmpeg, "-v", "error", "-f", "lavfi", "-i", "color=black:s=48x48:r=4:d=1",
                    "-f", "lavfi", "-i", "color=white:s=48x48:r=4:d=1",
                    "-filter_complex", "concat=n=2:v=1:a=0", "-c:v", "mpeg4", str(source)],
                   check=True, timeout=25)
    args = ["coverage", str(source), "--out", str(report), "--window-seconds", "1"]
    observe = coverage._observe

    def interrupt(*args):
        if args[2]["core_frames"][0]:
            raise KeyboardInterrupt
        return observe(*args)

    monkeypatch.setattr(coverage, "_observe", interrupt)
    assert main(args) == 130
    capsys.readouterr()
    partial = json.loads(report.read_bytes())
    assert len(partial["observations"]) == 1 and partial["coverage"]["cuts"] == "partial"

    def remaining(*args):
        assert args[2]["core_frames"][0] == 4
        return observe(*args)

    monkeypatch.setattr(coverage, "_observe", remaining)
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out)["reused"] == 1
    complete = json.loads(report.read_bytes())
    assert complete["observations"][0]["cuts"] == []
    assert complete["observations"][1]["cuts"][0]["frame"] == 4
    assert complete["coverage"] == {"timeline": "complete", "cuts": "complete",
                                    "audio": "unknown", "layers": "unknown", "fades": "unknown"}
    before = report.read_bytes()
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out)["reused"] == 2
    assert report.read_bytes() == before
    assert main([*args[:-1], "2"]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "REFERENCE_COVERAGE_CONFLICT"


def test_fade_across_windows_resumes_without_publishing_a_truncated_span(tmp_path, monkeypatch, capsys):
    ffmpeg, _ = ensure_media_tools_on_path()
    source, report = tmp_path / "fade.mp4", tmp_path / "coverage.json"
    subprocess.run([ffmpeg, "-v", "error", "-f", "lavfi", "-i",
                    "color=white:s=48x48:r=16:d=3,fade=t=in:st=0:d=2",
                    "-c:v", "mpeg4", str(source)], check=True, timeout=25)
    args = ["coverage", str(source), "--out", str(report), "--window-seconds", "1", "--observe-fades"]
    observe = coverage._observe

    def interrupt(*args):
        if args[2]["core_frames"][0]:
            raise KeyboardInterrupt
        return observe(*args)

    monkeypatch.setattr(coverage, "_observe", interrupt)
    assert main(args) == 130
    capsys.readouterr()
    partial = json.loads(report.read_bytes())
    assert partial["coverage"]["fades"] == "partial"
    assert partial["fades"] == []
    monkeypatch.setattr(coverage, "_observe", observe)
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out)["reused"] == 1
    complete = json.loads(report.read_bytes())
    assert complete["coverage"]["fades"] == "complete"
    assert len(complete["fades"]) == 1
    start, end = complete["fades"][0]
    assert start < 16 < end
    assert main(args[:-1]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "REFERENCE_COVERAGE_CONFLICT"


@pytest.mark.parametrize("audio_seconds", [1, 2])
def test_coverage_observes_audio_and_scaled_insert(tmp_path, capsys, audio_seconds):
    ffmpeg, _ = ensure_media_tools_on_path()
    source, report = tmp_path / "media.mp4", tmp_path / "coverage.json"
    subprocess.run([
        ffmpeg, "-v", "error", "-f", "lavfi", "-i",
        "color=black:s=64x64:r=8:d=2,drawbox=x=16:y=16:w=32:h=32:color=white:t=fill",
        "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=44100:duration={audio_seconds}",
        "-c:v", "libx264", "-c:a", "alac", str(source),
    ], check=True, timeout=25)
    args = ["coverage", str(source), "--out", str(report), "--window-seconds", "1", "--observe-media"]
    assert main(args) == 0
    capsys.readouterr()
    first = report.read_bytes()
    result = json.loads(first)
    assert result["coverage"]["layers"] == "complete"
    first_audio, second_audio = [row["audio"] for row in result["observations"]]
    assert first_audio["core_samples"] == [0, 48000]
    if audio_seconds == 2:
        assert result["coverage"]["audio"] == "complete"
        assert second_audio["core_samples"] == [48000, 96000]
    else:
        assert result["coverage"]["audio"] == "partial"
        assert second_audio == {"status": "unknown", "reason": "audio_interval_uncovered"}
    assert [row["layers"][0]["range"] for row in result["observations"]] == [[0, 8], [8, 16]]
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out)["reused"] == 2
    assert report.read_bytes() == first


@pytest.mark.parametrize(("audio_filter", "status", "reason"), [
    (None, "not_applicable", "no_audio_stream"),
    ("asetpts=PTS+floor(T*2)/(4*TB)", "unknown", "audio_pts_discontinuous"),
])
def test_coverage_audio_missing_or_discontinuous(tmp_path, audio_filter, status, reason):
    ffmpeg, _ = ensure_media_tools_on_path()
    source = tmp_path / "media.mkv"
    command = [ffmpeg, "-v", "error", "-f", "lavfi", "-i", "color=black:s=64x64:r=8:d=1"]
    if audio_filter:
        command.extend(["-f", "lavfi", "-i", "sine=sample_rate=48000:duration=1",
                        "-af", audio_filter, "-c:a", "pcm_s16le"])
    subprocess.run([*command, "-c:v", "ffv1", str(source)], check=True, timeout=25)
    result, _ = coverage.analyze_windows(source, tmp_path / "report.json",
                                         seconds=30, window_seconds=1, observe_media=True)
    assert result["coverage"]["audio"] == status
    assert result["observations"][0]["audio"] == {"status": status, "reason": reason}


def test_audio_summary_preserves_specific_and_mixed_reasons():
    binding = {"windows": [{}, {}], "terminal_pts": 2,
               "analyzer": "scaled-cut-v1", "media_analyzer": "test"}
    discontinuous = {"audio": {"status": "unknown", "reason": "audio_pts_discontinuous"}}
    uncovered = {"audio": {"status": "unknown", "reason": "audio_interval_uncovered"}}
    same = coverage._report(binding, [discontinuous, discontinuous])
    mixed = coverage._report(binding, [discontinuous, uncovered])
    assert same["coverage"]["audio"] == mixed["coverage"]["audio"] == "unknown"
    assert same["missing_reasons"]["audio"] == "audio_pts_discontinuous"
    assert mixed["missing_reasons"]["audio"] == "audio_window_unknown"
