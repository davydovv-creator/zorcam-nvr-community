"""One-camera Live links. The token is returned once and only its digest is stored."""
import hashlib
import re
import secrets
import threading
import time

import access_store
import zorcam_users

TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{43}")
EXPIRY_DAYS = (1, 7, 30)
OPENED_EVERY = 3600
VIEWER_TTL = 60
MAX_SHARES = 100
LABEL_MAX = 60
PUBLIC = "id,camera,label,created,expires,last_opened"


def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def clean_label(text):
    return "".join(ch if ch.isprintable() else " " for ch in str(text)).strip()[:LABEL_MAX].strip()


class Shares:
    def __init__(self, path=None, log=print, max_viewers=lambda: 3, clock=time.time):
        self.path, self.log, self.max_viewers, self.clock = path, log, max_viewers, clock
        self.viewers = {}
        self.viewers_lock = threading.Lock()

    def database(self, *, write=False):
        if self.path is None:
            return zorcam_users.database(write=write)
        return access_store.database(self.path, write=write)

    def expired(self, item, now=None):
        return item["expires"] is not None and item["expires"] <= (self.clock() if now is None else now)

    def create(self, camera, label, days=None, *, creator=None):
        now = self.clock()
        with self.database(write=True) as db:
            db.execute("DELETE FROM shares WHERE expires<=?", (now,))
            if db.execute("SELECT COUNT(*) FROM shares").fetchone()[0] >= MAX_SHARES:
                raise ValueError("too many shares")
            owner = db.execute("SELECT id FROM users WHERE role='admin' AND (? IS NULL OR id=?)",
                               (creator, creator)).fetchone()
            if owner is None:
                raise ValueError("the link requires an administrator")
            share_id = secrets.token_hex(8)
            token = secrets.token_urlsafe(32)
            item = {"id": share_id, "camera": camera, "label": clean_label(label), "created": now,
                    "expires": now + days * 86400 if days else None, "last_opened": None}
            db.execute("INSERT INTO shares (id,token_hash,creator,camera,label,created,expires) VALUES (?,?,?,?,?,?,?)",
                       (share_id, token_hash(token), owner[0], camera, item["label"], now, item["expires"]))
        return item, token

    def find(self, token):
        if not isinstance(token, str) or not TOKEN_RE.fullmatch(token):
            return None
        with self.database() as db:
            row = db.execute(f"SELECT {PUBLIC} FROM shares WHERE token_hash=? AND (expires IS NULL OR expires>?)",
                             (token_hash(token), self.clock())).fetchone()
            return dict(row) if row else None

    def listing(self, camera):
        with self.database() as db:
            return [dict(row, expired=self.expired(row)) for row in
                    db.execute(f"SELECT {PUBLIC} FROM shares WHERE camera=? ORDER BY created,rowid", (camera,))]

    def opened(self, share_id):
        """Write last_opened at most once per hour, including concurrent requests."""
        now = self.clock()
        with self.database() as db:
            item = db.execute("SELECT last_opened,expires FROM shares WHERE id=?", (share_id,)).fetchone()
        if not item or self.expired(item) or (item["last_opened"] is not None and now - item["last_opened"] < OPENED_EVERY):
            return False
        with self.database(write=True) as db:
            return bool(db.execute("UPDATE shares SET last_opened=? WHERE id=? AND (expires IS NULL OR expires>?) "
                                   "AND (last_opened IS NULL OR last_opened<=?)",
                                   (now, share_id, now, now - OPENED_EVERY)).rowcount)

    def delete(self, share_id, camera):
        with self.database(write=True) as db:
            deleted = bool(db.execute("DELETE FROM shares WHERE id=? AND camera=?", (share_id, camera)).rowcount)
        if deleted:
            self._drop_viewers(lambda sid: sid == share_id)
        return deleted

    def forget_camera(self, camera):
        with self.database(write=True) as db:
            gone = {r[0] for r in db.execute("DELETE FROM shares WHERE camera=? RETURNING id", (camera,))}
        self._drop_viewers(lambda sid: sid in gone)

    def _drop_viewers(self, match):
        with self.viewers_lock:
            for key in [key for key in self.viewers if match(key[0])]:
                del self.viewers[key]

    def admit(self, share_id, client):
        now = self.clock()
        with self.viewers_lock:
            for key in [key for key, at in self.viewers.items() if now - at >= VIEWER_TTL]:
                del self.viewers[key]
            key = (share_id, client)
            if key in self.viewers or len(self.viewers) < self.max_viewers():
                self.viewers[key] = now
                return True
            return False
