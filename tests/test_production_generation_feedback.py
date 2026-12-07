from PIL import Image
import pytest

from fsf.production.generation_feedback import GenerationTool, ParameterRange
from fsf.production.repair_diagnosis import (
    compare_measured_candidates, diagnose_window_opening, eligible_donor_ranges, improves_candidate, next_generation_experiments,
    qualify_donor_ranges, qualify_incoming_anchor, rejected_change_families,
    select_measured_cast_anchor, summarize_experiments,
    route_opening_work,
)
from fsf.production.window_quality import WindowQuality
from fsf.production.repair_scope import RepairScopePolicy, scope_allowed_tools


def test_local_identity_gap_cannot_dispatch_whole_window_generation():
    defects = [{"frame": f, "code": "IDENTITY", "identity": "pilot"} for f in (0, 105, 106)]
    route = RepairScopePolicy().route(defects, frame_count=107)
    assert route["affected_frames"] == 3
    assert scope_allowed_tools(route, {"regenerate": "window", "rescan": "measure",
                                      "regenerate_interval": "interval"}) == ["rescan", "regenerate_interval"]
    assert scope_allowed_tools(RepairScopePolicy().route([], frame_count=107),
                               {"regenerate": "window"}) == []


def test_locked_appearance_and_regression_protect_baseline():
    tool = GenerationTool(lambda *_: [], lambda *_: {}, prompt_fields=("staging",),
                          prompt_choices={"staging": ("show_established_face",)})
    with pytest.raises(ValueError, match="approved staging"):
        tool.apply({}, {"prompts": {"staging": "Add a helmet stripe."}})
    assert tool.apply({}, {"prompts": {"staging": "show_established_face"}})
    assert not improves_candidate((45, ["identity", "extra"]), (84, ["identity"]))
    assert not improves_candidate((45, ["identity"]), (10, ["extra"]))
    assert improves_candidate((45, ["identity", "extra"]), (44, ["identity"]))


def test_same_failure_type_at_new_frame_cannot_buy_an_improvement_elsewhere():
    old = [{"frame": 1, "defects": ["extra"]}, {"frame": 2, "defects": ["identity"]},
           {"frame": 3, "defects": ["identity"]}]
    new = [{"frame": 1, "defects": ["extra"]}, {"frame": 4, "defects": ["extra"]}]
    result = compare_measured_candidates(old, new)
    assert not result["retained"]
    assert result["introduced"] == {"extra": [4]}
    assert result["resolved"] == {"identity": [2, 3]}
    assert compare_measured_candidates(old, old[:1])["retained"]


def test_three_regressions_exclude_only_the_isolated_parameter_and_anchor_requires_direct_evidence():
    baseline = {"parameters": {"steps": 8, "seed": 123}}
    regressions = [{"settings": {"parameters": {"steps": steps, "seed": 123}},
                    "recheck": {"retained": False}} for steps in (16, 20, 24)]
    assert rejected_change_families(baseline, regressions) == {"parameters.steps"}
    rows = [{"frame": 1, "subjects": [{"identity": "pilot"}], "defects": []},
            {"frame": 2, "subjects": [{"identity": "pilot", "association": "inferred"}], "defects": []}]
    assert select_measured_cast_anchor(rows, {"pilot"}, before=3) == 1


def test_donor_uses_only_clean_local_ranges_and_rejects_bad_boundaries():
    before = [{"frame": i, "defects": ["identity"] if i in {0, 1, 2, 4} else []} for i in range(6)]
    after = [{"frame": i, "defects": ["duplicate"] if i == 4 else []} for i in range(6)]
    assert eligible_donor_ranges(before, after, core_frames=5) == [(1, 3)]
    black = Image.new("RGB", (3, 3), "black")
    white = Image.new("RGB", (3, 3), "white")
    assert qualify_donor_ranges([black]*6, [black]*6, [(1, 3)], max_edge_error=14)[0]["accepted"]
    assert not qualify_donor_ranges([black]*6, [black, white, black, black, black, black],
                                   [(1, 3)], max_edge_error=14)[0]["accepted"]


def test_boundary_repair_uses_incoming_anchor_and_verifies_tail_identity():
    black = Image.new("RGB", (3, 3))
    white = Image.new("RGB", (3, 3), "white")
    assert not qualify_donor_ranges([black]*4, [black]*4, [(0, 1)], max_edge_error=14)[0]["accepted"]
    assert qualify_incoming_anchor([black]*4, black, max_edge_error=14)["accepted"]
    assert not qualify_incoming_anchor([black]*4, white, max_edge_error=14)["accepted"]
    baseline = [{"frame": i, "defects": ["identity"] if i in (2, 3) else []} for i in range(4)]
    donor = [{"frame": i, "defects": [], "subjects": [{"identity": "pilot"}]} for i in range(4)]
    donor[3]["subjects"][0]["association"] = "inferred"
    assert eligible_donor_ranges(baseline, donor, core_frames=3, include_boundaries=True) == [(2, 3)]


def test_opening_diagnosis_separates_anchor_disagreement_and_generated_drift():
    good = {"frame": 0, "defects": [], "subjects": [{"identity": "pilot"}]}
    unknown = {"frame": 0, "defects": ["CAST_IDENTITY_UNCERTAIN"], "subjects": [{"identity": None}]}
    assert diagnose_window_opening(unknown, unknown, [unknown], [unknown])["route"] == "incoming_reference_unverified"
    assert diagnose_window_opening(good, unknown, [unknown], [unknown])["route"] == "incoming_detector_disagreement"
    assert diagnose_window_opening(good, good, [unknown], [unknown])["route"] == "generated_opening_unverified"
    assert diagnose_window_opening(good, good, [good], [unknown])["route"] == "generated_opening_needs_targeted_review"


def test_matching_anchor_evidence_routes_to_opening_generation():
    actor = {"identity": "pilot", "closest": "pilot", "similarity": .7, "box": [.1, .1, .4, .8]}
    good = {"frame": 0, "defects": [], "subjects": [actor]}
    weak = {"frame": 0, "defects": ["CAST_IDENTITY_UNCERTAIN"],
            "subjects": [dict(actor, identity=None, similarity=.61)]}
    assert route_opening_work(good, weak, [weak], [weak])["action"] == "test_controlled_short_opening"
    assert route_opening_work(weak, weak, [weak], [weak])["action"] == "reverify_incoming_anchor"


def test_repeated_rejections_do_not_displace_executed_settings():
    tool = GenerationTool(lambda *_: [], lambda *_: {}, {"steps": ParameterRange(8, 24, True)})
    current = {"parameters": {"steps": 16}}
    old = {"parameters": {"steps": 12}}
    history = [{"tool": "render", "settings": old, "outcome": ["CAST_DUPLICATE"]}]
    history += [{"reason": "previously executed", "proposal": old}] * 100
    summary = summarize_experiments(history)
    assert summary["rejected"] == [{"reason": "previously executed", "proposal": old, "count": 100}]
    assert summary["executed"][0]["outcome"] == ["CAST_DUPLICATE"]
    assert [row["parameters"]["steps"] for row in next_generation_experiments(tool, current, history)] == [
        8, 20, 24,
    ]


def test_vehicle_repair_changes_backend_controls_and_rejects_repeated_settings():
    original = Image.new("RGB", (2, 2))
    defect = {"frame": 1, "code": "TRAJECTORY", "identity": "aircraft"}
    rendered = []

    def render(images, segment, scope, settings, deadline):
        rendered.append(settings)
        return [Image.new("RGB", images[1].size, "white")]

    def propose(request, previews, deadline):
        assert request["identity"] == "aircraft"
        if not request["previous_proposals"]:
            return {"tool": "flight", "changes": {"controls": ["trajectory"]}}
        return {"tool": "flight", "changes": {"controls": ["depth", "trajectory"],
                                             "parameters": {"strength": .9}}}

    backend = GenerationTool(render, lambda *_: {"controls": ["depth"]},
                             {"strength": ParameterRange(0, 1)}, (),
                             ("depth", "trajectory"), ("depth",))
    quality = WindowQuality({"motion": lambda *_: [defect]}, {}, planner=propose,
                            tools={("motion", "TRAJECTORY"): {"flight": backend}})
    segment = {"segment_id": "window"}
    frames = [original, original, original]
    failures = quality.verify(frames, segment)
    history = []
    assert quality.repair(frames, segment, failures, float("inf"), history=history) == frames
    result = quality.repair(frames, segment, failures, float("inf"), history=history)
    assert result[0] is original and result[2] is original
    assert result[1].getpixel((0, 0)) == (255, 255, 255)
    assert rendered == [{"controls": ["depth", "trajectory"], "parameters": {"strength": .9}}]
    assert quality.repair(frames, segment, failures, float("inf"), history=history) == frames
    assert len(rendered) == 1
