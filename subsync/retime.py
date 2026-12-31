"""Shift, stretch or cut the times of an .srt file so that its lines fall on the speech."""
import numpy as np

from . import config, media
from .align import RELIABLE_Z, STEP, align

PASSES = 3                    # each pass measures again and corrects what is left


def retime(speech, path):
    """The text of the subtitle file with corrected times, or None if there is nothing reliable to go by.

    The caller has to judge the result; this only makes the best attempt."""
    text = before = media.load_text(path)
    changed = False
    for _ in range(PASSES):
        cues = media.srt_cues(text)
        if len(cues) < config.MIN_CUES:
            return None
        parts = plan(speech, cues)
        if parts is None:
            break
        if all(abs(slope) * len(speech) * STEP < 0.1 and abs(late) < 0.05 for _, slope, late in parts):
            break
        text, changed = media.map_srt(text, mapping(parts)), True
    return media.tidy_srt(text, before) if changed else None


def plan(speech, cues):
    """[(from this subtitle time, slope, seconds late at 0)]: lateness is slope * time + seconds."""
    r = align(speech, cues, config.MAX_OFFSET_S)
    if r.confidence < 0.2:
        return None
    if r.kind != "jump":
        slope = r.drift_s / (len(speech) * STEP) if r.kind == "drift" else 0.0
        return [(float("-inf"), slope, r.offset_s - (r.drift_s / 2 if r.kind == "drift" else 0.0))]

    t, o = np.array([(t, o) for t, o, z in r.points if z >= RELIABLE_Z]).T
    slope = float(np.median(np.diff(o) / np.diff(t)))        # a few jumps do not change the median
    if abs(slope) * len(speech) * STEP < 0.3:
        slope = 0.0
    flat = o - slope * t
    edges = [0, *(np.flatnonzero(np.abs(np.diff(flat)) > 0.4) + 1), len(flat)]
    # A single window in the middle sits on a cut and measures neither side.
    runs = [(a, b) for a, b in zip(edges, edges[1:]) if b - a > 1 or a == 0 or b == len(flat)]
    levels = [(float(np.median(flat[a:b])), t[a], t[b - 1]) for a, b in runs]
    parts = [(float("-inf"), slope, levels[0][0])]
    width = float(np.median(np.diff(t))) * 1.5
    for (before, _, last), (after, first, _) in zip(levels, levels[1:]):
        if abs(after - before) > 0.2:
            parts.append((_cut(speech, cues, slope, before, after, last - width, first + width), slope, after))
    return parts


def _cut(speech, cues, slope, before, after, start, end):
    """The line from which the second timing fits the speech better than the first."""
    total = np.concatenate([[0], np.cumsum(np.asarray(speech, np.float64) - float(np.mean(speech)))])

    def fit(late):
        times = (np.array(cues) - late) / (1 + slope)
        i = np.clip((times / STEP).round().astype(int), 0, len(speech))
        return total[i[:, 1]] - total[i[:, 0]]
    a, b = fit(before), fit(after)
    middle = (np.array(cues)[:, 0] - (before + after) / 2) / (1 + slope)
    near = np.flatnonzero((middle >= start) & (middle <= end))
    if not len(near):
        return float((start + end) / 2 * (1 + slope) + before)
    # Lines before the cut count with the first timing, the rest with the second. Lines that end up out of order cost.
    line = 0.5 * float(np.median(np.maximum(a, b)))
    starts = np.array(cues)[:, 0] / (1 + slope)
    first, second = starts - before / (1 + slope), starts - after / (1 + slope)

    def score(k):
        mixed = np.sum(first[:k] > second[k]) if k < len(cues) else 0
        return a[near[0]:k].sum() + b[k:near[-1] + 1].sum() - line * min(mixed, len(cues) - k)
    scores = [score(k) for k in range(near[0], near[-1] + 2)]
    k = near[0] + int(np.argmax(scores))
    return cues[k][0] - 0.001 if k < len(cues) else float("inf")


def mapping(parts):
    def move(start, end):
        _, slope, late = [p for p in parts if p[0] <= start][-1]
        return max(0.0, (start - late) / (1 + slope)), max(0.0, (end - late) / (1 + slope))
    return move
