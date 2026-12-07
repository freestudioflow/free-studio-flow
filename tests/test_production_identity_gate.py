from fsf.production.identity_gate import CastDetection, CastFrame, CastObligation, verify_cast
from fsf.production.identity_gate import bridge_confirmed_cast_intervals, reconcile_cast_observations


def test_partial_occlusion_requires_two_anchors_and_no_required_reveal():
    visible = CastFrame((CastObligation("diver", "visible"),), (CastDetection("1", "diver"),))
    partial = CastFrame((CastObligation("diver", "partial"),), ())
    reveal = CastFrame((CastObligation("diver", "partial", must_reveal=True),), ())
    assert not verify_cast([visible, partial, partial, visible])
    assert verify_cast([visible, partial])[0]["code"] == "CAST_OCCLUSION_UNRESOLVED"
    assert verify_cast([visible, reveal, visible])[0]["code"] == "CAST_REQUIRED_IDENTITY_MISSING"


def test_regional_scan_recovers_missed_identity_but_preserves_extra_people():
    expected = (CastObligation("pilot", "visible"),)
    assert not verify_cast([CastFrame(expected, ())], reassess=lambda _: [CastDetection("1", "pilot")])
    extra = CastFrame(expected, (CastDetection("2", "stranger"),))
    assert verify_cast([extra], reassess=lambda _: [CastDetection("1", "pilot")]) == [
        {"code": "CAST_UNEXPECTED_PERSON", "frame": 0, "identity": "stranger"}
    ]
    duplicate = CastFrame(expected, (CastDetection("1", "pilot"), CastDetection("2", "pilot")))
    assert verify_cast([duplicate])[0]["code"] == "CAST_DUPLICATE_TRACKS"


def test_track_cannot_change_identity():
    expected = (CastObligation("first", "visible"), CastObligation("second", "visible"))
    first = CastFrame(expected, (CastDetection("1", "first"), CastDetection("2", "second")))
    second = CastFrame(expected, (CastDetection("1", "second"), CastDetection("2", "first")))
    assert {item["code"] for item in verify_cast([first, second])} == {"CAST_TRACK_IDENTITY_CHANGED"}


def test_contiguous_confidence_drop_needs_full_unique_roster_and_both_anchors():
    def frames():
        return [{"frame": i, "defects": ["CAST_IDENTITY_UNCERTAIN"] if 2 <= i <= 7 else [],
                 "subjects": [
                     {"identity": None if 2 <= i <= 7 else "pilot", "closest": "pilot",
                      "similarity": .60, "box": [.1 + i*.002, .1, .25 + i*.002, .5]},
                     {"identity": "observer", "closest": "observer", "similarity": .7,
                      "box": [.6, .1, .8, .5]},
                 ]} for i in range(10)]

    rows = frames()
    bridge_confirmed_cast_intervals(rows, max_gap_frames=8, minimum_similarity=.575)
    assert all(not row["defects"] for row in rows)
    assert rows[5]["subjects"][0]["support_frames"] == [0, 1, 8, 9]
    for mutate in (
        lambda rows: rows[4]["subjects"].pop(),
        lambda rows: rows[4]["defects"].append("CAST_COUNT_EXCESS"),
        lambda rows: rows[4]["subjects"][0].update(closest="observer"),
        lambda rows: rows[4]["subjects"][0].update(box=[.6, .1, .8, .5]),
    ):
        rows = frames()
        mutate(rows)
        bridge_confirmed_cast_intervals(rows, max_gap_frames=8, minimum_similarity=.575)
        assert rows[4]["defects"]


def test_detector_agreement_can_resolve_weak_identity_without_hiding_extra_tracks():
    evidence = {"identity": None, "closest": "observer", "similarity": .60,
                "box": [.1, .1, .3, .5]}
    primary = [{"frame": 0, "subjects": [evidence], "defects": ["CAST_IDENTITY_UNCERTAIN"]}]
    confirm = [{"frame": 0, "subjects": [dict(evidence, identity="observer")], "defects": []}]
    merged, diagnosis = reconcile_cast_observations(primary, confirm)
    assert merged[0]["defects"] == []
    assert diagnosis[0]["resolved_identities"] == ["observer"]
    assert primary[0]["subjects"][0]["identity"] is None
    assert reconcile_cast_observations(primary, primary)[0][0]["defects"]
    confirm[0]["defects"] = ["CAST_COUNT_EXCESS"]
    assert "CAST_COUNT_EXCESS" in reconcile_cast_observations(primary, confirm)[0][0]["defects"]
