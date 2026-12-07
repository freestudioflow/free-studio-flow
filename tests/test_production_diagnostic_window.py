from hashlib import sha256

import pytest

from fsf.production.contracts import ProductionError
from fsf.production.diagnostic_window import prepare_diagnostic_window
from fsf.production.regional_identity import compare_crop_scores


def test_downstream_probe_never_reserves_space_in_production(tmp_path):
    reference = tmp_path / "planned.png"
    reference.write_bytes(b"plan-bound-image")
    plan = {"windows": [{"index": 2, "deliver": [24, 48], "first": {
        "reference": reference.name, "frame": 24, "sha256": sha256(reference.read_bytes()).hexdigest(),
    }}]}
    production = tmp_path / "production"
    with pytest.raises(ProductionError, match="OUTPUT_OVERLAP"):
        prepare_diagnostic_window(plan, 2, reference, production_root=production,
                                  output=production / "window-002")
    window, receipt = prepare_diagnostic_window(plan, 2, reference, production_root=production,
                                                output=tmp_path / "diagnostic" / "window-002")
    assert window["deliver"] == [24, 48]
    assert not receipt["production_checkpoint_eligible"]
    assert receipt["requires_accepted_predecessor_for_delivery"]


def test_regional_evidence_does_not_treat_an_identity_switch_as_recovery():
    args = {"similarity": .62, "margin": .08}
    prior = {"pilot": .60, "observer": .5}
    assert compare_crop_scores(prior, {"pilot": .72, "observer": .5}, **args)["outcome"] == "crop_sensitive_recovery"
    assert compare_crop_scores(prior, {"pilot": .5, "observer": .72}, **args)["outcome"] == "identity_disagreement"
