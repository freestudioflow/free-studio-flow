"""Sample a stance-to-stance foot trajectory in a straight walk."""

from math import pi, sin, tau


def approach_heading(previous, desired, elapsed_frames, *, radians_per_frame=pi / 22):
    """Rate-limit the shortest turn using the authored blocking frame clock."""
    difference = (desired - previous + pi) % tau - pi
    maximum = elapsed_frames * radians_per_frame
    return previous + max(-maximum, min(maximum, difference))


def stance_step(progress, cycles, foot, travel_m, lift_m):
    """Return local longitudinal offset and lift for alternating biped steps.

    Progress follows the root along the authored path. A supporting foot stays
    at its previous world-space landing. The first and last poses are neutral.
    """
    intervals = cycles * 2
    clock = min(1., max(0., progress)) * intervals
    last = intervals - 2 + foot
    swing = min(int(clock - foot) // 2 * 2 + foot, last)
    if clock < foot:
        return -progress * travel_m, 0., 1.
    before = 0. if swing == foot else (swing - .5) / intervals
    after = 1. if swing == last else (swing + 1.5) / intervals
    phase = min(1., clock - swing)
    ease = phase * phase * (3 - 2 * phase)
    position = before + (after - before) * ease
    initial_weight = 1. - ease if swing == foot else 0.
    return (position - progress) * travel_m, lift_m * sin(pi * phase) ** 2, initial_weight
