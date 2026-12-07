"""Prevent local evidence from authorizing a wider regeneration."""

from dataclasses import dataclass

from fsf.production.repair_diagnosis import defect_intervals


@dataclass(frozen=True)
class RepairScopePolicy:
    """Scope limits are model-independent and use the window's frame clock."""

    maximum_local_fraction: float = .25

    def route(self, defects, *, frame_count):
        if type(frame_count) is not int or frame_count < 1:
            raise ValueError("invalid repair timeline")
        intervals = defect_intervals(defects)
        bad = {frame for row in intervals for frame in range(row["start"], row["stop"])}
        if any(frame < 0 or frame >= frame_count for frame in bad):
            raise ValueError("defect outside repair timeline")
        if not bad:
            kind = "unlocalized"
        elif len(bad) <= max(1, int(self.maximum_local_fraction * frame_count)):
            kind = "local"
        else:
            kind = "widespread"
        return {"kind": kind, "intervals": intervals, "affected_frames": len(bad),
                "total_frames": frame_count}


def scope_allowed_tools(route, capabilities):
    """Filter tool identifiers by their registered effect on candidate frames."""
    if route["kind"] in {"local", "unlocalized"}:
        return [name for name, scope in capabilities.items() if scope in {"measure", "interval"}]
    return list(capabilities)
