"""Plan repairs from measured cast evidence and immutable frame controls."""

import json

from fsf.production.contracts import ProductionError, digest
from fsf.production.control import file_identity


REQUIRED_CONTROLS = frozenset({"cast_reference", "visible_mask", "metric_depth",
                               "dense_body_pose", "dense_facing", "boundary_anchors"})


def plan_cast_events(evidence, controls, *, media, tracks, reference, frame_offset, backends):
    """Group adjoining dependent defects and preserve evidence-only requests."""
    active = []
    for row in sorted(evidence, key=lambda item: (item["frame"], item["identity"], item["code"])):
        if row["route"] == "collect_identity_evidence":
            continue
        frame = row["frame"]
        if not 0 <= frame < len(controls):
            raise ProductionError("CAST_EVENT_FRAME_INVALID")
        actors = {row["identity"], *row["active_layers"]}
        matched = [group for group in active if frame <= group["stop"] and actors & group["actors"]]
        group = {"start": frame, "stop": frame + 1, "actors": actors, "evidence": [row]}
        for previous in matched:
            group["start"] = min(group["start"], previous["start"])
            group["actors"].update(previous["actors"])
            group["evidence"].extend(previous["evidence"])
            active.remove(previous)
        active.append(group)

    if not active:
        return []
    immutable = {"candidate": file_identity(media), "tracks": file_identity(tracks),
                 "cast_reference": file_identity(reference)}
    eligible = sorted(name for name, capabilities in backends.items()
                      if REQUIRED_CONTROLS <= set(capabilities))
    jobs = []
    for group in sorted(active, key=lambda item: (item["start"], sorted(item["actors"]))):
        start, stop = group["start"], group["stop"]
        job = {
            "schema": "fsf_cast_event_repair_v1", "inputs": immutable,
            "range": [start, stop], "absolute_range": [frame_offset + start, frame_offset + stop],
            "actors": sorted(group["actors"]), "required_controls": sorted(REQUIRED_CONTROLS),
            "backend_candidates": eligible,
            "state": "ready" if eligible else "capability_gap",
            "visibility_depth": [file_identity(path) for path in controls[start:stop]],
            "defects": sorted(group["evidence"], key=lambda row: (row["frame"], row["identity"], row["code"])),
            "join_frames": [start - 1 if start else None, stop if stop < len(controls) else None],
        }
        jobs.append({**job, "job_digest": digest(job)})
    return jobs


def registered_event_layers(job, controls, actor_ids, *, media, tracks, reference):
    """Compile the edit scope for an already registered, co-timed donor.

    A registered donor can be replayed without a dense generation backend.
    It must still pass the ordinary decoded-media gates after composition.
    """
    payload = {key: value for key, value in job.items() if key != "job_digest"}
    if payload.get("schema") != "fsf_cast_event_repair_v1" or digest(payload) != job.get("job_digest"):
        raise ProductionError("CAST_EVENT_BINDING_INVALID")
    expected = {"candidate": file_identity(media), "tracks": file_identity(tracks),
                "cast_reference": file_identity(reference)}
    if payload["inputs"] != expected:
        raise ProductionError("CAST_EVENT_BINDING_INVALID")
    start, stop = payload["range"]
    actors = payload["actors"]
    if not (0 <= start < stop <= len(controls)) or not actors or not set(actors) <= actor_ids.keys():
        raise ProductionError("CAST_EVENT_SCOPE_INVALID")
    if [file_identity(path) for path in controls[start:stop]] != payload["visibility_depth"]:
        raise ProductionError("CAST_EVENT_CONTROL_CHANGED")
    scope = {}
    for row in payload["defects"]:
        frame, identity = row["frame"], row["identity"]
        if not start <= frame < stop or identity not in actors:
            raise ProductionError("CAST_EVENT_SCOPE_INVALID")
        scope.setdefault(frame, set()).add(actor_ids[identity])
    return {frame: (controls[frame], codes) for frame, codes in scope.items()}


def bind_authored_pose(job, path, *, director_request_sha256):
    """Bind actual Blender samples, including the available join frames."""
    identity = file_identity(path)
    data = json.loads(path.read_bytes())
    if file_identity(path) != identity or data.get("schema") != "fsf_authored_cast_pose_v1":
        raise ProductionError("CAST_EVENT_POSE_INVALID")
    if data.get("director_request_sha256") != director_request_sha256:
        raise ProductionError("CAST_EVENT_POSE_SOURCE_MISMATCH")
    start, stop = job["absolute_range"]
    offset = start - job["range"][0]
    needed = {*range(start, stop), *(offset + frame for frame in job["join_frames"] if frame is not None)}
    begin, end = data["range"]
    samples = data["frames"]
    if [row["frame"] for row in samples] != list(range(begin, end)) or not needed <= set(range(begin, end)):
        raise ProductionError("CAST_EVENT_POSE_INCOMPLETE")
    for row in samples:
        if row["frame"] not in needed:
            continue
        for actor in job["actors"]:
            pose = row["actors"].get(actor, {})
            if (len(pose.get("position_m", ())) != 3 or len(pose.get("rotation_wxyz", ())) != 4
                    or not pose.get("markers")):
                raise ProductionError("CAST_EVENT_POSE_INCOMPLETE")
    return {"job_digest": job["job_digest"], "pose": identity, "sample_frames": sorted(needed),
            "director_request_sha256": director_request_sha256}
