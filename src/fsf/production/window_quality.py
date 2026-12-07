"""Route independent window measurements to scoped repair backends."""

import base64
from copy import deepcopy
from dataclasses import dataclass
from io import BytesIO
import json
from tempfile import TemporaryFile
from time import monotonic

from fsf.executors.subprocess_safety import run_safe_subprocess
from fsf.production.contracts import ProductionError
from fsf.production.generation_feedback import GenerationTool, resolve_generation_proposal
from fsf.production.repair_diagnosis import (
    changed_settings, defect_intervals, failed_tools, next_generation_experiments, summarize_experiments,
)
from fsf.production.repair_scope import RepairScopePolicy, scope_allowed_tools


@dataclass(frozen=True)
class RepairRange:
    check: str
    code: str
    identity: str | None
    start: int
    stop: int


def model_command_planner(argv):
    """Use an operator-configured model adapter with a JSON stdin/stdout protocol."""
    if not isinstance(argv, (tuple, list)) or not argv or not all(isinstance(arg, str) and arg for arg in argv):
        raise ProductionError("PRODUCTION_WINDOW_PLANNER_CONFIG")
    command = tuple(argv)

    def propose(request, images, deadline):
        previews = []
        first = max(0, request["start"] - 1)
        for index, image in enumerate(images, first):
            image.thumbnail((512, 512))
            buffer = BytesIO()
            image.convert("RGB").save(buffer, format="JPEG", quality=75)
            previews.append({"frame": index, "jpeg_base64": base64.b64encode(buffer.getvalue()).decode("ascii")})
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError("repair proposal exceeded its deadline")
        with TemporaryFile() as source:
            source.write(json.dumps({**request, "previews": previews}).encode("utf-8"))
            source.seek(0)
            result = run_safe_subprocess(command, stdin=source, timeout_seconds=min(remaining, 90),
                                         output_limit_bytes=16384)
        if not result.ok:
            return None
        try:
            return json.loads(result.stdout)
        except (ValueError, TypeError):
            return None

    return propose


class WindowQuality:
    """Combine required checks and dispatch only their failed frame ranges.

    Each check returns dictionaries containing code, frame, and optionally
    identity. Checks can cover cast, props, equipment, action or continuity.
    The backend receives the current candidate and a half-open range in the
    candidate's frame coordinates.
    """

    def __init__(self, checks, repairs, *, continuity=None, planner=None, tools=None,
                 isolate_changes=False):
        if not checks or not all(callable(check) for check in checks.values()):
            raise ProductionError("PRODUCTION_INVALID_WINDOW_GATE")
        self.checks = dict(checks)
        self.repairs = dict(repairs)
        self.continuity = continuity
        self.planner = planner
        self.isolate_changes = isolate_changes
        self.scope_policy = RepairScopePolicy()
        self.tools = {key: dict(actions) for key, actions in (tools or {}).items()}
        if (planner is None) != (not self.tools) or (planner is not None and not callable(planner)):
            raise ProductionError("PRODUCTION_WINDOW_PLANNER_CONFIG")
        if any(not actions or any(not isinstance(name, str) or not name
                                 or not (callable(action) or isinstance(action, GenerationTool))
                                 for name, action in actions.items()) for actions in self.tools.values()):
            raise ProductionError("PRODUCTION_WINDOW_PLANNER_CONFIG")

    @property
    def adaptive_generation(self):
        return any(isinstance(action, GenerationTool)
                   for actions in self.tools.values() for action in actions.values())

    def verify(self, frames, segment, previous=()):
        defects = []
        results = [(name, check(frames, segment)) for name, check in self.checks.items()]
        if self.continuity is not None:
            results.append(("continuity", self.continuity(frames, segment, previous)))
        for name, rows in results:
            for row in rows:
                if type(row.get("frame")) is not int or not 0 <= row["frame"] < len(frames):
                    raise ProductionError("PRODUCTION_WINDOW_EVIDENCE_INVALID")
                if not isinstance(row.get("code"), str) or not row["code"]:
                    raise ProductionError("PRODUCTION_WINDOW_EVIDENCE_INVALID")
                defects.append(dict(row, check=name))
        return defects

    def repair(self, frames, segment, defects, deadline, *, history=None):
        groups = {}
        for row in defects:
            key = (row["check"], row["code"], row.get("identity"))
            groups.setdefault(key, set()).add(row["frame"])
        candidate = list(frames)
        for (check, code, identity), failed in groups.items():
            intervals = []
            for index in sorted(failed):
                if intervals and intervals[-1][1] == index:
                    intervals[-1] = (intervals[-1][0], index + 1)
                else:
                    intervals.append((index, index + 1))
            for start, stop in intervals:
                repair = RepairRange(check, code, identity, start, stop)
                images = [image.copy() for image in candidate]
                if self.planner is None:
                    backend = self.repairs.get((check, code))
                    if backend is None:
                        raise ProductionError("PRODUCTION_WINDOW_REPAIR_UNAVAILABLE")
                    replacement = list(backend(images, segment, repair, deadline))
                else:
                    request = {"segment_id": segment["segment_id"], "check": check,
                               "code": code, "identity": identity, "start": start, "stop": stop}
                    replacement = self._model_repair(images, segment, repair, request,
                                                     defects, deadline, history)
                if len(replacement) != stop - start or any(
                    image.size != candidate[index].size
                    for index, image in enumerate(replacement, start)
                ):
                    raise ProductionError("PRODUCTION_WINDOW_REPAIR_SCOPE")
                candidate[start:stop] = replacement
        return candidate

    def _model_repair(self, images, segment, scope, request, defects, deadline, history):
        actions = self.tools.get((scope.check, scope.code), {})
        if not actions:
            raise ProductionError("PRODUCTION_WINDOW_REPAIR_UNAVAILABLE")
        if history is None:
            history = []
        evidence = [dict(row) for row in defects
                    if row["check"] == scope.check and row["code"] == scope.code
                    and row.get("identity") == scope.identity
                    and scope.start <= row["frame"] < scope.stop]
        intervals = defect_intervals(evidence)
        route = self.scope_policy.route(defects, frame_count=len(images))
        eligible = scope_allowed_tools(route, {
            name: action.effect_scope if isinstance(action, GenerationTool) else "interval"
            for name, action in actions.items()
        })
        actions = {name: actions[name] for name in eligible}
        if not actions:
            raise ProductionError("PRODUCTION_WINDOW_REPAIR_SCOPE_UNSUPPORTED")
        if self.isolate_changes:
            excluded = failed_tools(evidence, history)
            actions = {name: action for name, action in actions.items()
                       if name not in excluded or isinstance(action, GenerationTool)}
            if not actions:
                raise ProductionError("PRODUCTION_WINDOW_EXPERIMENTS_UNAVAILABLE")
        generation = {name: action for name, action in actions.items()
                      if isinstance(action, GenerationTool)}
        settings = {name: action.settings(segment, scope) for name, action in generation.items()}
        for row in history:
            if (row.get("tool") in generation and not row.get("previous_execution")
                    and row.get("recheck", {}).get("retained")
                    and "settings" in row
                    and all(row.get(key) == value for key, value in request.items())):
                settings[row["tool"]] = deepcopy(row["settings"])
        proposal = self.planner(
            {**request, "evidence": evidence, "allowed_tools": sorted(actions),
             "intervals": intervals, "single_change_required": self.isolate_changes,
             "repair_scope": route,
             "generation_tools": {name: action.describe(settings[name])
                                  for name, action in generation.items()},
             "experiment_summary": summarize_experiments(history),
             "untried_parameter_changes": {name: next_generation_experiments(action, settings[name], history)
                                           for name, action in generation.items()},
             "previous_proposals": deepcopy(history[-12:])},
            [image.copy() for image in images[max(0, scope.start - 1):scope.stop + 1]],
            deadline,
        )
        if monotonic() >= deadline:
            raise TimeoutError("repair proposal exceeded its deadline")
        if (not isinstance(proposal, dict) or not isinstance(proposal.get("tool"), str)
                or proposal["tool"] not in actions):
            history.append({**request, "decision": "proposal_rejected"})
            return images[scope.start:scope.stop]
        tool = proposal["tool"]
        if tool in generation:
            try:
                prior = [row["settings"] for row in history if row.get("tool") == tool and "settings" in row
                         and all(row.get(key) == value for key, value in request.items())]
                effective = resolve_generation_proposal(generation[tool], settings[tool], proposal, prior)
                if self.isolate_changes and len(changed_settings(settings[tool], effective)) != 1:
                    raise ValueError("change exactly one parameter, prompt field or control selection")
            except ValueError as error:
                history.append({**request, "tool": tool, "decision": "proposal_rejected",
                                "reason": str(error), "proposal": deepcopy(proposal)})
                return images[scope.start:scope.stop]
            replacement = list(generation[tool].render(images, segment, scope, effective, deadline))
            history.append({**request, "tool": tool, "settings": effective, "intervals": intervals,
                            "decision": "executed_pending_recheck"})
            return replacement
        if set(proposal) != {"tool"}:
            history.append({**request, "tool": tool, "decision": "proposal_rejected"})
            return images[scope.start:scope.stop]
        replacement = list(actions[tool](images, segment, scope, deadline))
        history.append({**request, "tool": tool, "intervals": intervals, "decision": "executed_pending_recheck"})
        return replacement
