"""Turn frame measurements into repeatable, bounded repair experiments."""

from collections import defaultdict
import json


def defect_intervals(rows):
    """Summarize consecutive frames per obligation and affected asset."""
    grouped = defaultdict(set)
    for row in rows:
        if isinstance(row, dict) and type(row.get("frame")) is int:
            grouped[(row.get("code"), row.get("identity"))].add(row["frame"])
    intervals = []
    for (code, identity), frames in grouped.items():
        start = stop = None
        for frame in sorted(frames):
            if stop is not None and frame != stop:
                intervals.append({"code": code, "identity": identity, "start": start, "stop": stop})
                start = None
            if start is None:
                start = frame
            stop = frame + 1
        intervals.append({"code": code, "identity": identity, "start": start, "stop": stop})
    return intervals


def failed_tools(rows, history):
    """A regressive tool is excluded on overlapping evidence of the same kind."""
    current = defect_intervals(rows)
    ruled_out = set()
    for record in history:
        result = record.get("recheck", {})
        if result.get("retained") is not False or not record.get("tool"):
            continue
        for earlier in record.get("intervals", ()):
            if any(item["code"] == earlier["code"] and item["identity"] == earlier["identity"]
                   and item["start"] < earlier["stop"] and earlier["start"] < item["stop"]
                   for item in current):
                ruled_out.add(record["tool"])
    return ruled_out


def changed_settings(previous, candidate):
    """List independently adjustable parameters, prompts, and control inputs."""
    changes = []
    for field in ("parameters", "prompts"):
        old, new = previous.get(field, {}), candidate.get(field, {})
        changes.extend(f"{field}.{key}" for key in sorted(old.keys() | new.keys())
                       if old.get(key) != new.get(key))
    if previous.get("controls") != candidate.get("controls"):
        changes.append("controls")
    return changes


def summarize_experiments(history, *, limit=16):
    """Keep distinct executed settings and deduplicate rejected proposals."""
    grouped = {}
    totals = defaultdict(int)
    for row in history:
        rejected = bool(row.get("reason")) or row.get("decision") == "proposal_rejected"
        kind = "rejected" if rejected else "executed"
        totals[kind] += row.get("count", 1)
        entry = {key: row[key] for key in ("tool", "settings", "proposal", "reason", "recheck")
                 if key in row}
        if row.get("outcome"):
            entry["outcome"] = row["outcome"]
        key = (kind, json.dumps(entry, sort_keys=True, ensure_ascii=True))
        if key not in grouped:
            grouped[key] = {**entry, "count": 0}
        grouped[key]["count"] += row.get("count", 1)
    return {
        "totals": dict(totals),
        "executed": [value for (kind, _), value in grouped.items() if kind == "executed"][-limit:],
        "rejected": [value for (kind, _), value in grouped.items() if kind == "rejected"][-limit:],
    }


def next_generation_experiments(tool, current, history, *, limit=6, excluded=()):
    """Enumerate bounded, untried single-parameter settings for the planner."""
    seen = [row["settings"] for row in history if "settings" in row]
    options = []
    for name, choices in tool.prompt_choices.items():
        if f"prompts.{name}" in excluded:
            continue
        for value in choices:
            changes = {"prompts": {name: value}}
            try:
                effective = tool.apply(current, changes)
            except ValueError:
                continue
            if effective not in seen:
                options.append(changes)
            if len(options) == limit:
                return options
    for name, rule in tool.parameters.items():
        if f"parameters.{name}" in excluded:
            continue
        active = current.get("parameters", {}).get(name)
        if active is None:
            continue
        span = rule.maximum - rule.minimum
        if rule.integer and span > 100:
            values = (active + step for step in range(1, limit + len(seen) + 1))
        else:
            values = (rule.minimum + span * step / 4 for step in range(5))
        for value in values:
            changes = {"parameters": {name: int(value) if rule.integer else value}}
            try:
                effective = tool.apply(current, changes)
            except ValueError:
                continue
            if effective not in seen:
                options.append(changes)
            if len(options) == limit:
                return options
    return options


def eligible_donor_ranges(baseline, donor, *, core_frames, include_boundaries=False):
    """Plan only contiguous, independently measured improvements within the core."""
    if (len(baseline) != len(donor) or not 0 <= core_frames <= len(baseline)
            or any(a["frame"] != i or b["frame"] != i
                   for i, (a, b) in enumerate(zip(baseline, donor, strict=True)))):
        raise ValueError("donor and baseline frame mapping differ")
    guard = lambda i: (0 <= i < len(baseline) if include_boundaries else 0 < i < core_frames - 1)
    eligible = [{"frame": i, "code": "LOCAL_DONOR"}
                for i, (before, after) in enumerate(zip(baseline, donor, strict=True))
                if guard(i) and before["defects"] and not after["defects"]
                and (not include_boundaries or i < core_frames - 1
                     or all(subject["identity"] and not subject.get("association")
                            for subject in after["subjects"]) and bool(after["subjects"]))]
    return [(row["start"], row["stop"]) for row in defect_intervals(eligible)]


def joint_cast_donor_ranges(baseline, donor, evidence, *, core_frames, blocking_ok):
    """Require one clean donor across a coupled cast interval."""
    eligible = eligible_donor_ranges(baseline, donor, core_frames=core_frames,
                                    include_boundaries=True)
    joint = defect_intervals([
        {"frame": row["frame"], "code": "JOINT_CAST"}
        for row in evidence
        if row["route"] == "repair_visible_layers" and len(row["active_layers"]) > 1
    ])
    affected = set()
    selected = []
    for interval in joint:
        start, stop = interval["start"], interval["stop"]
        affected.update(range(start, stop))
        if all(not row["defects"] and not row.get("actor_layer_defects") and blocking_ok(row)
               for row in donor[start:stop]):
            selected.append((start, stop))
    independent = [{"frame": frame, "code": "LOCAL_DONOR"} for start, stop in eligible
                   for frame in range(start, stop)
                   if frame not in affected and blocking_ok(donor[frame])]
    return sorted(selected + [(row["start"], row["stop"]) for row in defect_intervals(independent)])


def qualify_donor_ranges(baseline, donor, ranges, *, max_edge_error, incoming=None):
    """Keep only ranges whose donor boundary images match co-timed baseline images."""
    from fsf.production.frame_quality import pixel_error

    if len(baseline) != len(donor) or max_edge_error <= 0:
        raise ValueError("invalid donor boundary policy")
    results = []
    for start, stop in ranges:
        if not 0 <= start < stop <= len(baseline):
            raise ValueError("invalid donor interval")
        if start == 0 and incoming is None:
            results.append({"start": start, "stop": stop, "accepted": False, "reason": "incoming_anchor_missing"})
            continue
        edge_errors = [pixel_error(incoming if start == 0 else baseline[start], donor[start])]
        jumps = [pixel_error(baseline[start - 1], donor[start])
                 - pixel_error(baseline[start - 1], baseline[start])] if start else []
        if stop < len(baseline):
            edge_errors.append(pixel_error(baseline[stop - 1], donor[stop - 1]))
            jumps.append(pixel_error(donor[stop - 1], baseline[stop])
                         - pixel_error(baseline[stop - 1], baseline[stop]))
        introduced_jump = max(jumps, default=0)
        results.append({"start": start, "stop": stop, "edge_errors": edge_errors,
                        "introduced_jump": introduced_jump,
                        "accepted": max(*edge_errors, introduced_jump) <= max_edge_error})
    return results


def qualify_incoming_anchor(baseline, incoming, *, max_edge_error):
    """Check the accepted co-timed opening against its next delivered frame."""
    from fsf.production.frame_quality import pixel_error

    if len(baseline) < 2 or max_edge_error <= 0:
        raise ValueError("invalid incoming boundary policy")
    seam = pixel_error(incoming, baseline[1])
    old_seam = pixel_error(baseline[0], baseline[1])
    return {"frame": 0, "boundary_error": seam, "introduced_jump": seam - old_seam,
            "accepted": seam <= max_edge_error}


def improves_candidate(best, candidate):
    """Retain the prior baseline when a repair adds a fault class or increases failures."""
    if best is None:
        return True
    old_frames, old_codes = best
    new_frames, new_codes = candidate
    return set(new_codes) <= set(old_codes) and new_frames < old_frames


def compare_measured_candidates(baseline, candidate):
    """Compare obligation failures by frame on the same timeline.

    A net reduction in failures cannot offset a regression in any obligation.
    The differences can be given directly to the model for its next experiment.
    """
    def index(rows):
        failures = defaultdict(set)
        for row in rows:
            for code in row["defects"]:
                failures[code].add(row["frame"])
        return failures

    previous, current = index(baseline), index(candidate)
    before = {code: sorted(frames) for code, frames in previous.items()}
    after = {code: sorted(frames) for code, frames in current.items()}
    introduced = {code: sorted(frames - previous.get(code, set())) for code, frames in current.items()
                  if frames - previous.get(code, set())}
    resolved = {code: sorted(frames - current.get(code, set())) for code, frames in previous.items()
                if frames - current.get(code, set())}
    return {"retained": bool(resolved) and not introduced,
            "before": before, "after": after, "introduced": introduced, "resolved": resolved}


def rejected_change_families(current, history, *, minimum_experiments=3):
    """Identify isolated changes that repeatedly regressed the same baseline."""
    trials = defaultdict(set)
    for row in history:
        if row.get("recheck", {}).get("retained") is not False or "settings" not in row:
            continue
        changed = changed_settings(current, row["settings"])
        if len(changed) == 1:
            trials[changed[0]].add(json.dumps(row["settings"], sort_keys=True, ensure_ascii=True))
    return {key for key, results in trials.items() if len(results) >= minimum_experiments}


def cast_identity_timeline(rows):
    """Summarize where identity establishes or is lost in decoded frames."""
    ranges = defect_intervals([
        {"frame": row["frame"], "code": code}
        for row in rows for code in row["defects"] if code.startswith("CAST_")
    ])
    return {
        "first_frame": rows[0] if rows else None,
        "middle_frame": rows[len(rows)//2] if rows else None,
        "last_frame": rows[-1] if rows else None,
        "defect_intervals": ranges,
    }


def select_measured_cast_anchor(rows, identities, *, before, start=1):
    """Locate a co-timed reference with directly measured identities."""
    for row in reversed(rows):
        if not start <= row["frame"] < before or row["defects"]:
            continue
        observed = [item["identity"] for item in row["subjects"] if not item.get("association")]
        if len(observed) == len(identities) and set(observed) == set(identities):
            return row["frame"]
    return None


def diagnose_window_opening(incoming, incoming_peer, candidate, candidate_peer, *, probe_frames=6):
    """Classify whether the incoming reference or new pixels lose cast evidence."""
    if not candidate or len(candidate) != len(candidate_peer) or probe_frames < 1:
        raise ValueError("invalid opening evidence")
    if any(a["frame"] != b["frame"] for a, b in zip(candidate, candidate_peer, strict=True)):
        raise ValueError("opening frames do not align")

    def measured(row):
        return not row["defects"] and bool(row["subjects"]) and all(
            subject["identity"] is not None for subject in row["subjects"])

    primary, alternate = measured(incoming), measured(incoming_peer)
    primary_roster = {subject["identity"] for subject in incoming["subjects"]}
    alternate_roster = {subject["identity"] for subject in incoming_peer["subjects"]}
    primary_failed = [row["frame"] for row in candidate[:probe_frames] if not measured(row)]
    alternate_failed = [row["frame"] for row in candidate_peer[:probe_frames] if not measured(row)]
    common = sorted(set(primary_failed) & set(alternate_failed))
    if not primary and not alternate:
        route = "incoming_reference_unverified"
    elif not (primary and alternate) or primary_roster != alternate_roster:
        route = "incoming_detector_disagreement"
    elif len(common) == min(probe_frames, len(candidate)):
        route = "generated_opening_unverified"
    elif primary_failed or alternate_failed:
        route = "generated_opening_needs_targeted_review"
    else:
        route = "opening_verified"
    return {"route": route, "incoming_primary_pass": primary, "incoming_alternate_pass": alternate,
            "primary_failed_frames": primary_failed, "alternate_failed_frames": alternate_failed,
            "common_failed_frames": common}


def route_opening_work(incoming, incoming_peer, candidate, candidate_peer, *, probe_frames=6):
    """Resolve matching anchor evidence before routing to generation."""
    from fsf.production.identity_gate import reconcile_cast_observations

    diagnosis = diagnose_window_opening(incoming, incoming_peer, candidate, candidate_peer,
                                       probe_frames=probe_frames)
    anchor, _ = reconcile_cast_observations([incoming], [incoming_peer])
    roster = {subject["identity"] for subject in anchor[0]["subjects"]}
    if not roster or None in roster or anchor[0]["defects"]:
        action = "reverify_incoming_anchor"
    elif diagnosis["common_failed_frames"] == list(range(min(probe_frames, len(candidate)))):
        action = "test_controlled_short_opening"
    elif diagnosis["primary_failed_frames"] or diagnosis["alternate_failed_frames"]:
        action = "reverify_candidate_opening"
    else:
        action = "continue_window_review"
    return {**diagnosis, "action": action, "anchor_observation": anchor[0]}
