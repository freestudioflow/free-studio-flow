"""Scoped actor rerendering for any backend that consumes dense scene controls."""

from dataclasses import dataclass
from pathlib import Path

from PIL import Image

from fsf.production.contracts import ProductionError
from fsf.production.control import file_identity


@dataclass(frozen=True)
class ActorControl:
    frame: int
    buffer: Path
    clean_plate: Path
    sha256: str
    plate_sha256: str
    observed_actor_mask: Path
    observed_mask_sha256: str


@dataclass(frozen=True)
class ActorRegenerationRequest:
    actor_id: str
    object_id: int
    controls: tuple[ActorControl, ...]
    references: tuple[Path, ...]
    before: Image.Image | None
    after: Image.Image | None


class DenseActorRepair:
    """WindowQuality tool backed by an explicitly qualified dense renderer.

    The renderer returns one full-size RGBA actor-only layer per requested
    frame. The controls callback resolves frozen inputs from the job plan.
    The renderer receives neither the delivery path nor writable checkpoints.
    """

    required_controls = frozenset({"actor_mask", "metric_depth"})

    def __init__(self, controls, render, *, supported_controls):
        if (not self.required_controls.issubset(supported_controls)
                or not callable(controls) or not callable(render)):
            raise ProductionError("DENSE_ACTOR_CONTROL_UNSUPPORTED")
        self.controls = controls
        self.render = render

    def __call__(self, frames, segment, scope, deadline):
        if not scope.identity or not 0 <= scope.start < scope.stop <= len(frames):
            raise ProductionError("DENSE_ACTOR_REPAIR_SCOPE")
        object_id, selected, references = self.controls(segment, scope)
        selected, references = tuple(selected), tuple(references)
        first = segment["context"][0] + scope.start
        if (not references or type(object_id) is not int or not 1 <= object_id <= 255
                or tuple(control.frame for control in selected)
                != tuple(range(first, first + scope.stop - scope.start))):
            raise ProductionError("DENSE_ACTOR_REPAIR_CONTROLS")
        for control in selected:
            _verify_control(control)
        reference_hashes = [file_identity(path) for path in references]
        request = ActorRegenerationRequest(
            scope.identity, object_id, selected, references,
            frames[scope.start - 1].copy() if scope.start else None,
            frames[scope.stop].copy() if scope.stop < len(frames) else None,
        )
        layers = list(self.render(request, deadline))
        if len(layers) != len(selected):
            raise ProductionError("DENSE_ACTOR_REPAIR_FRAME_COUNT")
        if reference_hashes != [file_identity(path) for path in references]:
            raise ProductionError("DENSE_ACTOR_REFERENCE_CHANGED")
        repaired = []
        for frame, control, layer in zip(frames[scope.start:scope.stop], selected, layers, strict=True):
            _verify_control(control)
            repaired.append(_composite(frame, control, object_id, layer))
        return repaired

    def as_tools(self, *, check, codes, name="regenerate_actor_layer"):
        """Expose this capability to the model only for matching scoped defects."""
        return {(check, code): {name: self} for code in codes}


def _verify_control(control):
    if (file_identity(control.buffer)["sha256"] != control.sha256
            or file_identity(control.clean_plate)["sha256"] != control.plate_sha256
            or file_identity(control.observed_actor_mask)["sha256"] != control.observed_mask_sha256):
        raise ProductionError("DENSE_ACTOR_CONTROL_CHANGED")


def _composite(candidate, control, object_id, layer):
    import numpy as np

    if not isinstance(layer, Image.Image) or layer.mode != "RGBA" or layer.size != candidate.size:
        raise ProductionError("DENSE_ACTOR_INVALID_LAYER")
    with np.load(control.buffer, allow_pickle=False) as archive:
        ids, depth = archive["ids"], archive["depth"]
    if ids.ndim != 2 or ids.shape != depth.shape or not np.isfinite(depth[ids == object_id]).all():
        raise ProductionError("DENSE_ACTOR_INVALID_DEPTH")
    visible = Image.fromarray((ids == object_id).astype(np.uint8) * 255).resize(
        candidate.size, Image.Resampling.NEAREST)
    alpha = np.minimum(np.asarray(layer.getchannel("A")), np.asarray(visible))
    if visible.getbbox() and not alpha.any():
        raise ProductionError("DENSE_ACTOR_EMPTY_LAYER")
    with Image.open(control.observed_actor_mask) as observation:
        if observation.size != candidate.size:
            raise ProductionError("DENSE_ACTOR_OBSERVED_MASK_SIZE")
        stale = np.asarray(observation.convert("1"))
    repairable = np.asarray(visible) != 0
    restore = Image.fromarray((stale | repairable).astype(np.uint8) * 255)
    with Image.open(control.clean_plate) as plate:
        if plate.size != candidate.size:
            raise ProductionError("DENSE_ACTOR_CLEAN_PLATE_SIZE")
        # Remove the independently segmented old actor as well as any holes
        # left inside the newly rendered actor region.
        result = candidate.copy()
        result.paste(plate.convert(candidate.mode), mask=restore)
    result.paste(layer.convert(candidate.mode), mask=Image.fromarray(alpha))
    return result
