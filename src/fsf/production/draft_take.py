"""Bind independent draft windows to one authored frame timeline."""

from hashlib import file_digest
from pathlib import Path

from fsf.production.contracts import ProductionError


def bind_photographic_opening(root, record, *, frame, geometry_sha256, visibility_sha256):
    """Bind an independently reviewed photographic opening to its authored controls."""
    if not record:
        raise ProductionError("PHOTOGRAPHIC_OPENING_MISSING")
    if (record.get("frame") != frame or record.get("whitebox_sha256") != geometry_sha256
            or record.get("visibility_sha256") != visibility_sha256):
        raise ProductionError("PHOTOGRAPHIC_OPENING_CONTROL_MISMATCH")
    if record.get("method") not in ("camera_matched_render", "rigid_layer_registration"):
        raise ProductionError("PHOTOGRAPHIC_OPENING_METHOD_UNQUALIFIED")

    def pinned(entry):
        if not isinstance(entry, dict) or not isinstance(entry.get("file"), str):
            raise ProductionError("PHOTOGRAPHIC_OPENING_ASSET_MISSING")
        filename = entry["file"]
        if Path(filename).name != filename:
            raise ProductionError("PHOTOGRAPHIC_OPENING_ASSET_INVALID")
        path = root / filename
        if not path.is_file() or path.is_symlink():
            raise ProductionError("PHOTOGRAPHIC_OPENING_ASSET_MISSING")
        with path.open("rb") as stream:
            if file_digest(stream, "sha256").hexdigest() != entry.get("sha256"):
                raise ProductionError("PHOTOGRAPHIC_OPENING_ASSET_CHANGED")
        return path

    references = record.get("references", [])
    if {entry.get("kind") for entry in references} != {"identity", "set", "equipment"}:
        raise ProductionError("PHOTOGRAPHIC_OPENING_REFERENCES_INCOMPLETE")
    for entry in references:
        pinned(entry)
    opening = pinned(record.get("opening"))
    if record["opening"]["sha256"] == geometry_sha256:
        raise ProductionError("PHOTOGRAPHIC_OPENING_IS_WHITEBOX")
    review = record.get("review", {})
    if (not review.get("reviewer") or review.get("opening_sha256") != record["opening"]["sha256"]
            or review.get("whitebox_sha256") != geometry_sha256
            or any(review.get("checks", {}).get(key) != "pass" for key in
                   ("appearance", "cast_alignment", "camera_alignment", "equipment_alignment"))):
        raise ProductionError("PHOTOGRAPHIC_OPENING_REVIEW_REQUIRED")
    return opening


def bind_draft_controls(plan, control_root, *, admitted_roots=()):
    """Resolve frame aliases only within explicitly admitted control directories."""
    roots = tuple(path.resolve(strict=True) for path in (control_root, *admitted_roots))
    controls = {}
    cursor = 0
    for index, window in enumerate(plan["windows"], 1):
        begin, end = window["deliver"]
        last = window["last"]["frame"]
        if (window["index"] != index or begin != cursor or not begin < end <= plan["frames"]
                or not end - 1 <= last < plan["frames"] or window["first"]["frame"] != begin):
            raise ProductionError("DRAFT_TIMELINE_INVALID")
        cursor = end
        group = []
        for frame in range(begin, last + 1):
            name = f"{frame:06d}.npz"
            try:
                path = (control_root / name).resolve(strict=True)
            except FileNotFoundError as error:
                raise ProductionError("DRAFT_CONTROLS_INCOMPLETE") from error
            if path.name != name or not any(path.is_relative_to(root) for root in roots):
                raise ProductionError("DRAFT_CONTROL_SOURCE_OUTSIDE_ROOT")
            if not path.is_file():
                raise ProductionError("DRAFT_CONTROLS_INCOMPLETE")
            group.append(path)
        controls[index] = group
    if not cursor or cursor != plan["frames"]:
        raise ProductionError("DRAFT_TIMELINE_INVALID")
    return controls
