"""Cover provider-neutral evidence routing and the brief exception boundary."""

import hashlib
import json

from fsf.cli.production import main
from fsf.production.contracts import digest


def test_guidance_cli_routes_evidence_without_dispatch(tmp_path, capsys):
    candidate = tmp_path / "clip"
    candidate.write_bytes(b"candidate")
    brief = {"frames": 8, "checks": {
        "silhouette": {"target": "dancer", "range": [0, 8]},
        "camera": {"target": "stage", "range": [0, 8], "protect": True},
    }, "exceptions": [
        {"check": "silhouette", "target": "dancer", "change": "stretched-shadow", "range": [2, 4]},
    ]}
    protected = {"status": "pass", "evidence": "Camera matches the locked track"}
    defect = {"status": "fail", "target": "dancer", "frames": [2, 3],
              "observed_change": "stretched-shadow", "evidence": "Shadow silhouette stretched"}
    report = {"candidate_sha256": hashlib.sha256(candidate.read_bytes()).hexdigest(),
              "contract_sha256": digest(brief), "checks": {"camera": protected}}

    def route():
        args = ["guide-window", str(tmp_path / "brief.json"), str(candidate),
                str(tmp_path / "review.json"), str(tmp_path / "tools.json")]
        for name, value in (("brief", brief), ("review", report),
                            ("tools", {"replace-layer": "interval", "regenerate": "window"})):
            (tmp_path / f"{name}.json").write_text(json.dumps(value), encoding="utf-8")
        assert main(args) == 0
        return json.loads(capsys.readouterr().out)["result"]

    assert route()["action"] == "review"
    report["checks"]["silhouette"] = defect
    assert route()["action"] == "accept"
    defect["frames"] = [2, 3, 4, 5, 6]
    result = route()
    assert result["action"] == "repair"
    assert result["route"]["kind"] == "widespread"
    assert result["allowed_tools"] == ["replace-layer"]
    assert result["protected"] == [{"check": "camera", "target": "stage", "range": [0, 8]}]
    assert result["route"]["intervals"] == [{"code": "silhouette", "identity": "dancer",
                                              "start": 4, "stop": 7}]
    assert result["recheck_boundaries"] == [4, 7]
    candidate.write_bytes(b"another candidate")
    assert route()["reason"] == "invalid_binding"


def test_numeric_guidance_derives_failures_and_requires_complete_evidence():
    from fsf.production.take_guidance import guide_window

    brief = {"frames": 3, "checks": {
        "unexpected-parts": {"target": "performer", "range": [0, 3], "bounds": {"min": 0, "max": 0}},
        "visibility": {"target": "indicator", "range": [2, 3], "bounds": {"min": 1, "max": 1}},
    }}
    sha = "a" * 64
    excess = {"target": "performer", "evidence": "Part counts from tracked regions.",
              "observations": [{"frame": i, "value": int(i == 1)} for i in range(3)]}
    visibility = {"target": "indicator", "evidence": "Visible pixels in the measured region.",
                  "observations": [{"frame": 2, "value": 1}]}
    report = {"candidate_sha256": sha, "contract_sha256": digest(brief),
              "checks": {"unexpected-parts": excess, "visibility": visibility}}
    capabilities = {"replace-region": "interval"}
    outcome = guide_window(brief, sha, report, capabilities)
    assert outcome["action"] == "repair"
    assert outcome["route"]["intervals"][0]["start"] == 1
    excess["observations"].pop()
    assert guide_window(brief, sha, report, capabilities)["action"] == "review"
