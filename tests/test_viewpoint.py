"""Exercise the viewpoint CLI with a real, synthetic media timeline."""
from hashlib import sha256
import json
import subprocess

import pytest

from fsf.cli.production import main
from fsf.conformance.media import ensure_media_tools_on_path
from fsf.production import viewpoint
from fsf.production.contracts import seal


@pytest.fixture(scope="module")
def source(tmp_path_factory):
    ffmpeg, ffprobe = ensure_media_tools_on_path()
    assert ffmpeg and ffprobe
    media = tmp_path_factory.mktemp("viewpoint") / "source.mp4"
    subprocess.run(
        [ffmpeg, "-v", "error", "-f", "lavfi", "-i", "color=blue:s=48x48:r=4:d=1",
         "-c:v", "mpeg4", "-video_track_timescale", "16384", str(media)],
        check=True, timeout=25,
    )
    return media


@pytest.fixture
def inputs(source):
    rate = {"num": 4, "den": 1}
    brief = {
        "schema_version": "fsf_viewpoint_brief_v1",
        "source_sha256": sha256(source.read_bytes()).hexdigest(),
        "source_frames": [0, 4],
        "source_pts": [0, 16384],
        "source_time_base": {"num": 1, "den": 16384},
        "subject_id": "actor",
        "target_view": "first_person",
        "controls": {"camera_path": "c" * 64},
        "delivery": {"frames": 4, "clock": rate, "resolution": [48, 48]},
    }
    adapter = {
        "schema_version": "fsf_viewpoint_adapter_v1",
        "adapter_id": "test-1",
        "model_id": "fixture/model-1",
        "model_sha256": "1" * 64,
        "controls": ["camera_path"],
        "clocks": [rate],
        "max_frames": 16,
        "max_resolution": [48, 48],
    }
    return brief, adapter


@pytest.fixture
def cli(tmp_path, capsys, source):
    def invoke(operation, first, second, *, error=None):
        paths = [tmp_path / name for name in ("first.json", "second.json")]
        for path, document in zip(paths, (first, second)):
            path.write_text(json.dumps(document), encoding="utf-8")
        status = main([operation, *map(str, paths), str(source)])
        response = json.loads(capsys.readouterr().out)
        if error is not None:
            assert status == 2
            assert response["error"]["code"] == error
            return
        assert status == 0, response
        return response["result"]

    return invoke


def receipt_for(plan, **changes):
    return seal({
        "schema_version": "fsf_viewpoint_receipt_v1",
        "plan_digest": plan["plan_digest"],
        "output_sha256": plan["brief"]["source_sha256"],
        "occlusion": "unknown",
        **changes,
    }, "receipt_digest")


def test_two_adapters_share_brief_but_not_receipts(cli, inputs):
    brief, adapter = inputs
    plans = [
        cli("viewpoint-plan", brief, profile)
        for profile in (adapter, {**adapter, "adapter_id": "test-2",
                                  "model_id": "fixture/model-2", "model_sha256": "2" * 64})
    ]
    for plan in plans:
        result = cli("viewpoint-verify", plan, receipt_for(plan))
        assert result["scope"] == "technical_delivery"
        assert result["timing"]["frames"] == 4
    assert plans[0]["brief"] == plans[1]["brief"] == brief
    assert plans[0]["plan_digest"] != plans[1]["plan_digest"]
    cli("viewpoint-verify", plans[0], receipt_for(plans[1]), error="VIEWPOINT_RECEIPT_BINDING")


def test_viewpoint_source_subclip(cli, inputs):
    brief, adapter = inputs
    subclip = {**brief, "source_frames": [1, 3], "source_pts": [4096, 12288],
               "delivery": {**brief["delivery"], "frames": 2}}
    assert cli("viewpoint-plan", subclip, adapter)["brief"] == subclip


@pytest.mark.parametrize(("brief_changes", "adapter_changes", "error"), [
    ({}, {"controls": []}, "VIEWPOINT_CAPABILITY_GAP"),
    ({"source_pts": [0, 16000]}, {}, "VIEWPOINT_CLOCK"),
    ({"source_sha256": "e" * 64}, {}, "VIEWPOINT_SOURCE_CHANGED"),
    ({"source_pts": [4096, 20480]}, {}, "VIEWPOINT_SOURCE_TIMELINE"),
    ({"source_frames": [0, 5]}, {}, "VIEWPOINT_SOURCE_TIMELINE"),
])
def test_viewpoint_rejects_invalid_source_or_adapter(cli, inputs, brief_changes, adapter_changes, error):
    brief, adapter = inputs
    cli("viewpoint-plan", {**brief, **brief_changes}, {**adapter, **adapter_changes}, error=error)


def test_viewpoint_rejects_output_hash_mismatch(cli, inputs):
    plan = cli("viewpoint-plan", *inputs)
    cli("viewpoint-verify", plan, receipt_for(plan, output_sha256="d" * 64),
        error="VIEWPOINT_OUTPUT_CHANGED")


def test_viewpoint_verify_requires_ffprobe(cli, inputs, monkeypatch):
    plan = cli("viewpoint-plan", *inputs)
    monkeypatch.setattr(viewpoint, "ensure_media_tools_on_path", lambda: (None, None))
    cli("viewpoint-verify", plan, receipt_for(plan), error="VIEWPOINT_OUTPUT_PROBE")


def test_viewpoint_remux_fixes_container_rounding_without_changing_frames(tmp_path):
    ffmpeg, _ = ensure_media_tools_on_path()
    source = tmp_path / "rounded.mp4"
    output = tmp_path / "exact.mp4"
    subprocess.run([ffmpeg, "-v", "error", "-f", "lavfi", "-i", "color=blue:s=48x48:r=16",
                    "-frames:v", "17", "-c:v", "libx264", "-movie_timescale", "1000",
                    "-video_track_timescale", "16384", str(source)], check=True, timeout=25)
    # Reproduce a muxer that rounds the edit-list duration down to 1062 ms.
    data = bytearray(source.read_bytes())
    edit_list = data.index(b"elst")
    assert data[edit_list + 4:edit_list + 12] == bytes.fromhex("0000000000000001")
    data[edit_list + 12:edit_list + 16] = (1062).to_bytes(4, "big")
    source.write_bytes(data)
    brief = {
        "schema_version": "fsf_viewpoint_brief_v1", "source_sha256": "a" * 64,
        "source_frames": [0, 17], "source_pts": [0, 17], "source_time_base": {"num": 1, "den": 16},
        "subject_id": "actor", "target_view": "first_person", "controls": {"camera_path": "b" * 64},
        "delivery": {"frames": 17, "clock": {"num": 16, "den": 1}, "resolution": [48, 48]},
    }
    adapter = {
        "schema_version": "fsf_viewpoint_adapter_v1", "adapter_id": "test", "model_id": "fixture",
        "model_sha256": "c" * 64, "controls": ["camera_path"], "clocks": [brief["delivery"]["clock"]],
        "max_frames": 17, "max_resolution": [48, 48],
    }
    plan = viewpoint._plan(brief, adapter)
    receipt = receipt_for(plan, output_sha256=sha256(source.read_bytes()).hexdigest())
    with pytest.raises(viewpoint.ProductionError, match="FEATURE_MEDIA_CLOCK"):
        viewpoint.verify(plan, receipt, source)
    result = viewpoint.remux(plan, receipt, source, output)
    assert result["verification"]["timing"]["seconds"] == [17, 16]
    assert result["source_receipt_digest"] == receipt["receipt_digest"]
    assert result["decoded_video_hash"].startswith("SHA256=")
    assert sha256(source.read_bytes()).hexdigest() == receipt["output_sha256"]
