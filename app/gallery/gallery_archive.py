"""Read-only listing and metadata for the gallery. The caller authorizes camera access."""

import calendar
import gzip
import json
import os
import re
import threading
import time
from datetime import datetime, timedelta

import zorcam_config

TIMELAPSE_PERIODS = ("hour", "today")
TIMELAPSE_SECONDS = {"hour": 3600}
TIMELAPSE_CACHE_SECONDS = 20
TIMELAPSE_CACHE_ENTRIES = 6
TIMELAPSE_DAYS_MAX = 400
_DAY_RE = re.compile(r"\d{4}-\d\d-\d\d")


def _period_cutoff(period, now):
    if period == "today":
        since = now.replace(hour=0, minute=0, second=0, microsecond=0)
    else:
        since = now - timedelta(seconds=TIMELAPSE_SECONDS[period])
    return since.strftime("%Y%m%d_%H%M%S")


def cam_dirs(cam_id):
    """Return the camera directories for still frames and clips."""
    return cam_id, cam_id + "_videos"


def parse_timelapse_day(text):
    """Read an ISO calendar date, or return None for an invalid value."""
    if not _DAY_RE.fullmatch(text or ""):
        return None
    try:
        return datetime.strptime(text, "%Y-%m-%d").date()
    except ValueError:
        return None


def accepts_gzip(header):
    """Check for gzip support and honor an explicit quality of zero."""
    for part in (header or "").split(","):
        name, _, params = part.strip().partition(";")
        if name.strip().lower() in ("gzip", "x-gzip"):
            q = params.replace(" ", "").lower()
            return not (q.startswith("q=") and q[2:].strip("0.") == "")
    return False


class Archive:
    def __init__(self, *, root, camera, timezone):
        self._root = root
        self._camera = camera
        self._timezone = timezone
        self._cache = {}
        self._cache_lock = threading.Lock()

    def list_files(self, dirname, ext):
        try:
            files = [f for f in os.listdir(os.path.join(self._root(), dirname)) if f.lower().endswith(ext)]
        except FileNotFoundError:
            return []
        files.sort(reverse=True)  # File names begin with the recording timestamp.
        return files

    def list_videos(self, cam_id, pending=False):
        """List clips by poster time, optionally including clips that are pending or failed."""
        try:
            names = os.listdir(os.path.join(self._root(), cam_dirs(cam_id)[1]))
        except FileNotFoundError:
            return []
        have = set(names)
        posters = sorted((n[:-4] for n in names if n.lower().endswith(".jpg")), reverse=True)
        if pending:
            return [(n, "ready" if n + ".mp4" in have else "failed" if n + ".failed" in have else "pending") for n in posters]
        return [n for n in posters if n + ".mp4" in have]

    def poster_version(self, video_dir, name):
        """Use the poster file time to invalidate stale browser cache entries."""
        try:
            return f"?v={int(os.path.getmtime(os.path.join(self._root(), video_dir, name + '.jpg')))}"
        except OSError:
            return ""

    def video_meta(self, video_dir, name):
        """Read and validate the metadata that is embedded in the player page."""
        try:
            with open(os.path.join(self._root(), video_dir, name + ".json"), "rb") as f:
                data = json.loads(f.read(4096))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        num = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool)  # noqa: E731
        box, at = data.get("box"), data.get("motion_at")
        if not (
            isinstance(box, list)
            and len(box) == 4
            and all(num(v) and 0 <= v <= 1 for v in box)
            and box[0] < box[2]
            and box[1] < box[3]
        ):
            box = None
        else:
            box = [round(float(v), 3) for v in box]
        at = round(float(at), 1) if num(at) and 0 <= at < 86400 else None
        return {"box": box, "motion_at": at} if box or at is not None else None

    def watch_neighbours(self, cam_id, name):
        """Return URLs for the next newer and older clips."""
        videos = self.list_videos(cam_id)
        try:
            i = videos.index(name)
        except ValueError:
            return "", ""
        url = lambda n: f"/watch/{cam_id}/{n}"  # noqa: E731
        return (url(videos[i - 1]) if i > 0 else ""), (url(videos[i + 1]) if i + 1 < len(videos) else "")

    def timelapse_frames(self, cam_id, period, now=None, day=None):
        """List frames in chronological order inside the requested period or calendar day."""
        now = now or datetime.now()
        until = None
        if day is not None:
            cutoff = day.strftime("%Y%m%d")  # The date is the first eight characters of the file name.
            until = cutoff
        else:
            cutoff = _period_cutoff(period, now)
        frames = []
        try:
            with os.scandir(os.path.join(self._root(), cam_dirs(cam_id)[0])) as it:
                for e in it:
                    if until is not None:
                        if e.name[:8] != until:
                            continue
                    elif e.name[:15] < cutoff:  # Compare the prefix before parsing the file name.
                        continue
                    if zorcam_config.parse_frame_name(e.name):
                        frames.append(e.name)
        except FileNotFoundError:
            pass
        frames.sort()  # File names sort in chronological order.
        return frames

    def timelapse_videos(self, cam_id, period, now=None, day=None):
        """List ready clips in the same window and order as the frames."""
        now = now or datetime.now()
        if day is not None:
            keep = lambda n: n[:8] == day.strftime("%Y%m%d")  # noqa: E731
        else:
            cutoff = _period_cutoff(period, now)
            keep = lambda n: n[:15] >= cutoff  # noqa: E731
        return sorted(n for n in self.list_videos(cam_id) if n[8:9] == "_" and n[:8].isdigit() and keep(n))

    def timelapse_days(self, cam_id, now=None):
        """Count files by recording date and include empty days in the player calendar."""
        today = (now or datetime.now()).date()
        frames, clips = {}, {}
        raw_dir, video_dir = cam_dirs(cam_id)
        try:
            with os.scandir(os.path.join(self._root(), raw_dir)) as it:
                for e in it:
                    n = e.name
                    if n[8:9] == "_" and n.endswith(".jpg") and n[:8].isdigit():
                        frames[n[:8]] = frames.get(n[:8], 0) + 1
        except FileNotFoundError:
            pass
        try:
            names = os.listdir(os.path.join(self._root(), video_dir))
        except FileNotFoundError:
            names = []
        for n in names:  # Only completed clips count in the calendar.
            if n.endswith(".mp4") and n[8:9] == "_" and n[:8].isdigit():
                clips[n[:8]] = clips.get(n[:8], 0) + 1
        found = []
        for key in set(frames) | set(clips):  # Validate each distinct date once.
            try:
                found.append(datetime.strptime(key, "%Y%m%d").date())
            except ValueError:
                pass
        last = max(found + [today])
        first = max(min(found + [today]), last - timedelta(days=TIMELAPSE_DAYS_MAX - 1))
        days = []
        for i in range((last - first).days + 1):
            d = first + timedelta(days=i)
            key = d.strftime("%Y%m%d")
            days.append({"d": d.isoformat(), "frames": frames.get(key, 0), "clips": clips.get(key, 0)})
        return {"days": days, "today": today.isoformat()}

    def timelapse_reply(self, cam_id, period, gzipped=False, day=None):
        """Build and cache the timelapse or calendar JSON, with optional gzip compression."""
        key = (cam_id, "d:" + day.isoformat() if day else period)
        now = time.monotonic()
        with self._cache_lock:
            entry = self._cache.get(key)
            if entry and now - entry[0] >= TIMELAPSE_CACHE_SECONDS:
                entry = None
        if entry is None:
            raw_dir = cam_dirs(cam_id)[0]
            if period == "days" and not day:
                reply = self.timelapse_days(cam_id)
            else:
                tz = self._timezone()
                reply = {
                    "camera": cam_id,
                    "period": None if day else period,
                    "base": f"/thumb/{raw_dir}/",
                    "full": f"/img/{raw_dir}/",
                    "tz": {"abbr": tz["abbr"], "offset": tz["offset"], "label": tz["label"]},
                    "frames": self.timelapse_frames(cam_id, period, day=day),
                    # Use the Pi wall clock in the same time base as file names.
                    "now": int(calendar.timegm(time.localtime())),
                    "videos": self.timelapse_videos(cam_id, period, day=day),
                    "clip": (self._camera(cam_id) or {}).get("clip_seconds") or 10,
                }
                if day:
                    reply["day"] = day.isoformat()
            entry = [now, json.dumps(reply, separators=(",", ":")).encode(), None]
            with self._cache_lock:
                for old in [k for k, v in self._cache.items() if now - v[0] >= TIMELAPSE_CACHE_SECONDS]:
                    del self._cache[old]
                while len(self._cache) >= TIMELAPSE_CACHE_ENTRIES:
                    del self._cache[min(self._cache, key=lambda k: self._cache[k][0])]
                self._cache[key] = entry
        if not gzipped:
            return entry[1]
        if entry[2] is None:  # Compress once per entry to reduce tunnel traffic.
            entry[2] = gzip.compress(entry[1], 5)
        return entry[2]
