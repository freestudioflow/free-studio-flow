"""Construct a short temporal guide from an accepted image and dense scene controls."""

from PIL import Image

from fsf.production.contracts import ProductionError


def make_temporal_opening_guide(image, observations, buffers, ids, *, max_shift_fraction=.06):
    """Transfer only small, measured actor motion into a camera-aligned guide.

    The guide is a generation input. Each output frame still requires
    independent measurement on generated media.
    """
    import cv2
    import numpy as np

    source = cv2.cvtColor(np.asarray(image.convert("RGB")), cv2.COLOR_RGB2BGR)
    height, width = source.shape[:2]
    controls = []
    for path in buffers:
        with np.load(path, allow_pickle=False) as archived:
            scene_ids, scene_depth = archived["ids"], archived["depth"]
        if scene_ids.ndim != 2 or scene_ids.shape != scene_depth.shape:
            raise ProductionError("OPENING_GUIDE_CONTROL_INVALID")
        controls.append((
            cv2.resize(scene_ids, (width, height), interpolation=cv2.INTER_NEAREST),
            cv2.resize(scene_depth, (width, height), interpolation=cv2.INTER_NEAREST),
        ))
    if len(controls) < 5:
        raise ProductionError("OPENING_GUIDE_CONTROL_INCOMPLETE")
    actors = []
    initial_ids, _ = controls[0]
    occupied = np.zeros((height, width), np.uint8)
    for detection in observations:
        role = detection["identity"]
        if role not in ids:
            raise ProductionError("OPENING_GUIDE_IDENTITY_UNKNOWN")
        code = ids[role]
        initial = np.where(initial_ids == code)
        if not initial[0].size:
            raise ProductionError("OPENING_GUIDE_ACTOR_NOT_VISIBLE")
        x0, y0, x1, y1 = [
            round(v * n) for v, n in zip(detection["box"], (width, height, width, height), strict=True)
        ]
        if not (0 < x0 < x1 < width and 0 < y0 < y1 < height and x1-x0 >= 8 and y1-y0 >= 16):
            raise ProductionError("OPENING_GUIDE_ACTOR_BOX")
        labels = np.zeros((height, width), np.uint8)
        cv2.grabCut(source, labels, (x0, y0, x1-x0, y1-y0),
                    np.zeros((1, 65), np.float64), np.zeros((1, 65), np.float64),
                    2, cv2.GC_INIT_WITH_RECT)
        matte = np.isin(labels, [cv2.GC_FGD, cv2.GC_PR_FGD]).astype(np.uint8)
        if not matte.any() or np.any(matte & occupied):
            raise ProductionError("OPENING_GUIDE_ACTOR_MATTE_CONFLICT")
        occupied |= matte
        actors.append((code, [float(axis.mean()) for axis in initial], matte))
    if not actors:
        raise ProductionError("OPENING_GUIDE_CAST_EMPTY")
    plate = cv2.inpaint(source, occupied, 3, cv2.INPAINT_TELEA)
    result = [image.convert("RGB").copy()]
    for scene_ids, depth in controls[1:]:
        placed = []
        for code, origin, matte in actors:
            mask = scene_ids == code
            coords = np.where(mask)
            if not coords[0].size or not np.isfinite(depth[mask]).all():
                raise ProductionError("OPENING_GUIDE_DEPTH_UNVERIFIED")
            dy, dx = [round(float(axis.mean()) - origin[n]) for n, axis in enumerate(coords)]
            if abs(dx)>width*max_shift_fraction or abs(dy)>height*max_shift_fraction:
                raise ProductionError("OPENING_GUIDE_MOTION_UNSUPPORTED")
            matrix = np.float32([[1, 0, dx], [0, 1, dy]])
            moved = cv2.warpAffine(matte, matrix, (width, height), flags=cv2.INTER_NEAREST).astype(bool)
            actor_depth = float(np.median(depth[mask]))
            visible = moved & ~((scene_ids != code) & (depth + .05 < actor_depth))
            if np.count_nonzero(visible) < .60 * np.count_nonzero(matte):
                raise ProductionError("OPENING_GUIDE_OCCLUSION_UNSUPPORTED")
            placed.append((actor_depth, visible, cv2.warpAffine(source, matrix, (width, height))))
        frame = plate.copy()
        for _, mask, pixels in sorted(placed, key=lambda row: row[0], reverse=True):
            frame[mask] = pixels[mask]
        result.append(Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)))
    return result
