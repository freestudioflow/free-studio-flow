"""Bind work that can run before a predecessor checkpoint exists."""

from pathlib import Path

from fsf.production.contracts import ProductionError
from fsf.production.control import file_identity


def prepare_diagnostic_window(plan, index, reference, *, production_root, output):
    """Reserve isolation for a plan-bound, non-deliverable window probe."""
    output, production = Path(output).resolve(), Path(production_root).resolve()
    if output.is_relative_to(production) or production.is_relative_to(output):
        raise ProductionError("DIAGNOSTIC_WINDOW_OUTPUT_OVERLAP")
    matches = [window for window in plan["windows"] if window["index"] == index]
    if len(matches) != 1:
        raise ProductionError("DIAGNOSTIC_WINDOW_UNKNOWN")
    window = matches[0]
    first = window["first"]
    reference = Path(reference)
    if (reference.name != first["reference"] or first["frame"] != window["deliver"][0]
            or file_identity(reference)["sha256"] != first["sha256"]):
        raise ProductionError("DIAGNOSTIC_WINDOW_REFERENCE_MISMATCH")
    output.mkdir(parents=True, exist_ok=False)
    return window, {
        "state": "diagnostic_only",
        "window_index": index,
        "range": window["deliver"],
        "reference_sha256": first["sha256"],
        "production_checkpoint_eligible": False,
        "requires_accepted_predecessor_for_delivery": index > 1,
    }
