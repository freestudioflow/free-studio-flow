"""Measure registered appearance and motion on decoded repair frames."""
from PIL import Image, ImageChops, ImageMath, ImageFilter


def appearance_residual(frame, reference, mask, limit, *, previous=None, previous_reference=None):
    """Use a signed temporal residual so reversed motion cannot pass by magnitude."""
    bands = list(ImageChops.difference(frame, reference).split())
    if previous is not None:
        bands = [
            ImageMath.lambda_eval(
                lambda p: p["convert"](abs(p["now"] - p["prev"] - p["ref"] + p["prev_ref"]), "L"),
                now=now, prev=prev, ref=ref, prev_ref=prev_ref,
            )
            for now, prev, ref, prev_ref in zip(frame.split(), previous.split(),
                                               reference.split(), previous_reference.split(), strict=True)
        ]
    peak = ImageChops.lighter(ImageChops.lighter(bands[0], bands[1]), bands[2])
    return ImageChops.multiply(peak.point(lambda value: 255 if value > limit else 0), mask)


def measure_appearance(frame, reference, mask, limit, max_excess, *, previous=None, previous_reference=None):
    excess = appearance_residual(frame, reference, mask, limit, previous=previous,
                                 previous_reference=previous_reference).histogram()[255]
    return {"pixels": mask.histogram()[255], "excess_pixels": excess, "pass": excess <= max_excess}

def _palette_distance(frame, palette):
    distance = Image.new("L", frame.size, 255)
    for color in palette:
        red, green, blue = ImageChops.difference(frame, Image.new("RGB", frame.size, tuple(color))).split()
        distance = ImageChops.darker(distance, ImageChops.lighter(ImageChops.lighter(red, green), blue))
    return distance


def measure_layer_shape(frame, watch, visible, occluded, palette, tolerance, prior,
                        *, max_missing, max_extra, max_occluded, max_step, exclusion_palette=(), channel_bounds=(), verified=None):
    """Measure a visible material layer, including silhouette overlap and motion."""
    distance = _palette_distance(frame, palette)
    found = distance.point(lambda value: 255 if value <= tolerance else 0)
    if exclusion_palette:
        # A tied color is ambiguous. Count it as missing rather than calling it a match.
        separation = ImageChops.subtract(_palette_distance(frame, exclusion_palette), distance)
        found = ImageChops.multiply(found, separation.point(lambda value: 255 if value else 0))
    for first, second, minimum, maximum in channel_bounds:
        # Evaluate signed channel differences before clipping.
        valid = ImageMath.lambda_eval(
            lambda p: p["convert"](((p["a"] - p["b"] >= minimum)
                                     & (p["a"] - p["b"] <= maximum)) * 255, "L"),
            a=frame.getchannel(first), b=frame.getchannel(second),
        )
        found = ImageChops.multiply(found, valid)
    if verified is not None:
        mask, reference = verified
        changed = appearance_residual(frame, reference, mask, 0)
        found = ImageChops.lighter(found, ImageChops.subtract(mask, changed))
    found = ImageChops.multiply(found, watch)
    missing = ImageChops.subtract(visible, found).histogram()[255]
    extra = ImageChops.subtract(found, visible).histogram()[255]
    obstruction = ImageChops.multiply(found, occluded).histogram()[255]
    visible_pixels = found.histogram()[255]
    center = None
    if visible_pixels:
        # Bound the impact of a few false detections and keep the track in image coordinates.
        def median_coordinate(image):
            cumulative = 0
            for column in range(image.width):
                cumulative += image.crop((column, 0, column + 1, image.height)).histogram()[255]
                if cumulative * 2 >= visible_pixels:
                    return column
            raise AssertionError("visible pixel count changed")

        crop = found.getbbox()
        feature = found.crop(crop)
        center = [crop[0] + median_coordinate(feature),
                  crop[1] + median_coordinate(feature.transpose(Image.Transpose.TRANSPOSE))]
    step = None if prior is None or center is None else sum((a - b) ** 2 for a, b in zip(prior, center)) ** .5
    return {"missing": missing, "extra": extra, "occluded": obstruction, "center": center, "step": step,
            "pass": center is not None and missing <= max_missing and extra <= max_extra
            and obstruction <= max_occluded and (step is None or step <= max_step)}

def warp_layer_tip(image, dx, dy, tip, anchor, *, resample):
    """Move a registered layer tip while holding the distal anchor fixed."""
    if not 0 <= tip < anchor <= image.height or abs(dy) >= anchor - tip:
        raise ValueError("Invalid anchored layer displacement")
    knots = sorted({0, tip, anchor, image.height})
    mesh = []
    for top, bottom in zip(knots, knots[1:]):
        def at(y):
            weight = max(0, min(1, (anchor - y) / (anchor - tip)))
            return -dx * weight, y - dy * weight
        x0, y0 = at(top)
        x1, y1 = at(bottom)
        width = image.width
        mesh.append(((0, top, width, bottom), (x0, y0, x1, y1, x1 + width, y1, x0 + width, y0)))
    return image.transform(image.size, Image.Transform.MESH, mesh, resample)

def register_layer_rows(layer, matte, target_matte, start, stop):
    """Join a moving layer to an existing surface by aligning its row silhouettes."""
    if not 0 <= start < stop <= layer.height or layer.size != matte.size or matte.size != target_matte.size:
        raise ValueError("Invalid layer row registration")
    result, result_matte = layer.copy(), matte.copy()
    for y in range(start, layer.height):
        row = (0, y, layer.width, y + 1)
        old = matte.crop(row).getbbox()
        target = target_matte.crop(row).getbbox()
        if old is None or target is None:
            continue
        amount = min(1, (y - start) / (stop - start))
        left, right = [round(a + (b - a) * amount) for a, b in zip(old[::2], target[::2], strict=True)]
        if left >= right:
            continue
        span = (old[0], y, old[2], y + 1)
        result.paste(layer.crop(span).resize((right - left, 1), Image.Resampling.BILINEAR), (left, y))
        result_matte.paste(0, row)
        result_matte.paste(matte.crop(span).resize((right - left, 1), Image.Resampling.BILINEAR), (left, y))
    return result, result_matte

def transfer_layer_texture(layer, matte, texture, texture_matte, row_offset, *, blur=0):
    """Map registered material samples onto the destination silhouette."""
    if len({layer.size, matte.size, texture.size, texture_matte.size}) != 1:
        raise ValueError("Layer and texture dimensions differ")
    result = layer.copy()
    for y in range(layer.height):
        sample_y = min(max(0, y + row_offset), layer.height - 1)
        target = matte.crop((0, y, layer.width, y + 1)).getbbox()
        source = texture_matte.crop((0, sample_y, layer.width, sample_y + 1)).getbbox()
        if target is None or source is None:
            continue
        left, _, right, _ = target
        start, _, stop, _ = source
        sample = texture.crop((start, sample_y, stop, sample_y + 1))
        result.paste(sample.resize((right - left, 1), Image.Resampling.BILINEAR), (left, y))
    if blur:
        result = result.filter(ImageFilter.GaussianBlur(blur))
    return Image.composite(result, layer, matte)

def compose_visible_layer(projected, required_visible, front_occlusion):
    """Combine a projected layer with retained visible evidence, then apply occlusion."""
    if len({projected.size, required_visible.size, front_occlusion.size}) != 1:
        raise ValueError("Visible layer masks have different dimensions")
    return ImageChops.subtract(ImageChops.lighter(projected, required_visible), front_occlusion)

def locate_layer_anchor(frame, reference, mask, point, radius, max_error):
    """Register the same textured landmark independently of the visible layer area."""
    bounds = mask.getbbox()
    if bounds is None:
        return None
    x0, y0, x1, y1 = bounds
    patch, support = reference.crop(bounds), mask.crop(bounds)
    count = support.histogram()[255]
    from PIL import ImageStat
    if count < 4 or max(ImageStat.Stat(patch, support).stddev) < 3:
        return None
    samples = []
    for dy in range(max(-radius, -y0), min(radius, frame.height - y1) + 1):
        for dx in range(max(-radius, -x0), min(radius, frame.width - x1) + 1):
            candidate = frame.crop((x0 + dx, y0 + dy, x1 + dx, y1 + dy))
            score = sum(ImageStat.Stat(ImageChops.difference(candidate, patch), support).sum)
            samples.append((score, dx, dy))
    samples.sort()
    if not samples or samples[0][0] > max_error * count * 3:
        return None
    score, dx, dy = samples[0]
    if len(samples) > 1 and samples[1][0] == score:
        return None
    return [point[0] + dx, point[1] + dy]
