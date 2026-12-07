"""Evaluate decoded pixels against independent, frame-indexed obligations."""

from dataclasses import dataclass
from math import hypot, isfinite
from typing import Callable

from PIL import Image, ImageChops, ImageStat


@dataclass(frozen=True)
class PixelObligation:
    code: str
    identity: str
    box: tuple[int, int, int, int]
    reference: Image.Image
    max_error: float
    visible_mask: Image.Image | None = None


@dataclass(frozen=True)
class LandmarkObligation:
    code: str
    identity: str
    expected: tuple[float, ...]
    tolerance: tuple[float, ...]
    angular: tuple[int, ...] = ()
    point_pair: tuple[str, str] | None = None


def composition_obligations(expected, *, point_tolerance, scale_tolerance):
    """Compile independent equipment and framing checks from projected landmarks."""
    if len(expected) < 3 or any(
        len(point) != 2 or any(not isfinite(value) or not 0 <= value <= 1 for value in point)
        for point in expected.values()
    ):
        raise ValueError("composition requires three projected landmarks")
    points = tuple(sorted(expected))
    origin, second, third = (expected[name] for name in points[:3])
    if abs((second[0] - origin[0]) * (third[1] - origin[1])
           - (second[1] - origin[1]) * (third[0] - origin[0])) < .001:
        raise ValueError("composition landmarks must span the picture")
    results = [
        LandmarkObligation("EQUIPMENT_LANDMARK_MISMATCH", name, tuple(expected[name]),
                           (point_tolerance, point_tolerance))
        for name in points
    ]
    pairs = [(left, right) for i, left in enumerate(points) for right in points[i + 1:]]
    for left, right in pairs:
        x0, y0 = expected[left]
        x1, y1 = expected[right]
        results.append(LandmarkObligation(
            "CAMERA_COMPOSITION_MISMATCH", f"{left}/{right}",
            (hypot(x1 - x0, y1 - y0),), (scale_tolerance,), point_pair=(left, right)))
    return results


def pixel_error(candidate, reference, mask=None):
    if candidate.size != reference.size or (mask is not None and mask.size != candidate.size):
        raise ValueError("pixel evidence dimensions disagree")
    delta = ImageChops.difference(candidate.convert("RGB"), reference.convert("RGB"))
    if mask is not None:
        mask = mask.convert("1")
        if not mask.getbbox():
            return None
    return sum(ImageStat.Stat(delta, mask).mean) / 3


def measure_opening_anchor(candidate, incoming, *, max_error):
    """Measure the decoded first frame against the co-timed approved anchor."""
    if not isfinite(max_error) or not 0 < max_error <= 255:
        raise ValueError("invalid opening anchor threshold")
    error = pixel_error(candidate, incoming.convert("RGB").resize(candidate.size))
    return {"frame": 0, "pixel_error": error, "max_error": max_error,
            "status": "pass" if error <= max_error else "fail"}


class DecodedFrameChecks:
    """Use trusted control renders for pixels and independent detectors for landmarks.

    The landmark adapter must measure the supplied candidate frame. Positions
    and angles use the coordinate system of the frozen expectation.
    """

    def __init__(self, obligations: Callable, measure: Callable):
        self.obligations = obligations
        self.measure = measure

    def __call__(self, frames, segment):
        defects = []
        for index, (frame, checks) in enumerate(zip(frames, self.obligations(segment), strict=True)):
            for check in checks:
                error = self._measure(frame, check)
                if error is None or error > 1:
                    defects.append({"frame": index, "identity": check.identity, "code": check.code,
                                    "reason": "unmeasured" if error is None else "out_of_tolerance",
                                    "normalized_error": error})
        return defects

    def _measure(self, frame, check):
        if isinstance(check, PixelObligation):
            x0, y0, x1, y1 = check.box
            if not (0 <= x0 < x1 <= frame.width and 0 <= y0 < y1 <= frame.height
                    and isfinite(check.max_error) and check.max_error > 0):
                raise ValueError("invalid pixel obligation")
            error = pixel_error(frame.crop(check.box), check.reference, check.visible_mask)
            return None if error is None else error / check.max_error
        if not isinstance(check, LandmarkObligation):
            raise ValueError("unknown frame obligation")
        if check.point_pair is None:
            seen = self.measure(frame, check)
        else:
            points = [self.measure(frame, LandmarkObligation(
                "EQUIPMENT_LANDMARK_MISMATCH", name, (), ())) for name in check.point_pair]
            seen = None
            if all(point is not None and len(point) == 2 for point in points):
                left, right = points
                seen = (hypot(right[0] - left[0], right[1] - left[1]),)
        if (not check.expected or len(check.expected) != len(check.tolerance)
                or any(not isfinite(v) for v in check.expected)
                or any(not isfinite(v) or v <= 0 for v in check.tolerance)
                or any(i < 0 or i >= len(check.expected) for i in check.angular)):
            raise ValueError("invalid landmark obligation")
        if seen is None or len(seen) != len(check.expected) or any(not isfinite(v) for v in seen):
            return None
        differences = []
        for index, (actual, wanted, bound) in enumerate(zip(seen, check.expected, check.tolerance, strict=True)):
            delta = actual - wanted
            if index in check.angular:
                delta = (delta + 180) % 360 - 180
            differences.append(abs(delta) / bound)
        return max(differences)


def composite_visible_patch(candidate, reference, box, visible_mask):
    """Apply a control-rendered patch without changing protected pixels."""
    if reference.size != visible_mask.size or candidate.crop(box).size != reference.size:
        raise ValueError("patch dimensions disagree")
    result = candidate.copy()
    result.paste(reference.convert(candidate.mode), box, visible_mask.convert("1"))
    return result


class OverlapContinuity:
    """Compare decoded, co-timed overlap with independently accepted pixels."""

    def __init__(self, limit):
        if not isfinite(limit) or not 0 < limit <= 255:
            raise ValueError("invalid overlap threshold")
        self.limit = limit

    def __call__(self, frames, segment, previous):
        count = segment["core"][0] - segment["context"][0]
        if len(previous) != count or count > len(frames):
            raise ValueError("overlap evidence does not match the segment")
        return [{"frame": index, "code": "SEAM_OVERLAP_MISMATCH", "pixel_error": error}
                for index, (candidate, accepted) in enumerate(zip(frames[:count], previous, strict=True))
                if (error := pixel_error(candidate, accepted)) > self.limit]
