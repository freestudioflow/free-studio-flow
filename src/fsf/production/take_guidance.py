"""Route independently observed window evidence under a frozen brief."""

import math

from fsf.production.contracts import ProductionError, digest
from fsf.production.repair_scope import RepairScopePolicy, scope_allowed_tools


def validate_guidance_brief(brief, capabilities):
    count = brief.get("frames")
    obligations = brief.get("checks")
    if type(count) is not int or count < 1:
        raise ProductionError("TAKE_GUIDANCE_RANGE")
    if not isinstance(obligations, dict) or not obligations:
        raise ProductionError("TAKE_GUIDANCE_CHECKS")
    if not isinstance(capabilities, dict) or any(scope not in ("interval", "window")
                                                 for scope in capabilities.values()):
        raise ProductionError("TAKE_GUIDANCE_TOOL_SCOPE")
    for check, obligation in obligations.items():
        if (not check or not isinstance(obligation, dict)
                or not isinstance(obligation.get("target"), str) or not obligation["target"]
                or not _valid_interval(obligation.get("range"), count)):
            raise ProductionError("TAKE_GUIDANCE_CHECKS")
        if "bounds" in obligation:
            bounds = obligation["bounds"]
            if (not isinstance(bounds, dict) or set(bounds) != {"min", "max"}
                    or not all(_finite_number(value) for value in bounds.values())
                    or bounds["min"] > bounds["max"]):
                raise ProductionError("TAKE_GUIDANCE_CHECKS")
    for exception in brief.get("exceptions", ()):
        if (not isinstance(exception, dict) or set(exception) != {"check", "target", "range", "change"}
                or not isinstance(exception["check"], str) or exception["check"] not in obligations
                or not isinstance(exception["change"], str) or not exception["change"]
                or not _valid_interval(exception["range"], count)):
            raise ProductionError("TAKE_GUIDANCE_EXCEPTION")
        obligation = obligations[exception["check"]]
        first, stop = exception["range"]
        if (exception["target"] != obligation["target"]
                or not obligation["range"][0] <= first < stop <= obligation["range"][1]):
            raise ProductionError("TAKE_GUIDANCE_EXCEPTION")


def _finite_number(value):
    return type(value) in (int, float) and (type(value) is int or math.isfinite(value))


def _measured_failures(row, obligation):
    start, stop = obligation["range"]
    observations = row.get("observations")
    if row.get("target") != obligation["target"] or not isinstance(observations, list):
        return None
    frames = {}
    for item in observations:
        if not isinstance(item, dict) or set(item) != {"frame", "value"}:
            return None
        frame, value = item["frame"], item["value"]
        if (type(frame) is not int or not start <= frame < stop or frame in frames
                or not _finite_number(value)):
            return None
        frames[frame] = value
    if len(frames) != stop - start:
        return None
    bounds = obligation["bounds"]
    return [frame for frame, value in frames.items() if not bounds["min"] <= value <= bounds["max"]]


def _valid_interval(span, count):
    return (isinstance(span, list) and len(span) == 2 and all(type(frame) is int for frame in span)
            and 0 <= span[0] < span[1] <= count)


def guide_window(brief, candidate_sha256, report, capabilities):
    """Return the next action without dispatching, altering, or promoting media.

    Checks name their target and half-open frame range. Exceptions authorize an
    exact observed change for that same check and target within a brief range.
    """
    validate_guidance_brief(brief, capabilities)
    if (report.get("candidate_sha256") != candidate_sha256
            or report.get("contract_sha256") != digest(brief)):
        return {"action": "review", "reason": "invalid_binding", "candidate_sha256": candidate_sha256}

    count = brief["frames"]
    obligations = brief["checks"]
    evidence = report.get("checks")
    if not isinstance(evidence, dict) or set(evidence) - obligations.keys():
        return {"action": "review", "reason": "invalid_checks", "candidate_sha256": candidate_sha256}

    unresolved, defects, exceptions = [], [], []
    protected = []
    for check, obligation in obligations.items():
        first, stop = obligation["range"]
        target = obligation["target"]
        row = evidence.get(check, {})
        if not isinstance(row, dict) or not isinstance(row.get("evidence"), str) or not row["evidence"].strip():
            unresolved.append(check)
            continue
        if "bounds" in obligation:
            frames = _measured_failures(row, obligation)
        elif row.get("status") == "pass":
            frames = []
        else:
            frames = row.get("frames")
            if (row.get("status") != "fail" or row.get("target") != target
                    or not isinstance(frames, list) or not frames
                    or any(type(frame) is not int or not first <= frame < stop for frame in frames)):
                frames = None
        if frames is None:
            unresolved.append(check)
            continue
        if not frames:
            if obligation.get("protect") is True:
                protected.append({"check": check, "target": target, "range": [first, stop]})
            continue
        for frame in sorted(set(frames)):
            observed = row.get("observed_change")
            allowed = any(
                exception["check"] == check and exception["target"] == target
                and exception["change"] == observed and isinstance(observed, str) and observed
                and exception["range"][0] <= frame < exception["range"][1]
                for exception in brief.get("exceptions", ())
            )
            if allowed:
                exceptions.append({"check": check, "target": target, "frame": frame, "change": observed})
            else:
                defects.append({"code": check, "identity": target, "frame": frame})

    result = {"candidate_sha256": candidate_sha256, "contract_sha256": digest(brief),
              "exceptions_applied": exceptions}
    if unresolved:
        return {**result, "action": "review", "unresolved": unresolved}
    if not defects:
        return {**result, "action": "accept"}

    route = RepairScopePolicy().route(defects, frame_count=count)
    tools = scope_allowed_tools(route, capabilities)
    if protected:
        tools = [tool for tool in tools if capabilities[tool] == "interval"]
    return {**result, "action": "repair" if tools else "blocked",
            "route": route, "allowed_tools": tools, "protected": protected,
            "recheck_boundaries": sorted({frame for interval in route["intervals"]
                                         for frame in (interval["start"], interval["stop"])
                                         if 0 < frame < count})}
