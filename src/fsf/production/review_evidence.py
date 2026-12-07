"""Provider-neutral review fallback with immutable candidate binding."""

from fsf.production.contracts import ProductionError


def command_reviewer(argv, media):
    """Adapt a configured argv command that reads a bound review request on stdin."""
    import json
    from tempfile import TemporaryFile
    from time import monotonic
    from fsf.executors.subprocess_safety import run_safe_subprocess

    if not isinstance(argv, list) or not argv or any(not isinstance(arg,str) or not arg for arg in argv):
        raise ProductionError("PRODUCTION_REVIEW_ADAPTER_INVALID")
    command=tuple(argv)

    def review(request, deadline):
        remaining=deadline-monotonic()
        if remaining<=0:raise TimeoutError()
        with TemporaryFile() as source:
            source.write(json.dumps({**request,"media":str(media)}).encode())
            source.seek(0)
            result=run_safe_subprocess(command,stdin=source,timeout_seconds=min(remaining,60),
                                       output_limit_bytes=32768)
        if not result.ok:raise OSError("review adapter unavailable")
        try:return json.loads(result.stdout)
        except ValueError:return None

    return review


def review_candidate(candidate_sha256, contract_sha256, checks, reviewers, deadline):
    """Recheck unresolved obligations against the same candidate on each adapter.

    Adapters return evidence only. An unavailable or malformed response never
    becomes a creative defect or a pass.
    """
    from time import monotonic

    checks = tuple(checks)
    if not checks or len(checks) != len(set(checks)):
        raise ProductionError("PRODUCTION_REVIEW_CHECKS_INVALID")
    unresolved = set(checks)
    accepted = {}
    attempts = []
    for name, reviewer in reviewers.items():
        if not unresolved or monotonic() >= deadline:
            break
        request = {"candidate_sha256": candidate_sha256, "contract_sha256": contract_sha256,
                   "checks": sorted(unresolved)}
        try:
            reply = reviewer(request, deadline)
        except (OSError, TimeoutError):
            attempts.append({"adapter": name, "status": "unavailable"})
            continue
        if (not isinstance(reply, dict) or reply.get("candidate_sha256") != candidate_sha256
                or reply.get("contract_sha256") != contract_sha256
                or not isinstance(reply.get("checks"), dict)):
            attempts.append({"adapter": name, "status": "invalid_binding"})
            continue
        resolved = []
        for key in request["checks"]:
            evidence = reply["checks"].get(key)
            if (isinstance(evidence, dict) and evidence.get("status") in {"pass", "fail"}
                    and isinstance(evidence.get("evidence"), str) and evidence["evidence"].strip()):
                accepted[key] = {**evidence, "adapter": name}
                unresolved.remove(key)
                resolved.append(key)
        attempts.append({"adapter": name, "status": "measured" if resolved else "unverified",
                         "resolved": resolved})
    return {"candidate_sha256": candidate_sha256, "contract_sha256": contract_sha256,
            "checks": {key: accepted.get(key, {"status": "unknown"}) for key in checks},
            "attempts": attempts}
