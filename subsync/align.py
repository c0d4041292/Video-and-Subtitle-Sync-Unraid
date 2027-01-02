"""Compare when people speak with when subtitles are on screen.

Sign rule everywhere: a positive offset means the subtitles appear LATE.
"""
import threading
from dataclasses import dataclass

import numpy as np

STEP = 512 / 16000            # seconds per frame, set by the speech detector
# Windows shrink for short episodes, so a jump at an ad break still shows.
CHUNK_S = 30.0
WINDOW_MIN_S, WINDOW_MAX_S, WINDOWS = 150.0, 180.0, 6
# Subtitles made for one frame rate and played at another.
_F = 24000 / 1001
RATIOS = sorted({1.0, 25 / _F, _F / 25, 24 / _F, _F / 24, 25 / 24, 24 / 25})
# Any other stretch, such as a frame rate fix applied twice. Slower, so only tried when nothing else fits.
STRETCHES = [1.0, *np.arange(0.88, 1.12, 0.002)]
JUMP_COST, SLOPE_COST = 5.0, 3.0
RELIABLE_Z = 4.5              # enough to measure an offset from
SUPPORT_Z = 2.0               # enough to agree with the neighbours
WHOLE_Z, WHOLE_MARGIN = 6.5, 1.7    # for the film as one piece; subtitles of other films reached 5.2 and 1.75, never both
# Live captions wander by a second or two around the right time, and fill the screen for minutes, which leaves little to compare.
LOOSE_S, LOOSE_Z, LOOSE_WINDOWS, LOOSE_SHARE = 2.0, 3.0, 6, 0.5      # subtitles of other videos reached a share of 0.28
CONTRAST = 0.04               # least speech with pauses, times lines with gaps, to compare; about 0.16 in an ordinary film
# Lines start at pauses in the speech. That still shows where subtitles hardly leave the screen. Of 5,000 wrong pairings none had
# more than 3 of 6 parts at the same offset, away from the edge of the search.
STARTS, STARTS_AGREE, STARTS_Z, STARTS_SURE, STARTS_LATE = 6, 4, 5.0, 8.0, 0.5     # without clear pauses, speech is strongest this long after a start
AWAY_S, BACK_S = 30.0, 2.0    # no cut moves subtitles this far and then back to where they were, so that is a chance match
PART_Z, HEARD_S = 5.5, 25.0          # a part disagrees with this score, or with this much speech and no match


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
    loose: bool = False       # the right subtitles, but each part is off by a different bit


def cue_signal(cues, n, ratio=1.0):
    sig = np.zeros(n, np.float32)
    for a, b in cues:
        i, j = int(round(a * ratio / STEP)), int(round(b * ratio / STEP))
        if i < n and j > 0:
            sig[max(i, 0):min(max(j, i + 1), n)] = 1
    return sig


def _highpass(x, seconds=60.0, heard=None):
    """Remove slow changes, so a quiet act or long music does not look like a match.

    heard marks the frames that were listened to; the rest become zero and do not affect the average."""
    k = int(seconds / STEP) | 1

    def total(y):
        pad = np.pad(y, k // 2, mode="reflect") if len(y) > k else np.pad(y, k // 2)
        c = np.cumsum(np.insert(pad.astype(np.float64), 0, 0))
        return c[k:] - c[:-k]
    if heard is None:
        return (x - total(x) / k).astype(np.float32)
    m = heard.astype(np.float32)
    return np.where(heard, x - total(x * m) / np.maximum(total(m), 1), 0).astype(np.float32)


def _windows(spans):
    """Group the parts that were listened to into overlapping windows: lists of (first, last) frame."""
    piece = int(CHUNK_S / STEP)
    chunks = [(i, min(i + piece, b)) for a, b in spans for i in range(a, b, piece)]
    chunks = [c for c in chunks if c[1] - c[0] > piece // 3]
    heard = sum(b - a for a, b in chunks) * STEP
    k = max(1, round(np.clip(heard / WINDOWS, WINDOW_MIN_S, WINDOW_MAX_S) / CHUNK_S))
    if len(chunks) <= k * 1.5:
        return chunks, [(0, len(chunks))]
    hop = max(1, k // 2)
    groups = [(i, i + k) for i in range(0, len(chunks) - k + 1, hop)]
    if groups[-1][1] < len(chunks):
        groups.append((len(chunks) - k, len(chunks)))
    return chunks, groups


_last = threading.local()


def _speech_pieces(speech, chunks, size):
    """The same speech is compared with many versions of the subtitles, so its half of the work is kept."""
    if getattr(_last, "speech", None) is not speech:
        _last.value = np.array([np.conj(np.fft.rfft(speech[s:e], size)) for s, e in chunks]).astype(np.complex64)
        _last.speech = speech
    return _last.value


def _curves(speech, cue, max_lag, plan):
    """z-score of the match at every lag, for each window."""
    chunks, groups = plan
    size = 1 << int(np.ceil(np.log2(max(b - a for a, b in chunks) + 2 * max_lag)))
    padded = np.pad(cue, (max_lag, max_lag))
    pieces = np.array([np.fft.rfft(padded[s:e + 2 * max_lag], size) for s, e in chunks]).astype(np.complex64)
    pieces *= _speech_pieces(speech, chunks, size)
    curves, spreads, centres = [], [], []
    for i, j in groups:
        r = np.fft.irfft(pieces[i:j].sum(0), size)[:2 * max_lag + 1]
        # 1.4826 * MAD: spread of the background, not of the peak itself
        med = np.median(r)
        curves.append(r - med)
        spreads.append(1.4826 * np.median(np.abs(r - med)))
        w = np.array([e - s for s, e in chunks[i:j]])
        centres.append(float(np.average([(s + e) / 2 for s, e in chunks[i:j]], weights=w)) * STEP)
    # A window with hardly any lines has a tiny spread; do not let that inflate its score. In a film with little dialogue
    # most windows are like that, so the busy ones set the measure.
    floor = max(0.5 * float(np.sqrt(np.mean(np.square(spreads)))), 1e-6)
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


def _score(sp, cues, n, ratio, max_lag, plan):
    z, centres = _curves(sp, _highpass(cue_signal(cues, n, ratio)), max_lag, plan)
    path, score = _best_path(z)
    return score, path, z, centres


def quick_spans(duration, last_line=None):
    """Which parts a quick check listens to: a minute in every five, and most of the last minutes with dialogue.

    An offset that changes partway stays changed, so the end says the most about the rest."""
    end = min(last_line or 0.92 * duration, 0.97 * duration)
    parts = [(t, min(t + 60.0, duration)) for t in np.arange(120.0, duration - 20, 300.0)]
    parts.append((end - min(420.0, 0.15 * duration), end))
    out = []
    for a, b in sorted(parts):
        if out and a <= out[-1][1] + 30:
            out[-1] = (out[-1][0], max(b, out[-1][1]))
        else:
            out.append((float(a), float(b)))
    return out


def _search(sp, cues, n, max_lag, plan, ratios=RATIOS, step=lambda: None):
    """Best (ratio, score details). Another speed must be clearly better before it beats "same speed"."""
    best = None
    for r in ratios:
        got = _score(sp, cues, n, r, max_lag, plan)
        step()
        rank = got[0] - (0 if r == 1 else 1.0)
        if best is None or rank > best[0]:
            best = (rank, r, got)
    return best[1], best[2]


def align(speech, cues, max_offset_s=120.0, bias_s=0.0, spans=None, tell=None):
    """speech: speech probability per STEP. cues: [(start, end)] in seconds. spans: the parts that were listened to,
    if not all; an unsure answer is then left for a full check instead of being searched further. tell, if given, is called
    with the fraction of the work that is done. The wider search takes about ten times as long as the first."""
    first = 1.0 if spans is not None else 0.1
    r = _align(speech, cues, max_offset_s, bias_s, RATIOS, spans, tell and (lambda x: tell(first * x)))
    if (r.confidence < 0.2 or r.gap) and spans is None and (whole := _whole(speech, cues, max_offset_s, bias_s)):
        return whole
    if (r.confidence < 0.2 or r.gap) and spans is None and (starts := _starts(speech, cues, max_offset_s, bias_s)):
        if r.confidence < 0.2 or not starts.gap:
            return starts
    if r.confidence < 0.2 and spans is None and (loose := _loose(speech, cues, max_offset_s, bias_s)):
        return loose
    if r.confidence < 0.2 and spans is None:
        wide = _align(speech, cues, max_offset_s, bias_s, STRETCHES, spans, tell and (lambda x: tell(first + (1 - first) * x)))
        if wide.confidence >= 0.4:                # a wider search needs a clearer answer
            return wide
    return r


def _contrast(sp, cue, plan):
    """How much there is to compare in each window: little where people talk without a pause or lines follow without a gap."""
    chunks, groups = plan
    spans = [slice(chunks[i][0], chunks[j - 1][1]) for i, j in groups]
    return np.array([sp[s].std() * cue[s].std() for s in spans])


def _loose(speech, cues, max_offset_s, bias_s):
    """For live captions: the parts that can be compared each fit best near one same offset, all through the video. Or None."""
    speech = np.asarray(speech, np.float32)
    n, max_lag, plan = len(speech), int(max_offset_s / STEP), _windows([(0, len(speech))])
    sp, cue = _highpass(speech), _highpass(cue_signal(cues, n))
    z, centres = _curves(sp, cue, max_lag, plan)
    use = (z.max(1) >= LOOSE_Z) & (_contrast(sp, cue, plan) >= CONTRAST)
    offs = (z[use].argmax(1) - max_lag) * STEP - bias_s
    if len(offs) < LOOSE_WINDOWS:
        return None

    def agreeing(among):
        return max((np.abs(among - o) <= LOOSE_S for o in among), key=np.sum, default=np.zeros(0, bool))
    fits = agreeing(offs)
    if fits.sum() < LOOSE_WINDOWS or fits.mean() < LOOSE_SHARE or not all(part.any() for part in np.array_split(fits, 3)):
        return None
    if agreeing(offs[~fits]).sum() > max(2, 0.25 * fits.sum()):
        return None                               # another offset holds for a good part of it, so it jumps
    offset = float(np.median(offs[fits]))
    run = longest = 0
    for fit in fits:
        run = 0 if fit else run + 1
        longest = max(longest, run)
    gap = longest > max(2, 0.1 * len(fits))
    if gap and abs(offset) > LOOSE_S / 2:
        return None
    points = [(float(t), float(o), float(q)) for t, o, q in zip(centres[use], offs, z[use].max(1))]
    return Result(offset, 0.0, offset, 0.3, "steady", points, gap=gap, loose=True)


def _smooth(x, width):
    w = np.hanning(width + 2)[1:-1]
    return np.convolve(x, w / w.sum(), "same")


def _peak(r):
    """Where a curve is highest, and by how much it stands out."""
    r = r - np.median(r)
    k = int(r.argmax())
    return k, float(r[k] / max(1.4826 * np.median(np.abs(r)), 1e-9))


def _starts(speech, cues, max_offset_s, bias_s):
    """Compare where lines start with where people pause, for subtitles that follow each other without a gap. One offset that
    most parts of the video find by themselves, or None."""
    speech = np.asarray(speech, np.float32)
    n, max_lag, slow = len(speech), int(max_offset_s / STEP), int(8 / STEP) | 1
    at = np.zeros(n)
    at[[i for a, _ in cues if 0 <= (i := int(a / STEP)) < n]] = 1
    at = _smooth(at, 9)
    at, sp = at - _smooth(at, slow), speech - _smooth(speech, slow)
    edges = np.linspace(0, n, STARTS + 1).astype(int)
    size = 1 << int(np.ceil(np.log2(np.diff(edges).max() + 2 * max_lag)))
    curves = []
    for a, b in zip(edges, edges[1:]):
        r = np.fft.irfft(np.conj(np.fft.rfft(sp[a:b], size)) * np.fft.rfft(at[a:b], size), size)
        curves.append(np.r_[r[-max_lag:], r[:max_lag + 1]])
    found = None
    for sign, late in ((-1, 0.0), (1, STARTS_LATE)):      # pauses first: they say it more exactly
        best, z = _peak(sign * sum(curves))
        tops, sure = np.array([_peak(sign * c) for c in curves]).T
        fits = np.abs(tops - best) * STEP <= 1
        other = tops[~fits]
        offset = (best - max_lag) * STEP + late - bias_s
        need = 2 if abs(offset) <= LOOSE_S else STARTS_AGREE     # in place already: a match there is rarely chance
        if z < STARTS_Z or fits.sum() < need or abs(best - max_lag) > 0.95 * max_lag or \
                any(abs(x - y) * STEP <= 1 for i, x in enumerate(other) for y in other[:i]):
            continue
        few = bool(fits.sum() < STARTS_AGREE)
        gap = few or any(not x and not y for x, y in zip(fits, fits[1:])) or bool((sure[~fits] >= STARTS_SURE).any())
        if found is None or fits.sum() > found[0]:
            found = fits.sum(), Result(offset, 0.0, offset, 0.4, "steady", [(n * STEP / 2, offset, z)], gap=gap, loose=few or sign > 0)
    return found and found[1]


def _whole(speech, cues, max_offset_s, bias_s):
    """For films with little dialogue, where no single window holds enough: one offset for the whole film, or None.

    Every part in which people are heard has to go along with it, so that a jump is not averaged away."""
    speech = np.asarray(speech, np.float32)
    n, max_lag = len(speech), int(max_offset_s / STEP)
    chunks, _ = _windows([(0, n)])
    ends = [e for _, e in chunks]
    starts = [a / STEP for a, _ in cues]
    cuts = [[np.quantile(starts, q) for q in (1 / 4, 1 / 2, 3 / 4)], [q * n for q in (1 / 4, 1 / 2, 3 / 4)]]
    groups = [(0, len(chunks))]
    for cut in cuts:                              # quarters of the lines, then quarters of the time
        edges = [0, *(min(int(np.searchsorted(ends, c)) + 1, len(chunks)) for c in cut), len(chunks)]   # lines can go on after the end
        groups += [(a, b) for a, b in zip(edges, edges[1:]) if b > a]
    z, centres = _curves(_highpass(speech), _highpass(cue_signal(cues, n)), max_lag, (chunks, groups))
    whole, best = z[0], int(z[0].argmax())
    far, near = int(3 / STEP), int(0.5 / STEP)
    rest = np.concatenate([whole[:max(0, best - far)], whole[best + far:]])
    if whole[best] < WHOLE_Z or whole[best] < WHOLE_MARGIN * rest.max():
        return None
    agree = 0
    for part, (a, b) in zip(z[1:], groups[1:]):
        here, top = part[max(0, best - near):best + near + 1].max(), part.max()
        heard = float((speech[chunks[a][0]:chunks[b - 1][1]] > 0.5).sum()) * STEP
        if here >= 0.8 * top and here >= RELIABLE_Z:
            agree += 1
        elif top >= PART_Z or heard > HEARD_S:    # it fits better elsewhere, or there is speech that does not fit
            return None
    if agree < 3:
        return None
    offset = (best - max_lag) * STEP - bias_s
    return Result(offset, 0.0, offset, 0.4, "steady", [(float(centres[0]), offset, float(whole[best]))])


def _align(speech, cues, max_offset_s, bias_s, ratios, spans=None, tell=None):
    n = len(speech)
    duration = n * STEP
    max_lag = int(max_offset_s / STEP)
    heard = None
    if spans is not None:
        spans = [(int(a / STEP), min(int(b / STEP), n)) for a, b in spans]
        heard = np.zeros(n, bool)
        for a, b in spans:
            heard[a:b] = True
    plan = _windows(spans or [(0, n)])
    sp = _highpass(np.asarray(speech, np.float32), heard=heard)
    shifts = (1 / 3, 1 / 2, 2 / 3) if ratios is RATIOS else (1 / 2,)
    done, total = 0, len(ratios) * (2 + len(shifts))

    def step():
        nonlocal done
        done += 1
        if tell:
            tell(done / total)
    ratio, (score, path, z, centres) = _search(sp, cues, n, max_lag, plan, ratios, step)

    # The same search on subtitles that cannot match shows what chance looks like.
    end = max(b for _, b in cues)
    decoys = [[(end - b, end - a) for a, b in cues]]
    for f in shifts:
        decoys.append([((a + f * duration) % duration, (a + f * duration) % duration + b - a) for a, b in cues])
    chance = max(_search(sp, d, n, max_lag, plan, ratios, step)[1][0] for d in decoys)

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

    if (away := _chance_matches(offs, good)) is not None:
        good &= ~away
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
    level = o - slope * t if ratio != 1 else o
    if np.sum(np.abs(resid) > 0.4) >= 2 and (step := _step(level)):
        kind = "jump"
        worst = float(o[np.abs(o).argmax()])
        drift = float(np.median(o[-2:]) - np.median(o[:2]))
        ks = [int(k) + 1 for k in np.flatnonzero(np.abs(np.diff(level)) > 0.4)] or [step]   # or spread over some windows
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


def _chance_matches(offs, good):
    """Windows that fit somewhere far off while all around them fits at one offset, or None. Three in a row that agree with
    each other are no accident, and are left in."""
    away = good & (np.abs(offs - np.median(offs[good])) > AWAY_S)
    near = np.flatnonzero(good & ~away)
    if not away.any() or away.sum() >= 0.25 * good.sum() or len(near) < 4:
        return None
    first, last = np.flatnonzero(away)[[0, -1]]
    if near[1] > first or near[-2] < last or abs(np.median(offs[near[:2]]) - np.median(offs[near[-2:]])) > BACK_S:
        return None
    if any(away[i:i + 3].all() and np.ptp(offs[i:i + 3]) < 1 for i in range(len(offs) - 2)):
        return None
    return away


def _step(o):
    """Where a change of more than 0.4 s starts that at least two windows on each side agree on, or None."""
    for k in range(2, len(o) - 1):
        a, b = o[k - 2:k], o[k:k + 2]
        if np.ptp(a) < 0.3 and np.ptp(b) < 0.3 and abs(a.mean() - b.mean()) > 0.4:
            return k
    for k in range(2, len(o) - 2):          # one mixed window sits on the cut
        a, b = o[k - 2:k], o[k + 1:k + 3]
        if np.ptp(a) < 0.3 and np.ptp(b) < 0.3 and abs(a.mean() - b.mean()) > 0.4:
            return k
    return None
