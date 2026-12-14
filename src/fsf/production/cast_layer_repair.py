"""Bounded image-space alignment of a detected actor with scene controls."""

from fsf.production.contracts import ProductionError


def visible_actor_band_coverage(image, plate, visible, *, band_count=4, tolerance=6):
    """Measure how much of each expected visible body band was filled.

    This detects a missing part after compositing. It does not identify what
    produced a changed pixel.
    """
    import numpy as np

    if image.shape != plate.shape or image.shape[:2] != visible.shape or image.ndim != 3:
        raise ProductionError("CAST_BAND_CONTROL_INVALID")
    delta = np.max(np.abs(image.astype(np.int16) - plate.astype(np.int16)), axis=2) > tolerance
    rows = np.flatnonzero(visible.any(axis=1))
    if not len(rows):
        return []
    edges = np.linspace(rows[0], rows[-1] + 1, band_count + 1, dtype=int)
    result = []
    for index, (start, stop) in enumerate(zip(edges[:-1], edges[1:], strict=True)):
        mask = visible[start:stop]
        expected = int(np.count_nonzero(mask))
        if expected >= 16:
            filled = int(np.count_nonzero(delta[start:stop] & mask))
            result.append({"band": index, "expected_pixels": expected, "filled_pixels": filled})
    return result


def actor_patch_ranges(rows, roles, *, max_frames=16):
    """Plan bounded actor repairs from independently reported frame defects."""
    if max_frames < 1:
        raise ValueError("max_frames must be positive")
    for role in roles:
        frames = sorted({row["frame"] for row in rows if row.get("identity") in (None, role)})
        cursor = 0
        while cursor < len(frames):
            begin = frames[cursor]
            stop = begin + 1
            cursor += 1
            while cursor < len(frames) and frames[cursor] == stop and stop - begin < max_frames:
                stop += 1
                cursor += 1
            yield role, begin, stop


def replace_visible_layers(baseline, donor, labels, requested_ids):
    """Replace a set of co-timed layers, preserving every pixel outside their visible masks.

    Inputs must be registered to the same shot. The result still requires
    independent cast, blocking and seam verification.
    """
    import numpy as np

    if (baseline.shape != donor.shape or baseline.ndim != 3 or baseline.shape[2] != 3
            or labels.shape != baseline.shape[:2] or not requested_ids or 0 in requested_ids):
        raise ProductionError("CAST_PATCH_CONTROL_INVALID")
    editable = np.isin(labels, tuple(requested_ids))
    output = baseline.copy()
    output[editable] = donor[editable]
    return output, editable


def compose_registered_cast(baseline, labels, depths, layers):
    """Resolve candidate layer overlap in staged depth order, independent of actor order."""
    import numpy as np

    if labels.shape != depths.shape or labels.shape != baseline.shape[:2]:
        raise ProductionError("CAST_PATCH_CONTROL_INVALID")
    owner = np.zeros(labels.shape, dtype=labels.dtype)
    staged_depth = np.full(labels.shape, np.inf)
    for code, (_, matte) in sorted(layers.items()):
        target = labels == code
        if matte.shape != labels.shape or not target.any() or not np.isfinite(depths[target]).all():
            raise ProductionError("CAST_PATCH_CONTROL_INVALID")
        rank = float(np.median(depths[target]))
        has_staged_owner = (owner != 0) & (owner == labels)
        wins = matte & (target | (~has_staged_owner & (rank < staged_depth)))
        owner[wins] = code
        staged_depth[wins] = rank
    result = baseline.copy()
    visibility = {code: owner == code for code in layers}
    for code, (image, _) in layers.items():
        result[visibility[code]] = image[visibility[code]]
    return result, visibility


def align_cast_layer(frame, box, control, object_id, *, protected_boxes=(), max_shift_fraction=.10):
    import cv2
    import numpy as np

    height, width = frame.shape[:2]
    with np.load(control, allow_pickle=False) as archive:
        ids = cv2.resize(archive["ids"], (width, height), interpolation=cv2.INTER_NEAREST)
        depth = archive["depth"][archive["ids"] == object_id]
        scene_depth = cv2.resize(archive["depth"], (width, height), interpolation=cv2.INTER_NEAREST)
    if not depth.size or not np.isfinite(depth).all():
        raise ProductionError("CAST_ALIGNMENT_CONTROL_INVALID")
    x0, y0, x1, y1 = (round(value * bound) for value, bound in zip(box, (width, height, width, height)))
    if not (0 < x0 < x1 < width and 0 < y0 < y1 < height and x1 - x0 >= 8 and y1 - y0 >= 16):
        raise ProductionError("CAST_ALIGNMENT_BOX_INVALID")
    target = ids == object_id
    ys, xs = np.where(target)
    dx, dy = round(xs.mean() - (x0 + x1) / 2), round(ys.mean() - (y0 + y1) / 2)
    if abs(dx) > width * max_shift_fraction or abs(dy) > height * max_shift_fraction:
        raise ProductionError("CAST_ALIGNMENT_SHIFT_UNSUPPORTED")
    segmentation = np.zeros((height, width), np.uint8)
    cv2.grabCut(frame, segmentation, (x0, y0, x1 - x0, y1 - y0),
                np.zeros((1, 65), np.float64), np.zeros((1, 65), np.float64), 2, cv2.GC_INIT_WITH_RECT)
    source = np.isin(segmentation, [cv2.GC_FGD, cv2.GC_PR_FGD]).astype(np.uint8)
    if np.count_nonzero(source) < .15 * (x1 - x0) * (y1 - y0):
        raise ProductionError("CAST_ALIGNMENT_SEGMENT_UNCERTAIN")
    matrix = np.float32([[1, 0, dx], [0, 1, dy]])
    moved = cv2.warpAffine(source, matrix, (width, height), flags=cv2.INTER_NEAREST).astype(bool)
    # A live-action person's outline need not match the proxy silhouette.
    # Hide moved pixels only where a nearer surface or cast member covers them.
    nearer = (ids != object_id) & (scene_depth + .05 < float(np.median(depth)))
    placed = moved & ~nearer
    for left, top, right, bottom in protected_boxes:
        left, top = max(0, int(left * width)), max(0, int(top * height))
        right, bottom = min(width, round(right * width)), min(height, round(bottom * height))
        if source[top:bottom, left:right].any():
            raise ProductionError("CAST_ALIGNMENT_SOURCE_OVERLAPS_CAST")
        placed[top:bottom, left:right] = False
    if np.count_nonzero(placed) < .80 * np.count_nonzero(source):
        raise ProductionError("CAST_ALIGNMENT_CONFLICT")
    translated = cv2.warpAffine(frame, matrix, (width, height))
    result = cv2.inpaint(frame, source, 3, cv2.INPAINT_TELEA)
    result[placed] = translated[placed]
    return result


def actor_edit_envelope(ids, depth, actor_id, *, equipment_id):
    """Return staged visible actor pixels, authorised region and foreground occluders."""
    import cv2
    import numpy as np

    target = ids == actor_id
    if not target.any():
        return target, target, target
    measured = depth[target]
    if not np.isfinite(measured).all():
        raise ProductionError("CAST_ALIGNMENT_CONTROL_INVALID")
    yy = np.where(target)[0]
    radius = max(2, round((yy.max()-yy.min()+1)*.12))
    envelope = cv2.dilate(target.astype(np.uint8), cv2.getStructuringElement(
        cv2.MORPH_ELLIPSE, (2*radius+1, 2*radius+1))) != 0
    nearer = np.isfinite(depth) & (depth + .05 < float(np.median(measured)))
    occluder = ~target & ((ids == equipment_id) | nearer)
    return target, envelope & ~occluder, occluder


def qualify_visible_actor(matte, target, permitted, occluder):
    """Do not count expected foreground occlusion against visible coverage."""
    packed = matte & permitted
    visible = matte & ~occluder
    if (not visible.any() or packed.sum() < .80 * visible.sum()
            or (packed & target).sum() < .55 * target.sum()):
        raise ProductionError("CAST_ALIGNMENT_CONFLICT")
    return packed


def place_segmented_actor(frame, destination, box, ids, depth, actor_id, *, equipment_id,
                          max_shift_fraction=.08, competing_boxes=None):
    """Fit a measured actor into its staged area with scene-depth occlusion."""
    import cv2
    import numpy as np

    height, width = frame.shape[:2]
    target, permitted, occluder = actor_edit_envelope(ids, depth, actor_id, equipment_id=equipment_id)
    yy, xx = np.where(target)
    if not xx.size:
        return np.zeros((height, width), bool)
    frame_box = tuple(round(v * bound) for v, bound in zip(box, (width, height, width, height), strict=True))
    left, top, right, bottom = frame_box
    if not (0 <= left < right <= width and 0 <= top < bottom <= height
            and right - left >= 8 and bottom - top >= 16):
        raise ProductionError("CAST_ALIGNMENT_BOX_INVALID")
    scale = (yy.max() - yy.min() + 1) / (bottom - top)
    dx = (float(xx.min() + xx.max()) - (left + right)) / 2
    dy = float(yy.max() + 1) - bottom
    large_shift = abs(dx) > width * max_shift_fraction
    if large_shift and competing_boxes is None:
        raise ProductionError("CAST_ALIGNMENT_SHIFT_UNSUPPORTED")
    # Run segmentation on the raw render, before the whitebox cutout can clip limbs.
    segmentation = np.zeros((height, width), np.uint8)
    cv2.grabCut(frame, segmentation, (left, top, right-left, bottom-top),
                np.zeros((1, 65)), np.zeros((1, 65)), 2, cv2.GC_INIT_WITH_RECT)
    source = np.isin(segmentation, (cv2.GC_FGD, cv2.GC_PR_FGD)).astype(np.uint8)
    if large_shift:
        # Pixels claimed by either detector for another subject cannot travel
        # with this layer, even where the subject boxes only partly intersect.
        for competing in competing_boxes:
            x0, y0, x1, y1 = (
                min(bound, max(0, round(value * bound)))
                for value, bound in zip(competing, (width, height, width, height), strict=True)
            )
            source[y0:y1, x0:x1] = 0
    if source.sum() < .15 * (right-left) * (bottom-top):
        raise ProductionError("CAST_ALIGNMENT_SEGMENT_UNCERTAIN")
    # A truncated visible silhouette can have very different extents from the
    # person detector box. Prefer staged fit, then try retaining native scale
    # and elevation. Both trials must satisfy the same visible matte checks.
    transforms = []
    if .65 <= scale <= 1.35 and abs(dy) <= height * max_shift_fraction:
        transforms.append([[scale, 0, dx + (1-scale)*(left+right)/2],
                           [0, scale, dy + (1-scale)*bottom]])
    transforms.extend(([[1, 0, 0], [0, 1, 0]], [[1, 0, dx], [0, 1, 0]]))
    for trial in transforms:
        transform = np.float32(trial)
        matte = cv2.warpAffine(source, transform, (width, height), flags=cv2.INTER_NEAREST) != 0
        try:
            packed = qualify_visible_actor(matte, target, permitted, occluder)
        except ProductionError:
            continue
        color = cv2.warpAffine(frame, transform, (width, height))
        destination[packed] = color[packed]
        return packed
    raise ProductionError("CAST_ALIGNMENT_CONFLICT")
