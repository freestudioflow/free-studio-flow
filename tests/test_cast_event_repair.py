import sys
from time import monotonic

import pytest

from fsf.production.cast_event_repair import REQUIRED_CONTROLS, plan_cast_events, registered_event_layers
from fsf.production.contracts import ProductionError
from fsf.production.review_evidence import command_reviewer, parse_timed_observation, review_candidate


def test_review_fallback_reuses_candidate_and_only_requests_unresolved_checks():
    requests=[]

    def first(request, deadline):
        requests.append(request)
        return {**request, "checks": {
            "cast": {"status": "pass", "evidence": "Two independently identified tracks."},
            "equipment": {"status": "unknown"},
        }}

    def second(request, deadline):
        requests.append(request)
        return {**request, "checks": {
            "equipment": {"status": "fail", "evidence": "The gauge moved in the opposite direction."},
        }}

    result=review_candidate("video", "contract", ["cast", "equipment"],
                            {"first": first, "second": second}, monotonic()+10)
    assert [request["candidate_sha256"] for request in requests]==["video", "video"]
    assert requests[1]["checks"]==["equipment"]
    assert [result["checks"][key]["status"] for key in ("cast","equipment")]==["pass","fail"]


def test_command_reviewer_uses_bound_media(tmp_path):
    media=tmp_path/'take.mp4'
    media.touch()
    adapter=command_reviewer([sys.executable,'-c',
        "import json,sys; from pathlib import Path; r=json.load(sys.stdin); "
        "assert Path(r['media']).is_file(); "
        "r['checks']={k:{'status':'pass','evidence':'Candidate opened'} for k in r['checks']}; "
        "print(json.dumps(r))"],media)
    result=review_candidate('candidate','contract',['audio'],{'local':adapter},monotonic()+10)
    assert result['checks']['audio']['evidence']=='Candidate opened'


def test_timed_observations_require_visible_description_and_bound_time():
    data = '{"status":"pass","evidence":"2.1s: Blue worker reaches the valve."}'
    assert parse_timed_observation(data, seconds=4)["status"] == "pass"
    assert parse_timed_observation("**FAIL:** 2.0 seconds: Valve turned the opposite way.", seconds=4)["status"] == "fail"
    assert parse_timed_observation(data, seconds=1) is None
    assert parse_timed_observation("PASS: 2.0s and 2.1s", seconds=4) is None
    assert parse_timed_observation(data.replace("pass", "unknown"), seconds=4) is None


def test_event_jobs_group_only_dependent_layers_and_bind_inputs(tmp_path):
    controls = [tmp_path / f"{index}.npz" for index in range(5)]
    media, tracks, reference = (tmp_path / name for name in ("video", "tracks", "reference"))
    for path in [*controls, media, tracks, reference]:
        path.write_bytes(path.name.encode())
    evidence = [
        dict(frame=1, identity="a", code="ALIGN", route="repair_visible_layers", active_layers=["a", "b"]),
        dict(frame=2, identity="b", code="ALIGN", route="repair_visible_layers", active_layers=["b"]),
        dict(frame=2, identity="c", code="ALIGN", route="repair_visible_layers", active_layers=["c"]),
        dict(frame=3, identity="a", code="UNKNOWN", route="collect_identity_evidence", active_layers=["a"]),
    ]
    kwargs = dict(media=media, tracks=tracks, reference=reference, frame_offset=100)
    gap = plan_cast_events(evidence, controls, backends={"sparse": {"metric_depth"}}, **kwargs)
    assert [job["state"] for job in gap] == ["capability_gap", "capability_gap"]
    jobs = plan_cast_events(evidence[::-1], controls, backends={"dense": REQUIRED_CONTROLS}, **kwargs)
    assert [(job["actors"], job["absolute_range"]) for job in jobs] == [
        (["a", "b"], [101, 103]), (["c"], [102, 103]),
    ]
    assert jobs[0]["backend_candidates"] == ["dense"]
    assert jobs[0]["join_frames"] == [0, 3]
    binding = dict(media=media, tracks=tracks, reference=reference)
    assert registered_event_layers(jobs[0], controls, {"a": 10, "b": 20}, **binding) == {
        1: (controls[1], {10}), 2: (controls[2], {20}),
    }
    controls[1].write_bytes(b"changed")
    with pytest.raises(ProductionError, match="CAST_EVENT_CONTROL_CHANGED"):
        registered_event_layers(jobs[0], controls, {"a": 10, "b": 20}, **binding)
    changed = plan_cast_events(evidence, controls, backends={"dense": REQUIRED_CONTROLS}, **kwargs)
    assert changed[0]["job_digest"] != jobs[0]["job_digest"]
    assert changed[1]["job_digest"] == jobs[1]["job_digest"]
