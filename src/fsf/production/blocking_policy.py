"""Select release obligations independently from geometric diagnostics."""

from fsf.production.contracts import ProductionError


def resolve_blocking_policy(window, *, dense_generation_supported):
    """Only explicitly contracted, supported dense trajectories gate by pixels."""
    checks = window.get("checks", ())
    mode = window.get("blocking_policy", "event")
    if mode == "event" and "blocking" in checks:
        return {"mode": mode, "pixel_overlap_required": False,
                "semantic_obligation": (
                    "Judge actions and spatial results stated in the shot contract. "
                    "Confirm required subjects reach and face the specified stations, interact with "
                    "the required objects and preserve visible spatial relationships. Use timestamped "
                    "evidence. Intermediate routes, body silhouettes and incidental exits may vary "
                    "unless the contract explicitly requires them. Mark a required event unknown "
                    "when it cannot be observed. Do not infer success from the reference image."
                )}
    if mode == "exact" and "blocking" in checks:
        if not dense_generation_supported:
            raise ProductionError("CAPABILITY_GAP_DENSE_ACTOR_CONTROL")
        return {"mode": mode, "pixel_overlap_required": True, "semantic_obligation": ""}
    raise ProductionError("PRODUCTION_BLOCKING_POLICY_INVALID")
