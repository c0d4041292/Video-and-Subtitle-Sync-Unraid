"""Compare when people speak with when subtitles are on screen.

Sign rule everywhere: a positive offset means the subtitles appear LATE.
"""
from dataclasses import dataclass

import numpy as np

STEP = 512 / 16000            # seconds per frame, set by the speech detector
# Windows shrink for short episodes, so a jump at an ad break still shows.
WINDOW_MIN_S, WINDOW_MAX_S, WINDOWS = 150.0, 480.0, 6
# Subtitles made for one frame rate and played at another.
_F = 24000 / 1001
RATIOS = sorted({1.0, 25 / _F, _F / 25, 24 / _F, _F / 24, 25 / 24, 24 / 25})
# Any other stretch, such as a frame rate fix applied twice. Slower, so only tried when nothing else fits.
STRETCHES = [1.0, *np.arange(0.88, 1.12, 0.002)]
JUMP_COST, SLOPE_COST = 5.0, 3.0
RELIABLE_Z = 4.5              # enough to measure an offset from
SUPPORT_Z = 2.0               # enough to agree with the neighbours


@dataclass
class Result:
    offset_s: float
    drift_s: float
    max_offset_s: float
    confidence: float
    kind: str                 # 'steady' | 'drift' | 'jump'
    points: list              # (time, offset, z) per window
    jump_at_s: float | None = None     # the first one
    before_s: float = 0.0     # typical offset before the first jump and after the last
    after_s: float = 0.0
    jumps: int = 0
    gap: bool = False         # a long stretch with lines in it did not match


def cue_signal(cues, n, ratio=1.0):
    sig = np.zeros(n, np.float32)
    for a, b in cues:
        i, j = int(round(a * ratio / STEP)), int(round(b * ratio / STEP))
        if i < n and j > 0:
            sig[max(i, 0):min(max(j, i + 1), n)] = 1
    return sig


def _highpass(x, seconds=60.0):
    """Remove slow changes, so a quiet act or long music does not look like a match."""
    k = int(seconds / STEP) | 1
    pad = np.pad(x, k // 2, mode="reflect") if len(x) > k else np.pad(x, k // 2)
    c = np.cumsum(np.insert(pad.astype(np.float64), 0, 0))
    return (x - (c[k:] - c[:-k]) / k).astype(np.float32)


def _curves(speech, cue, max_lag):
    """z-score of the match at every lag, for each window."""
    n = len(speech)
    w = int(np.clip(n * STEP / WINDOWS, WINDOW_MIN_S, WINDOW_MAX_S) / STEP)
    hop = w // 2
    if n <= w * 1.5:
        starts, w = [0], n
    else:
        starts = list(range(0, n - w + 1, hop))
        if n - w - starts[-1] > hop // 4:
            starts.append(n - w)
    size = 1 << int(np.ceil(np.log2(w + 2 * max_lag)))
    padded = np.pad(cue, (max_lag, max_lag))
    curves, spreads, centres = [], [], []
    for s in starts:
        a, b = speech[s:s + w], padded[s:s + w + 2 * max_lag]
        r = np.fft.irfft(np.conj(np.fft.rfft(a, size)) * np.fft.rfft(b, size), size)[:2 * max_lag + 1]
        # 1.4826 * MAD: spread of the background, not of the peak itself
        med = np.median(r)
        spread = 1.4826 * np.median(np.abs(r - med))
        curves.append(r - med)
        spreads.append(spread)
        centres.append((s + w / 2) * STEP)
    # A window with hardly any lines has a tiny spread; do not let that inflate its score.
    floor = max(0.5 * float(np.median(spreads)), 1e-6)
    return np.array([c / max(s, floor) for c, s in zip(curves, spreads)]), np.array(centres)


def _best_path(z):
    """Most likely lag per window; staying put is free, moving costs."""
    a, n = SLOPE_COST * STEP, z.shape[1]
    idx = np.arange(n)
    dp = [z[0]]
    for row in z[1:]:
        p = dp[-1]
        left = np.maximum.accumulate(p + a * idx) - a * idx
        right = np.maximum.accumulate((p - a * idx)[::-1])[::-1] + a * idx
        dp.append(row + np.maximum(np.maximum(left, right), p.max() - JUMP_COST))
    path = [int(dp[-1].argmax())]
    for p in dp[-2::-1]:
        path.append(int((p - np.minimum(a * np.abs(idx - path[-1]), JUMP_COST)).argmax()))
    return np.array(path[::-1]), float(dp[-1].max()) / np.sqrt(len(z))


def _score(sp, cues, n, ratio, max_lag):
    z, centres = _curves(sp, _highpass(cue_signal(cues, n, ratio)), max_lag)
    path, score = _best_path(z)
    return score, path, z, centres


def _search(sp, cues, n, max_lag, ratios=RATIOS):
    """Best (ratio, score details). Another speed must be clearly better before it beats "same speed"."""
    best = None
    for r in ratios:
        got = _score(sp, cues, n, r, max_lag)
        rank = got[0] - (0 if r == 1 else 1.0)
        if best is None or rank > best[0]:
            best = (rank, r, got)
    return best[1], best[2]


def align(speech, cues, max_offset_s=120.0, bias_s=0.0):
    r = _align(speech, cues, max_offset_s, bias_s, RATIOS)
    if r.confidence < 0.2:
        wide = _align(speech, cues, max_offset_s, bias_s, STRETCHES)
        if wide.confidence >= 0.4:                # a wider search needs a clearer answer
            return wide
    return r


def _align(speech, cues, max_offset_s, bias_s, ratios):
    """speech: speech probability per STEP. cues: [(start, end)] in seconds."""
    n = len(speech)
    duration = n * STEP
    max_lag = int(max_offset_s / STEP)
    sp = _highpass(np.asarray(speech, np.float32))
    ratio, (score, path, z, centres) = _search(sp, cues, n, max_lag, ratios)

    # The same search on subtitles that cannot match shows what chance looks like.
    end = max(b for _, b in cues)
    decoys = [[(end - b, end - a) for a, b in cues]]
    for f in (1 / 3, 1 / 2, 2 / 3) if ratios is RATIOS else (1 / 2,):
        decoys.append([((a + f * duration) % duration, (a + f * duration) % duration + b - a) for a, b in cues])
    chance = max(_search(sp, d, n, max_lag, ratios)[1][0] for d in decoys)

    zs = z[np.arange(len(path)), path]
    lags = (path - max_lag) * STEP
    offs = (centres + lags) / ratio - centres - bias_s
    good = zs >= RELIABLE_Z
    share = good.mean()
    confidence = float(np.clip((score / max(chance, 1e-6) - 1.0) / 1.5, 0, 1) * np.clip(share / 0.5, 0, 1))
    points = [(float(t), float(o), float(q)) for t, o, q in zip(centres, offs, zs)]
    starts = np.array([a * ratio for a, _ in cues]) - bias_s
    half = np.gradient(centres).max() if len(centres) > 1 else duration / 2
    run = longest = 0
    # Hard-to-hear stretches score lower, but a match at the same offset as the rest still counts as support.
    for t, lag, ok in zip(centres, lags, zs >= SUPPORT_Z):
        busy = np.sum(np.abs(starts - lag - t) < half) >= 8
        run = 0 if ok else run + busy         # quiet stretches neither count nor reset
        longest = max(longest, run)
    gap = longest >= max(2, 0.2 * len(centres))
    if not good.any():
        return Result(float(np.median(offs)), 0.0, float(np.median(offs)), 0.0, "steady", points, gap=gap)

    t, o = centres[good], offs[good]
    typical = float(np.median(o))
    if len(t) < 3:
        slope = 1 / ratio - 1
        icpt = float(np.median(o - slope * t))
    else:
        i, j = np.triu_indices(len(t), 1)
        slope = float(np.median((o[j] - o[i]) / (t[j] - t[i])))
        icpt = float(np.median(o - slope * t))
    drift = slope * duration
    resid = o - (slope * t + icpt)

    kind, worst = "steady", typical
    at, before, after, jumps = None, 0.0, 0.0, 0
    # Steady steps: neighbours agree with each other but not with one straight line.
    flat = np.abs(o - typical)
    if np.sum(np.abs(resid) > 0.4) >= 2 and _has_step(o - slope * t if ratio != 1 else o):
        kind = "jump"
        worst = float(o[np.abs(o).argmax()])
        drift = float(np.median(o[-2:]) - np.median(o[:2]))
        ks = [int(k) + 1 for k in np.flatnonzero(np.abs(np.diff(o)) > 0.4)]
        ks = [k for i, k in enumerate(ks) if i == 0 or k - ks[i - 1] > 1]       # one mixed window is not a change
        at, jumps = float((t[ks[0] - 1] + t[ks[0]]) / 2), len(ks)
        before, after = float(np.median(o[:ks[0]])), float(np.median(o[ks[-1]:]))
    elif abs(drift) >= 0.3 and np.median(np.abs(resid)) < 0.5 * max(np.median(flat), 0.05):
        kind = "drift"
        ends = (icpt, icpt + drift)
        worst = max(ends, key=abs)
        typical = icpt + drift / 2
    else:
        drift = 0.0 if abs(drift) < 0.3 else drift
    if abs(worst) > max_offset_s + (abs(1 / ratio - 1) + 0.01) * duration:
        confidence = 0.0                      # beyond anything that was searched for
    return Result(typical, float(drift), float(worst), confidence, kind, points, at, before, after, jumps, gap)


def _has_step(o):
    """A change of more than 0.4 s that at least two windows on each side agree on."""
    for k in range(2, len(o) - 1):
        a, b = o[k - 2:k], o[k:k + 2]
        if np.ptp(a) < 0.3 and np.ptp(b) < 0.3 and abs(a.mean() - b.mean()) > 0.4:
            return True
    for k in range(2, len(o) - 2):          # one mixed window sits on the cut
        a, b = o[k - 2:k], o[k + 1:k + 3]
        if np.ptp(a) < 0.3 and np.ptp(b) < 0.3 and abs(a.mean() - b.mean()) > 0.4:
            return True
    return False
