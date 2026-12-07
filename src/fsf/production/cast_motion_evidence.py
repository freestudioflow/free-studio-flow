"""Track image features between measured cast anchors without inventing detections."""


def track_visible_features(frames, masks, start, stop):
    """Return independently tracked image points that remain in the staged visible area."""
    import cv2
    import numpy as np

    def sample(frame, points):
        x, y = np.rint(points[:, 0]).astype(int), np.rint(points[:, 1]).astype(int)
        height, width = masks[frame].shape
        valid = (x >= 0) & (x < width) & (y >= 0) & (y < height)
        valid[valid] = masks[frame][y[valid], x[valid]] != 0
        return valid

    anchor = np.ascontiguousarray(masks[start], dtype=np.uint8)
    points = cv2.goodFeaturesToTrack(frames[start], 64, .015, 3, mask=anchor)
    count = len(points) if points is not None else 0
    observations = {start: count}
    step = 1 if start < stop else -1
    options = {"winSize": (15, 15), "maxLevel": 2}
    for frame in range(start + step, stop + step, step):
        previous = frame - step
        if points is not None and len(points):
            moved, forward, _ = cv2.calcOpticalFlowPyrLK(
                frames[previous], frames[frame], points, None, **options)
            if moved is None:
                points = None
            else:
                back, reverse, _ = cv2.calcOpticalFlowPyrLK(
                    frames[frame], frames[previous], moved, None, **options)
                if back is None:
                    points = None
                else:
                    valid = (forward.ravel() != 0) & (reverse.ravel() != 0)
                    valid &= np.linalg.norm((points-back).reshape(-1, 2), axis=1) <= 1.0
                    valid &= sample(frame, moved.reshape(-1, 2))
                    points = moved[valid]
        observations[frame] = len(points) if points is not None else 0
    return observations
