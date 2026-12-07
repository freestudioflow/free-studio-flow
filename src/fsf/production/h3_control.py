"""Bind rendered depth to the H3 model used by the sampler."""

import subprocess
from pathlib import Path

from fsf.production.contracts import ProductionError
from fsf.production.control import file_identity


def depth_video(buffers, target, *, ffmpeg, fps, near_m, far_m):
    import numpy as np

    if not buffers or not 0 < near_m < far_m or fps != 24:
        raise ProductionError("H3_DEPTH_PROFILE_INVALID")
    frames = []
    sources = []
    shape = None
    for path in buffers:
        sources.append(file_identity(path))
        with np.load(path, allow_pickle=False) as payload:
            z = payload["depth"]
        if z.ndim != 2 or (shape is not None and z.shape != shape):
            raise ProductionError("H3_DEPTH_SHAPE_INVALID")
        shape = z.shape
        valid = np.isfinite(z) & (z > 0)
        disparity = np.zeros(shape, dtype=np.float32)
        disparity[valid] = 1 / z[valid]
        pixels = np.clip((disparity - 1 / far_m) / (1 / near_m - 1 / far_m), 0, 1)
        if np.ptp(pixels) == 0:
            raise ProductionError("H3_DEPTH_FRAME_EMPTY")
        frames.append(np.rint(pixels * 255).astype(np.uint8).tobytes())
    height, width = shape
    subprocess.run([ffmpeg, "-v", "error", "-n", "-f", "rawvideo", "-pixel_format", "gray",
                    "-video_size", f"{width}x{height}", "-framerate", str(fps), "-i", "-",
                    "-vf", "pad=ceil(iw/2)*2:ceil(ih/2)*2", "-c:v", "libx264", "-crf", "0",
                    "-pix_fmt", "yuv420p", str(target)], input=b"".join(frames), check=True)
    if sources != [file_identity(path) for path in buffers]:
        raise ProductionError("VISIBILITY_CONTROL_CHANGED")
    return {"video": file_identity(target), "buffers": sources, "frames": len(frames),
            "fps": fps, "near_m": near_m, "far_m": far_m}


def bind_depth_video(graph, filename, patch, *, frames):
    target = graph["conditioning"]["inputs"]["length"]
    if (not 5 <= frames <= target < frames + 17
            or (target - 5) % 17 or Path(filename).name != filename or not patch):
        raise ProductionError("H3_CONTROL_TIMELINE_MISMATCH")
    graph["depth_input"] = {"class_type": "LoadVideo", "inputs": {"file": filename}}
    graph["depth_frames"] = {"class_type": "GetVideoComponents",
                             "inputs": {"video": ["depth_input", 0]}}
    graph["depth_patch"] = {"class_type": "ModelPatchLoader", "inputs": {"name": patch}}
    graph["depth_control"] = {"class_type": "MiniMaxH3FunControlNetApply", "inputs": {
        "model": ["unet_loader", 0], "model_patch": ["depth_patch", 0], "vae": ["vae_video", 0],
        "control_video": ["depth_frames", 0], "strength": 1.0, "start_percent": 0.0,
        "end_percent": 1.0,
    }}
    for node in ("guider", "scheduler"):
        graph[node]["inputs"]["model"] = ["depth_control", 0]


def bind_scene_plate(graph, plate, mask):
    """Allow H3 to regenerate actor regions while retaining the Blender plate."""
    for key, filename in (("scene_plate", plate), ("actor_mask", mask)):
        if Path(filename).name != filename:
            raise ProductionError("H3_CONTROL_INPUT_INVALID")
        graph[key] = {"class_type": "LoadVideo", "inputs": {"file": filename}}
        graph[key + "_frames"] = {"class_type": "GetVideoComponents",
                                  "inputs": {"video": [key, 0]}}
    graph["actor_mask_channel"] = {"class_type": "ImageToMask", "inputs": {
        "image": ["actor_mask_frames", 0], "channel": "red"}}
    graph["depth_control"]["inputs"].update(
        source_video=["scene_plate_frames", 0], mask=["actor_mask_channel", 0])


def scene_assets(buffer, plate, actor_codes, size):
    """Read the authored RGB plate and actor-only visibility mask at one time."""
    import numpy as np
    from PIL import Image

    with np.load(buffer, allow_pickle=False) as archive:
        ids = archive["ids"]
    with Image.open(plate) as image:
        expected = np.asarray(image.convert("RGB").resize(size, Image.Resampling.BILINEAR))
    mask = Image.fromarray(np.isin(ids, actor_codes).astype(np.uint8) * 255)
    return expected, np.asarray(mask.resize(size, Image.Resampling.NEAREST)) != 0


def encode_scene_frames(frames, target, *, ffmpeg, size, pixel_format="rgb24"):
    width, height = size
    process = subprocess.Popen([
        ffmpeg, "-v", "error", "-n", "-f", "rawvideo", "-pixel_format", pixel_format,
        "-video_size", f"{width}x{height}", "-framerate", "24", "-i", "-",
        "-c:v", "libx264rgb", "-crf", "0", str(target),
    ], stdin=subprocess.PIPE)
    try:
        with process.stdin:
            for frame in frames:
                process.stdin.write(frame.tobytes())
    finally:
        if process.wait():
            raise ProductionError("H3_SCENE_PLATE_ENCODING_FAILED")


def seal_scene_pixels(video, output, *, assets, ffmpeg, size):
    """Composite only the actor mask and prove every other decoded pixel is preserved."""
    import numpy as np

    def decoded(path):
        width, height = size
        with subprocess.Popen([
            ffmpeg, "-v", "error", "-xerror", "-i", str(path), "-f", "rawvideo",
            "-pix_fmt", "rgb24", "-",
        ], stdout=subprocess.PIPE) as process:
            for _ in assets:
                data = process.stdout.read(width * height * 3)
                if len(data) != width * height * 3:
                    raise ProductionError("H3_SCENE_PLATE_DECODE_FAILED")
                yield np.frombuffer(data, dtype=np.uint8).reshape(height, width, 3)
            process.stdout.read()
            if process.wait():
                raise ProductionError("H3_SCENE_PLATE_DECODE_FAILED")

    sealed = (np.where(mask[..., None], frame, plate)
              for frame, (plate, mask) in zip(decoded(video), assets, strict=True))
    encode_scene_frames(sealed, output, ffmpeg=ffmpeg, size=size)
    verify_scene_pixels(output, assets=assets, ffmpeg=ffmpeg, size=size)


def verify_scene_pixels(video, *, assets, ffmpeg, size):
    """Fail closed if a generation or repair changed a protected scene pixel."""
    import numpy as np

    width, height = size
    with subprocess.Popen([ffmpeg, "-v", "error", "-xerror", "-i", str(video),
                           "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                          stdout=subprocess.PIPE) as process:
        for index, (plate, mask) in enumerate(assets):
            data = process.stdout.read(width * height * 3)
            if len(data) != width * height * 3:
                raise ProductionError("H3_SCENE_PLATE_DECODE_FAILED")
            frame = np.frombuffer(data, dtype=np.uint8).reshape(height, width, 3)
            if not np.array_equal(frame[~mask], plate[~mask]):
                process.kill()
                raise ProductionError(f"H3_PROTECTED_SCENE_CHANGED_FRAME_{index}")
        if process.stdout.read(1) or process.wait():
            process.kill()
            raise ProductionError("H3_SCENE_PLATE_DECODE_FAILED")


def measure_actor_fill(video, controls, actor_codes, *, minimum_pixels=64, dark_limit=16):
    """Detect nearly black cast silhouettes before spending an identity review."""
    import cv2 as cv
    import numpy as np

    capture = cv.VideoCapture(str(video))
    failures = []
    try:
        for index, control in enumerate(controls):
            ok, frame = capture.read()
            if not ok:
                raise ProductionError("H3_ACTOR_FILL_SOURCE_TRUNCATED")
            with np.load(control, allow_pickle=False) as d:
                ids = cv.resize(d["ids"], frame.shape[1::-1], interpolation=cv.INTER_NEAREST)
            dark = frame.max(axis=2) < dark_limit
            for identity, code in actor_codes.items():
                mask = ids == code
                if int(mask.sum()) >= minimum_pixels:
                    fraction = float(dark[mask].mean())
                    if fraction >= .78 and float(np.median(frame[mask])) <= 8:
                        failures.append({"frame": index, "identity": identity,
                                         "code": "H3_ACTOR_FILL_BLACK_SILHOUETTE",
                                         "dark_fraction": fraction})
    finally:
        capture.release()
    return failures
