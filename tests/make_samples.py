"""Build a fake movie: synthetic voices over noise and music, plus true line times."""
import random
import subprocess
import tempfile
import wave
from concurrent.futures import ThreadPoolExecutor

import numpy as np

SR = 16000
WORDS = ("the a we they never always house river gun money train doctor mother run wait look listen please maybe "
         "tonight tomorrow because before after nobody somebody leave stay happened believe remember forget door "
         "window captain ship water fire what why where who how can will should could would not here there again").split()


def voices(rng, count=240):
    def one(job):
        text, voice, speed, pitch = job
        with tempfile.NamedTemporaryFile(suffix=".wav") as f:
            subprocess.run(["espeak-ng", "-v", voice, "-s", str(speed), "-p", str(pitch), "-w", f.name, text], check=True)
            with wave.open(f.name) as w:
                x = np.frombuffer(w.readframes(w.getnframes()), np.int16).astype(np.float32) / 32768
                sr = w.getframerate()
        x = np.interp(np.arange(0, len(x), sr / SR), np.arange(len(x)), x).astype(np.float32)
        loud = np.flatnonzero(np.abs(x) > 0.01)
        return x[loud[0]:loud[-1]]
    jobs = [(" ".join(rng.choices(WORDS, k=rng.randint(2, 12))),
             rng.choice(["en-us", "en-gb", "en-us+f3", "en-gb+m3", "en-us+f2", "de", "es"]),
             rng.randint(140, 200), rng.randint(25, 75)) for _ in range(count)]
    with ThreadPoolExecutor(4) as ex:
        return list(ex.map(one, jobs))


def movie(seed, minutes, noise=0.03):
    """Returns audio and the true (start, end) of every spoken line."""
    rng, nr = random.Random(seed), np.random.default_rng(seed)
    bank, n = voices(rng), int(minutes * 60 * SR)
    audio, lines, t = np.zeros(n, np.float32), [], 45.0
    while True:
        for _ in range(rng.randint(5, 40)):                    # one conversation
            v = rng.choice(bank)
            i = int(t * SR)
            if i + len(v) >= n - SR * 60:
                break
            audio[i:i + len(v)] += v * rng.uniform(0.3, 0.9)
            lines.append((t, t + len(v) / SR))
            t += len(v) / SR + rng.choice([0.15, 0.3, 0.6, 1.2, 3.0])
        else:
            t += rng.uniform(5, 90)                            # action or music
            continue
        break
    k = np.arange(n) / SR
    beat = (0.5 + 0.5 * np.sign(np.sin(2 * np.pi * 1.9 * k))) * np.sin(2 * np.pi * 220 * k)
    swell = np.interp(k, np.arange(0, minutes * 60 + 20, 20), nr.uniform(0, 1, int(minutes * 3) + 1))
    audio += noise * swell * (nr.standard_normal(n) + beat).astype(np.float32)
    return np.clip(audio, -1, 1), lines


def subtitles(lines, seed=0, offset=0.0, speed=1.0, cuts=()):
    """Imperfect human-style subtitles, then shifted. offset > 0 = late. cuts: [(from time, extra offset)]"""
    rng, out = random.Random(seed), []
    for a, b in lines:
        if rng.random() < 0.12:
            continue                                           # line left out
        a2, b2 = a + rng.gauss(0, 0.12), max(b, a + 0.8) + rng.uniform(0, 0.9)
        d = offset + sum(x for when, x in cuts if a >= when)
        out.append((max(0, a2 * speed + d), max(0.1, b2 * speed + d)))
    return out


def srt(cues):
    def f(s):
        ms = int(round(s * 1000))
        return f"{ms//3600000:02}:{ms//60000%60:02}:{ms//1000%60:02},{ms%1000:03}"
    return "".join(f"{i}\n{f(a)} --> {f(b)}\nDo you know what this is, number {i}\n\n" for i, (a, b) in enumerate(cues, 1))
