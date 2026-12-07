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
