"""Measure identity sensitivity to the crop while holding pixels and gallery fixed."""

from math import isfinite


def compare_crop_scores(baseline, candidate, *, similarity, margin):
    """Report whether both vehicles of observation establish the same identity."""
    def rank(scores):
        if not scores or any(not isfinite(v) for v in scores.values()):
            raise ValueError("regional identity score invalid")
        ranked = sorted(scores, key=scores.get, reverse=True)
        best = ranked[0]
        delta = scores[best] - scores[ranked[1]] if len(ranked) > 1 else None
        qualifies = scores[best] >= similarity and (delta is None or delta >= margin)
        return {"closest": best, "similarity": scores[best], "margin": delta,
                "qualified": qualifies}

    original, recropped = rank(baseline), rank(candidate)
    if original["closest"] != recropped["closest"]:
        outcome = "identity_disagreement"
    elif recropped["qualified"] and not original["qualified"]:
        outcome = "crop_sensitive_recovery"
    elif recropped["qualified"] and original["qualified"]:
        outcome = "matched_in_both"
    else:
        outcome = "still_unverified"
    return {"outcome": outcome, "original": original, "recropped": recropped}
