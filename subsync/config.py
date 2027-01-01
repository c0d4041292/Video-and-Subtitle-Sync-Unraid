"""Settings: environment variables, and what was chosen on the settings page."""
import json
import os


def _num(name, default, kind=float):
    raw = os.environ.get(name, "").strip()
    try:
        return kind(raw) if raw else default
    except ValueError:
        raise SystemExit(f"Setting {name} must be a number, got {raw!r}")


MEDIA_PATHS = [p for p in os.environ.get("MEDIA_PATHS", "/movies:/tv/TVShows:/tv/Anime").split(":") if p]
CONFIG_DIR = os.environ.get("CONFIG_DIR", "/config")
SKIP_LIBRARIES = {x.strip().lower() for x in os.environ.get("SKIP_LIBRARIES", "").split(",") if x.strip()}
MAX_WORKERS = 4                                        # each one takes memory and keeps a disk busy
WORKERS = min(MAX_WORKERS, max(1, _num("WORKERS", 1, int)))   # videos checked at once, unless the settings page says
THRESHOLD_S = _num("THRESHOLD_SECONDS", 0.6)           # larger than this needs attention
MAX_OFFSET_S = _num("MAX_OFFSET_SECONDS", 120.0)       # how far to search
SCAN_INTERVAL_H = _num("SCAN_INTERVAL_HOURS", 24.0)    # 0 = scan once, then stay idle
AUTO_SEARCHES = max(0, _num("AUTO_SEARCHES", 0, int))   # 0 = search only by button; else 3 downloads a day for each. The settings page wins
SETTLE_S = 600                                         # leave files alone until 10 min old
MIN_CUES = 30
MODEL = os.environ.get("VAD_MODEL", os.path.join(os.path.dirname(__file__), "silero_vad_16k_sequence.onnx"))


def setting(name):
    """What was chosen on the settings page, or None. Read each time, so a change needs no restart."""
    try:
        with open(os.path.join(CONFIG_DIR, "settings.json"), encoding="utf-8") as f:
            return json.load(f)[name]
    except (OSError, ValueError, KeyError, TypeError):
        return None
