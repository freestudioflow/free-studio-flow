"""Cross-boundary discontinuity evidence and inward-only seam correction."""
from PIL import Image, ImageChops, ImageFilter, ImageMath

from fsf.production.contracts import integer


def _edges(frame, mask):
    # Compare adjacent pairs without offset wraparound at the image borders.
    width, height = mask.size
    for first, second in (((0, 0, width - 1, height), (1, 0, width, height)),
                          ((0, 0, width, height - 1), (0, 1, width, height))):
        if first[2] <= first[0] or first[3] <= first[1]:
            continue
        left, right = mask.crop(first), mask.crop(second)
        crosses = ImageChops.difference(left, right)
        red, green, blue = ImageChops.difference(frame.crop(first), frame.crop(second)).split()
        gradient = ImageChops.lighter(ImageChops.lighter(red, green), blue)
        yield first, second, left, right, crosses, gradient


def measure_seam(before, after, mask, limit, expected=None):
    """Measure newly introduced gradient at edges crossing the authorized mask."""
    # Restrict pixel work to the mask and its neighboring samples.
    bounds = mask.getbbox()
    if bounds:
        x0, y0, x1, y1 = bounds
        box = (max(0, x0 - 4), max(0, y0 - 4), min(mask.width, x1 + 4), min(mask.height, y1 + 4))
        before, after, mask = (image.crop(box) for image in (before, after, mask))
        if expected is not None:
            expected = expected.crop(box)
    counts = [0] * 256
    pairs = 0
    inward_counts = [0] * 256
    inward_pairs = 0
    expected_pairs = 0
    rim = ImageChops.subtract(mask, mask.filter(ImageFilter.MinFilter(7)))
    for original, repaired in zip(_edges(before, mask), _edges(after, mask), strict=True):
        crossing = repaired[4]
        pairs += crossing.histogram()[255]
        excess = ImageChops.subtract(repaired[5], original[5])
        if expected is not None:
            # A declared contour is evidence only at matching pixels and
            # in the same contrast direction, channel by channel.
            first, second = repaired[:2]
            residuals = []
            for x, y, u, v in zip(after.crop(first).split(), after.crop(second).split(),
                                  expected.crop(first).split(), expected.crop(second).split(), strict=True):
                positive = ImageChops.subtract(y, x)
                negative = ImageChops.subtract(x, y)
                pos_allowed = ImageChops.lighter(original[5], ImageChops.subtract(v, u))
                neg_allowed = ImageChops.lighter(original[5], ImageChops.subtract(u, v))
                residuals.append(ImageChops.lighter(ImageChops.subtract(positive, pos_allowed),
                                                     ImageChops.subtract(negative, neg_allowed)))
            excess = ImageChops.lighter(ImageChops.lighter(residuals[0], residuals[1]), residuals[2])
            explained = ImageChops.subtract(ImageChops.subtract(repaired[5], original[5]), excess)
            expected_pairs += sum(explained.histogram(mask=crossing)[1:])
        for value, frequency in enumerate(excess.histogram(mask=crossing)):
            counts[value] += frequency
        first, second, left, right = repaired[:4]
        rim_pairs = ImageChops.multiply(ImageChops.multiply(left, right),
                                        ImageChops.lighter(rim.crop(first), rim.crop(second)))
        inward_pairs += rim_pairs.histogram()[255]
        for value, frequency in enumerate(excess.histogram(mask=rim_pairs)):
            inward_counts[value] += frequency
    flagged = sum(counts[limit + 1:])
    peak = max((value for value, frequency in enumerate(counts) if frequency), default=0)
    return {"boundary_pairs": pairs, "excess_pairs": flagged, "peak_added_gradient": peak,
            "inward_pairs": inward_pairs, "inward_excess_pairs": sum(inward_counts[limit + 1:]),
            "peak_inward_gradient": max((value for value, frequency in enumerate(inward_counts) if frequency), default=0),
            "expected_contour_pairs": expected_pairs, "gradient_limit": limit}


def _gradient_patch(before, after, guide, mask, iterations):
    """Diffuse boundary color offsets while retaining the repaired gradients."""
    neutral = Image.new("RGB", mask.size, (128, 128, 128))
    boundary = ImageChops.subtract(before, guide, offset=128)
    field = Image.composite(neutral, boundary, mask)
    neighbors = ImageFilter.Kernel((3, 3), (0, 1, 0, 1, 0, 1, 0, 1, 0), scale=4)
    for _ in range(iterations):
        field = Image.composite(field.filter(neighbors), boundary, mask)
    return Image.composite(ImageChops.add(after, field, offset=-128), before, mask)

def _project_edge_gradients(original, patch, edit, limit, locked=None):
    """Project the repaired contour onto the original edge gradient budget."""
    rim = ImageChops.subtract(edit, edit.filter(ImageFilter.MinFilter(7)))
    writable = (ImageChops.subtract(edit, locked) if locked is not None else edit).load()
    baseline = original.load()
    result = patch.copy()
    pixels = result.load()
    width, height = edit.size
    edges = []
    for y in range(height):
        for x in range(width):
            if not rim.getpixel((x, y)):
                continue
            point = (x, y)
            for neighbor in ((x - 1, y), (x + 1, y), (x, y - 1), (x, y + 1)):
                nx, ny = neighbor
                if 0 <= nx < width and 0 <= ny < height:
                    if not writable[point] and not writable[neighbor]:
                        continue
                    fixed = not writable[neighbor]
                    if not fixed and neighbor < point and rim.getpixel(neighbor):
                        continue
                    budget = limit + max(abs(a - b) for a, b in zip(baseline[point], baseline[neighbor]))
                    edges.append((point, neighbor, fixed, budget))
    for sweep in range(56):
        for point, neighbor, fixed, budget in (edges if sweep % 2 == 0 else reversed(edges)):
            left, right = pixels[point], pixels[neighbor]
            correction = [max(-budget, min(budget, a - b)) - (a - b) for a, b in zip(left, right)]
            if not any(correction):
                continue
            if not writable[point]:
                pixels[neighbor] = tuple(b - change for b, change in zip(right, correction))
                continue
            adjustment = correction if fixed else [value // 2 for value in correction]
            pixels[point] = tuple(a + change for a, change in zip(left, adjustment))
            if not fixed:
                pixels[neighbor] = tuple(b + half - full for b, half, full in zip(right, adjustment, correction))
    return result

def reconcile_seam(before, after, mask, policy, *, eligible=None, expected=None, guide=None, locked=None):
    """Try smaller inward collars and retain the result with the fewest added edges."""
    threshold = integer(policy["gradient_limit"], 1, 254)
    budget = integer(policy["max_excess_permille"], 0, 1000)
    initial = measure_seam(before, after, mask, threshold, expected)
    best, selected, width = after, initial, 0
    selected_method = "initial"
    bounds = mask.getbbox()
    trials = []
    selected_eligible = eligible is None or eligible(after)["accepted"]
    def passes(score):
        return (score["excess_pairs"] * 1000 <= score["boundary_pairs"] * budget
                and score["inward_excess_pairs"] * 1000 <= score["inward_pairs"] * budget)

    def ranking(score):
        return (not passes(score), max(score["peak_added_gradient"], score["peak_inward_gradient"]),
                score["excess_pairs"] + score["inward_excess_pairs"])

    if bounds and (not passes(initial) or not selected_eligible):
        # Local filters only need a fixed exterior ring around the edit.
        left, top, right, bottom = bounds
        box = (max(0, left - 2), max(0, top - 2),
               min(mask.width, right + 2), min(mask.height, bottom + 2))
        original, composite, edit = (image.crop(box) for image in (before, after, mask))
        fixed_donor = locked.crop(box) if locked is not None else None
        if guide is not None:
            control = guide.crop(box)
            for iterations in (8, 32, 80):
                candidate = after.copy()
                candidate.paste(_gradient_patch(original, composite, control, edit, iterations), box)
                score = measure_seam(before, candidate, mask, threshold, expected)
                check = eligible(candidate) if eligible is not None else {"accepted": True}
                trials.append({"method": "gradient-domain", "iterations": iterations, "score": score,
                               "visual_guard": check})
                if check["accepted"] and (not selected_eligible or ranking(score) < ranking(selected)):
                    best, selected, selected_method = candidate, score, "gradient-domain"
                    selected_eligible = True
        bases = [("donor", composite)]
        if best is not after:
            bases.append(("seam-fit", best.crop(box)))
        for label, base in bases:
            projected = after.copy()
            projected.paste(_project_edge_gradients(original, base, edit, threshold, fixed_donor), box)
            score = measure_seam(before, projected, mask, threshold, expected)
            check = eligible(projected) if eligible is not None else {"accepted": True}
            trials.append({"method": "edge-projection", "input": label, "score": score, "visual_guard": check})
            if check["accepted"] and (not selected_eligible or ranking(score) < ranking(selected)):
                best, selected, selected_method = projected, score, "edge-projection"
                selected_eligible = True
        # Fit a correction field from the known pixels just outside the
        # patch. Relax it inward rather than blending the damaged core back.
        outside = ImageChops.invert(edit)
        radii = (2, 4, 6, 8, 12, 16, 24)
        inset = [edit]
        for _ in range(max(radii)):
            inset.append(inset[-1].filter(ImageFilter.MinFilter(3)))
        for radius in radii:
            collar = ImageChops.subtract(edit, inset[radius])
            relaxed = composite
            for _ in range(radius):
                neighborhood = Image.composite(original, relaxed, outside)
                softened = neighborhood.filter(ImageFilter.BoxBlur(1))
                relaxed = Image.composite(softened, relaxed, collar)

            # An alternative distance ramp avoids a hard transition at a
            # ragged contour. The visual guard rejects any reintroduced defect.
            alpha = Image.new("L", edit.size)
            for distance in range(1, radius + 1):
                inner = inset[distance]
                level = distance / radius
                weight = round(255 * level * level * (3 - 2 * level))
                alpha.paste(weight, mask=inner)
            feathered = Image.composite(composite, original, alpha)
            hybrid = Image.composite(relaxed, original, alpha)
            for method, patch in (("relax", relaxed), ("distance-feather", feathered),
                                      ("relaxed-feather", hybrid)):
                candidate = after.copy()
                candidate.paste(patch, box)
                score = measure_seam(before, candidate, mask, threshold, expected)
                check = eligible(candidate) if eligible is not None else {"accepted": True}
                trials.append({"method": method, "inward_collar_px": radius, "score": score,
                               "visual_guard": check})
                if check["accepted"] and (not selected_eligible or ranking(score) < ranking(selected)):
                    best, selected, width, selected_method = candidate, score, radius, method
                    selected_eligible = True
        if width and not passes(selected):
            projected = after.copy()
            projected.paste(_project_edge_gradients(original, best.crop(box), edit, threshold, fixed_donor), box)
            score = measure_seam(before, projected, mask, threshold, expected)
            check = eligible(projected) if eligible is not None else {"accepted": True}
            trials.append({"method": "edge-projection", "input": "selected-collar", "score": score,
                           "visual_guard": check})
            if check["accepted"] and (not selected_eligible or ranking(score) < ranking(selected)):
                best, selected, selected_method = projected, score, "edge-projection"
                selected_eligible = True
    return best, {"initial": initial, "final": selected, "inward_collar_px": width, "selected_method": selected_method, "visual_eligible": selected_eligible, "trials": trials,
                  "status": "pass" if passes(selected) else "fail"}

def rebase_layer(layer, layer_background, destination_background, foreground):
    """Transfer a registered layer while cancelling its background color.

    The matte preserves foreground color. At mixed pixels, transfer the signed
    difference from the source plate onto the destination plate. The caller
    still bounds writes with its authorized edit mask.
    """
    bands = []
    for source, plate, destination in zip(layer.split(), layer_background.split(),
                                          destination_background.split(), strict=True):
        # Pillow image math keeps the signed residual until the final conversion.
        rebased = ImageMath.lambda_eval(
            lambda p: p["convert"](p["destination"] + p["source"] - p["plate"], "L"),
            destination=destination, source=source, plate=plate,
        )
        bands.append(Image.composite(source, rebased, foreground))
    return Image.merge("RGB", bands)