"""Versioned device-local access data. Only initialize explicitly on a fresh instance."""
from contextlib import contextmanager
import os
from pathlib import Path
import re
import secrets
import sqlite3

SCHEMA_VERSION = 1
LOCAL_USER_ID = re.compile(r"u_[0-9a-f]{24}")
STATE = Path(os.environ.get("ZORCAM_STATE_DIR", "/var/lib/zorcam-nvr"))
DATABASE = Path(os.environ.get("ZORCAM_USERS", STATE / "config" / "access.sqlite3"))
LEGACY = ("users.json", "sessions.json", "push_subscriptions.json", "shares.json", "cloud.json", "cameras.json")

SCHEMA = """
CREATE TABLE installation (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    generation TEXT NOT NULL,
    ready INTEGER NOT NULL DEFAULT 0 CHECK (ready IN (0, 1))
);
CREATE TABLE users (
    id TEXT PRIMARY KEY NOT NULL,
    name TEXT NOT NULL,
    name_key TEXT NOT NULL UNIQUE,
    role TEXT NOT NULL CHECK (role IN ('admin', 'viewer', 'liveviewer')),
    salt TEXT NOT NULL,
    hash TEXT NOT NULL,
    initial INTEGER NOT NULL DEFAULT 0 CHECK (initial IN (0, 1)),
    notify_all INTEGER NOT NULL DEFAULT 1 CHECK (notify_all IN (0, 1)),
    CHECK ((role = 'admin' AND name = 'admin') OR (role != 'admin' AND name_key != 'admin'))
);
CREATE TABLE camera_access (
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    camera_id TEXT NOT NULL,
    grant_id TEXT NOT NULL DEFAULT (lower(hex(randomblob(16)))),
    PRIMARY KEY (user_id, camera_id)
);
CREATE TABLE notification_mutes (
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    camera_id TEXT NOT NULL,
    PRIMARY KEY (user_id, camera_id)
);
CREATE TABLE sessions (
    token_hash TEXT PRIMARY KEY NOT NULL,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    origin TEXT NOT NULL CHECK (origin IN ('lan', 'cloud')),
    expires REAL NOT NULL
);
CREATE INDEX sessions_user ON sessions(user_id);
CREATE INDEX sessions_expires ON sessions(expires);
CREATE TABLE push_subscriptions (
    endpoint TEXT PRIMARY KEY NOT NULL,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    p256dh TEXT NOT NULL,
    auth TEXT NOT NULL,
    label TEXT NOT NULL,
    lang TEXT NOT NULL,
    pick TEXT
);
CREATE INDEX push_user ON push_subscriptions(user_id);
CREATE TABLE shares (
    id TEXT PRIMARY KEY NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    creator TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    camera TEXT NOT NULL,
    label TEXT NOT NULL,
    created REAL NOT NULL,
    expires REAL,
    last_opened REAL
);
CREATE INDEX shares_creator ON shares(creator);
CREATE INDEX shares_camera ON shares(camera);
CREATE TABLE revocations (user_id TEXT PRIMARY KEY NOT NULL);
"""


class Unavailable(RuntimeError):
    """The device has no usable explicitly initialized access store."""


def marker_path(path):
    return Path(path).with_suffix(".initialized")


@contextmanager
def database(path=DATABASE, *, write=False):
    """Open the existing store and verify its installation. Writes commit atomically."""
    path = Path(path)
    conn = None
    try:
        marker = marker_path(path)
        if path.is_symlink() or marker.is_symlink():
            raise Unavailable("Unexpected access store path")
        generation = marker.read_text(encoding="ascii").strip()
        if not re.fullmatch(r"[0-9a-f]{32}", generation):
            raise Unavailable("Invalid access installation marker")
        mode = "rw" if write else "ro"
        conn = sqlite3.connect(path.resolve().as_uri() + f"?mode={mode}", uri=True, timeout=1)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        if conn.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
            raise Unavailable("Unsupported access schema")
        conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        meta = conn.execute("SELECT generation FROM installation WHERE id=1").fetchone()
        if meta is None or meta["generation"] != generation:
            raise Unavailable("Access store belongs to another installation")
        yield conn
        conn.commit()
    except (OSError, sqlite3.Error, UnicodeError) as exc:
        raise Unavailable("Local access store unavailable") from exc
    finally:
        if conn is not None:
            conn.close()


def initialize(path=DATABASE):
    """Create one private store. Existing or incomplete installations need operator recovery."""
    path = Path(path)
    marker = marker_path(path)
    if os.path.lexists(marker):
        with database(path):
            return False
    if (path.parent.is_symlink() or os.path.lexists(path)
            or any(os.path.lexists(path.parent / name) for name in LEGACY)):
        raise Unavailable("Existing local data must be isolated before initialization")
    generation = secrets.token_hex(16)
    conn = None
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w", encoding="ascii") as out:
            out.write(generation + "\n")
            out.flush()
            os.fsync(out.fileno())
        parent_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(parent_fd)
        finally:
            os.close(parent_fd)
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        conn = sqlite3.connect(path)
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.executescript("BEGIN IMMEDIATE;\n" + SCHEMA + f"PRAGMA user_version = {SCHEMA_VERSION};")
        conn.execute("INSERT INTO installation (id, generation) VALUES (1, ?)", (generation,))
        conn.commit()
    except (OSError, sqlite3.Error) as exc:
        raise Unavailable("Access initialization incomplete; inspect the installation on the Pi") from exc
    finally:
        if conn is not None:
            conn.close()
    return True


def generation(path=DATABASE):
    with database(path) as db:
        return db.execute("SELECT generation FROM installation WHERE id=1").fetchone()[0]


def revocations(path=DATABASE):
    with database(path) as db:
        return [row[0] for row in db.execute("SELECT user_id FROM revocations ORDER BY user_id LIMIT 100")]


def acknowledge_revocations(ids, path=DATABASE):
    with database(path, write=True) as db:
        db.executemany("DELETE FROM revocations WHERE user_id = ?", ((user_id,) for user_id in ids))
