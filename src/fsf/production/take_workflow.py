"""Durable, provider-neutral generation, review and repair for ordered windows."""

import json
from pathlib import Path
import re
from tempfile import TemporaryFile

from fsf.core.edit_store import edit_lock, read_json
from fsf.production.contracts import ProductionError, digest, publish, seal
from fsf.production.control import file_identity
from fsf.production.take_guidance import guide_window, validate_guidance_brief


def take_command(argv, operation, payload):
    """Run an operator-selected adapter under the existing subprocess limits."""
    from fsf.executors.subprocess_safety import run_safe_subprocess

    if not isinstance(argv, list) or not argv or any(not isinstance(arg, str) or not arg for arg in argv):
        raise ProductionError("TAKE_ADAPTER_COMMAND")
    with TemporaryFile() as source:
        source.write(json.dumps({"operation": operation, "request": payload}).encode())
        source.seek(0)
        result = run_safe_subprocess(argv, stdin=source, timeout_seconds=60, output_limit_bytes=1024*1024)
    if not result.ok:
        raise OSError("take adapter unavailable")
    try:
        return json.loads(result.stdout)
    except ValueError:
        return None


class CommandRenderer:
    def __init__(self, argv):
        self.argv = argv

    def submit(self, request):
        take_command(self.argv, "submit", request)

    def lookup(self, request_id):
        reply = take_command(self.argv, "lookup", {"request_id": request_id})
        return reply.get("path") if isinstance(reply, dict) else None


def review_take_commands(commands, request, capabilities):
    """Try the next reviewer on the same candidate when evidence is incomplete."""
    for argv in commands:
        try:
            reply = take_command(argv, "review", request)
        except (OSError, TimeoutError):
            continue
        if isinstance(reply, dict) and _review_decision(request, reply, capabilities)["action"] != "review":
            return reply
    return None


def _review_decision(request, report, capabilities):
    decision = guide_window(request["brief"], request["candidate_sha256"],
                            report if isinstance(report, dict) else {}, capabilities)
    if decision["action"] != "accept":
        return decision
    boundaries = report.get("boundary_checks", {})
    if (not isinstance(boundaries, dict)
            or any(boundaries.get(str(frame)) != "pass" for frame in request["recheck_boundaries"])):
        return {"action": "review", "reason": "boundary_unverified"}
    previous = request["previous"]
    if previous and report.get("incoming_boundary") != {"previous_sha256": previous["sha256"], "status": "pass"}:
        return {"action": "review", "reason": "incoming_boundary_unverified"}
    return decision


def advance_take(path, plan, *, adapter, reviewer, propose, measure):
    """Advance until pending, blocked, or complete.

    Adapter submit accepts an immutable request. Lookup is read-only and returns
    None until a candidate path exists. A saved intent is never resubmitted.
    Measure independently returns decoded frame SHA-256s and per-check digests.
    Reviewer responses must bind candidate and brief digests.
    """
    windows = plan["windows"]
    if (not windows or type(plan["max_repairs"]) is not int or plan["max_repairs"] < 0
            or not isinstance(plan["adapter_id"], str) or not plan["adapter_id"]):
        raise ProductionError("TAKE_PLAN_INVALID")
    for brief in windows:
        validate_guidance_brief(brief, plan["capabilities"])
    with edit_lock(path) as target:
        binding = digest(plan)
        state = read_json(target) if target.exists() else {
            "plan_digest": binding, "accepted": [], "events": [], "repairs": 0,
            "pending": None, "candidate": None, "repair": None,
        }
        if target.exists() and (seal(state, "state_digest") != state or state["plan_digest"] != binding):
            raise ProductionError("TAKE_STATE_CHANGED")

        def save():
            publish(target, seal(state, "state_digest"))

        def result(status):
            return {"status": status, "accepted": state["accepted"], "events": state["events"]}

        for prior in state["accepted"]:
            if file_identity(prior["path"])["sha256"] != prior["sha256"]:
                raise ProductionError("TAKE_ACCEPTED_CHANGED")
        while len(state["accepted"]) < len(windows):
            index = len(state["accepted"])
            brief = windows[index]
            if state["candidate"] is None:
                if state["pending"] is None:
                    request = {"plan_digest": binding, "window": index, "brief": brief,
                               "previous": state["accepted"][-1] if index else None,
                               "repair": state["repair"], "attempt": state["repairs"]}
                    request["request_id"] = digest(request)
                    state["pending"] = request
                    save()
                    try:
                        adapter.submit(request)
                    except (OSError, TimeoutError):
                        return result("submission_unknown")
                try:
                    candidate = adapter.lookup(state["pending"]["request_id"])
                except (OSError, TimeoutError):
                    return result("waiting_candidate")
                if candidate is None:
                    return result("waiting_candidate")
                candidate = str(Path(candidate).absolute())
                state["candidate"] = {"path": candidate, "sha256": file_identity(candidate)["sha256"]}
                state["pending"] = None
                save()
            candidate = state["candidate"]
            if file_identity(candidate["path"])["sha256"] != candidate["sha256"]:
                raise ProductionError("TAKE_CANDIDATE_CHANGED")
            request = {"candidate_sha256": candidate["sha256"], "contract_sha256": digest(brief),
                       "window": index, "brief": brief, "path": candidate["path"],
                       "previous": state["accepted"][-1] if index else None,
                       "recheck_boundaries": (state["repair"] or {}).get("recheck_boundaries", [])}
            try:
                report = reviewer(request)
            except (OSError, TimeoutError):
                report = None
            decision = _review_decision(request, report, plan["capabilities"])
            event = {"window": index, "candidate": candidate["sha256"], "decision": decision,
                     "review_digest": digest(report) if isinstance(report, dict) else None}
            if not state["events"] or state["events"][-1] != event:
                state["events"].append(event)
            save()
            if decision["action"] in {"review", "blocked"}:
                return result(decision["action"])

            measurement = measure(candidate, brief)
            if file_identity(candidate["path"])["sha256"] != candidate["sha256"]:
                raise ProductionError("TAKE_CANDIDATE_CHANGED")
            if (not isinstance(measurement, dict) or measurement.get("candidate_sha256") != candidate["sha256"]
                    or not isinstance(measurement.get("frames"), list)
                    or len(measurement["frames"]) != brief["frames"]
                    or any(not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{64}", sha)
                           for sha in measurement["frames"])
                    or not isinstance(measurement.get("checks"), dict)):
                raise ProductionError("TAKE_MEASUREMENT_BINDING")
            repair = state["repair"]
            if repair:
                allowed = {frame for span in repair["intervals"] for frame in range(span["start"], span["stop"])}
                old = repair["measurement"]
                before = [sha for frame, sha in enumerate(old["frames"]) if frame not in allowed]
                after = [sha for frame, sha in enumerate(measurement["frames"]) if frame not in allowed]
                protected = [row["check"] for row in repair["protected"]]
                if (before != after or any(check not in old["checks"] or check not in measurement["checks"]
                        or old["checks"][check] != measurement["checks"][check] for check in protected)):
                    state["events"][-1]["verification_error"] = "TAKE_REPAIR_SPILLOVER"
                    save()
                    raise ProductionError("TAKE_REPAIR_SPILLOVER")
                state["events"][-1]["outside_frames_digest"] = digest(after)
                save()
            if decision["action"] == "accept":
                state["accepted"].append({**candidate, "window": index, "review_digest": digest(report)})
                state.update(candidate=None, repair=None, repairs=0)
                save()
                continue
            if state["repairs"] >= plan["max_repairs"]:
                return result("repair_limit")
            if repair and repair["protected"]:
                protected = {row["check"]: row for row in repair["protected"] + decision["protected"]}
                decision["protected"] = list(protected.values())
                decision["allowed_tools"] = [tool for tool in decision["allowed_tools"]
                                             if plan["capabilities"][tool] == "interval"]
                if not decision["allowed_tools"]:
                    save()
                    return result("blocked")
            proposal = propose({**request, "decision": decision, "history": state["events"]})
            if (not isinstance(proposal, dict) or set(proposal) != {"tool", "parameters"}
                    or proposal["tool"] not in decision["allowed_tools"]
                    or not isinstance(proposal["parameters"], dict)):
                return result("blocked_proposal")
            state["repair"] = {"candidate": candidate, "proposal": proposal, "measurement": measurement,
                               "intervals": decision["route"]["intervals"], "protected": decision["protected"],
                               "recheck_boundaries": decision["recheck_boundaries"]}
            state["candidate"] = None
            state["repairs"] += 1
            save()
        return result("completed")
