"""Tell movies from episodes, using the folder and file name only."""
import os
import re

_SXE = re.compile(r"(?<![a-z0-9])s(\d{1,4})[ ._-]*e(\d{1,4})(?:(?:[ ._]*-?[ ._]*e|-)(\d{1,4})(?![0-9a-z]))?", re.I)
# The second number needs an "e" or a bare "-": in "S08E05 - 11 Chefs Compete" it belongs to the title.
_X = re.compile(r"(?<![a-z0-9])(\d{1,2})x(\d{2,3})(?![0-9])", re.I)
_ABS = re.compile(r"(?:\s-\s|[ _]#|\bepisode\s|\bep\.?\s?)(\d{1,4})(?:v\d)?(?=$|[\s._\[(-])", re.I)


def describe(path, root):
    """Columns kind, library, series, season, episode, episode_end and title for one file."""
    root = root.rstrip("/")
    stem = os.path.splitext(os.path.basename(path))[0]
    library = "Movies" if root == "/movies" else os.path.basename(root) or root
    out = dict(kind="movie", library=library, series=None, season=None, episode=None, episode_end=None, title=stem)
    m = re.match(r"(.+?\((?:19|20)\d\d\))(?=$|[ .\[{-])(?:.*?\{edition-([^}]+)\})?", stem)
    movie = m and m[1] + (f" - {m[2]}" if m[2] else "")
    if "movie" in library.lower() or "film" in library.lower():
        return dict(out, title=movie or stem)
    parts = os.path.relpath(path, root).split(os.sep)
    series = parts[0] if len(parts) > 1 else stem
    out.update(kind="episode", series=series)
    m = _SXE.search(stem) or _X.search(stem)
    if m:
        season, first = int(m[1]), int(m[2])
        last = int(m[3]) if m.re is _SXE and m[3] else None
        out.update(season=season, episode=first, episode_end=last if last and last > first else None)
        out["title"] = f"{series} S{season:02}E{first:02}" + (f"-E{last:02}" if out["episode_end"] else "")
        return out
    # The series name itself may hold numbers, so look only after it.
    rest = stem[len(series):] if stem.lower().startswith(series.lower()) else stem
    m = _ABS.search(rest)
    if m:
        out.update(episode=int(m[1]), title=f"{series} - {int(m[1])}")
    elif series != stem:
        out["title"] = stem if stem.lower().startswith(series.lower()) else f"{series}: {stem}"
    return out
