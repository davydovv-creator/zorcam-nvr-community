#!/usr/bin/env python3
"""Manage gallery users in the local access database.

    sudo -u zorcam-nvr python3 /opt/zorcam-nvr/gallery/zorcam_users.py init
    sudo -u zorcam-nvr python3 /opt/zorcam-nvr/gallery/zorcam_users.py list
    sudo -u zorcam-nvr python3 /opt/zorcam-nvr/gallery/zorcam_users.py set NAME ROLE
    sudo -u zorcam-nvr python3 /opt/zorcam-nvr/gallery/zorcam_users.py del NAME

Use init only for a new instance. --password-stdin reads one line instead
of prompting. --initial marks an installer-created administrator password.
"""
import getpass
import hashlib
import hmac
import secrets
import sys

import access_store

USERS_FILE = str(access_store.DATABASE)
ROLES = ("liveviewer", "viewer", "admin")
ADMIN = "admin"
MAX_NAME = 32
ROLE_TITLES = {"liveviewer": "Live only", "viewer": "Live and video archive", "admin": "full access"}
ITERATIONS = 200_000


def database(*, write=False):
    return access_store.database(USERS_FILE, write=write)


def initialize():
    return access_store.initialize(USERS_FILE)


def generation():
    return access_store.generation(USERS_FILE)


def setup_needed():
    with database() as db:
        return not db.execute("SELECT ready FROM installation WHERE id=1").fetchone()[0]


def _hash(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), ITERATIONS).hex()


def load():
    with database() as db:
        return {r["name"]: {"id": r["id"], "role": r["role"], **({"initial": True} if r["initial"] else {})}
                for r in db.execute("SELECT id, name, role, initial FROM users")}


def name_ok(name):
    return bool(name) and len(name) <= MAX_NAME and not any(c.isspace() or not c.isprintable() for c in name)


def set_user(name, role, password, initial=False, *, create_only=False, expected_id=None, keep=None, cameras=None):
    """Update password, role and permissions in one transaction. Revoke the old password's sessions."""
    if role not in ROLES:
        raise ValueError(f"role must be one of: {', '.join(ROLES)}")
    if not name_ok(name):
        raise ValueError(f"the name must not be empty, contain spaces or be longer than {MAX_NAME} characters")
    if (role == ADMIN) != (name == ADMIN) or (role != ADMIN and name.casefold() == ADMIN):
        raise ValueError(f"the administrator is the one user named {ADMIN}; other users are viewer or liveviewer")
    if initial and role != ADMIN:
        raise ValueError("the initial password is for the administrator")
    if len(password) < 6:
        raise ValueError("the password must be at least 6 characters")
    salt = secrets.token_hex(16)
    digest = _hash(password, salt)
    with database(write=True) as db:
        existing = db.execute("SELECT id, name FROM users WHERE name_key=?", (name.casefold(),)).fetchone()
        if existing and existing["name"] != name:
            raise ValueError(f"the user {existing['name']} exists: names differ by more than letter case")
        if (existing and create_only) or (expected_id and (not existing or existing["id"] != expected_id)):
            return None
        if existing:
            uid = existing["id"]
            db.execute("UPDATE users SET role=?, salt=?, hash=?, initial=? WHERE id=?",
                       (role, salt, digest, bool(initial), uid))
            db.execute("DELETE FROM sessions WHERE user_id=? AND token_hash!=?", (uid, keep or ""))
        else:
            uid = "u_" + secrets.token_hex(12)
            db.execute("INSERT INTO users (id,name,name_key,role,salt,hash,initial) VALUES (?,?,?,?,?,?,?)",
                       (uid, name, name.casefold(), role, salt, digest, bool(initial)))
        if cameras is not None and role != ADMIN:
            _set_cameras(db, uid, cameras)
        if role == ADMIN:
            db.execute("UPDATE installation SET ready=1 WHERE id=1")
        return uid


def create_admin(password):
    return set_user(ADMIN, ADMIN, password, create_only=True)


def is_initial(name):
    with database() as db:
        row = db.execute("SELECT initial FROM users WHERE name=?", (name,)).fetchone()
        return bool(row and row[0])


def clear_initial(name):
    with database(write=True) as db:
        db.execute("UPDATE users SET initial=0 WHERE name=? AND initial=1", (name,))


def set_role(name, role, *, expected_id=None, cameras=None):
    if role not in ("viewer", "liveviewer") or name == ADMIN:
        raise ValueError("only a viewer or liveviewer can get another role, viewer or liveviewer")
    with database(write=True) as db:
        row = db.execute("SELECT id FROM users WHERE name=?", (name,)).fetchone()
        if not row or (expected_id and row["id"] != expected_id):
            return False
        db.execute("UPDATE users SET role=? WHERE id=? AND role!=?", (role, row["id"], role))
        if cameras is not None:
            _set_cameras(db, row["id"], cameras)
        return True


def live_grant(uid, camera):
    """A new authorization never extends the lifetime of a previous stream."""
    with database() as db:
        row = db.execute("SELECT CASE WHEN u.role='admin' THEN u.id ELSE c.grant_id END "
                         "FROM users u LEFT JOIN camera_access c ON c.user_id=u.id AND c.camera_id=? "
                         "WHERE u.id=?", (camera, uid)).fetchone()
        return row[0] if row else None


def cameras_of(name):
    with database() as db:
        return {r[0] for r in db.execute("SELECT c.camera_id FROM camera_access c JOIN users u ON u.id=c.user_id "
                                       "WHERE u.name=?", (name,))}


def _set_cameras(db, uid, ids):
    new = set(ids)
    old = {r[0] for r in db.execute("SELECT camera_id FROM camera_access WHERE user_id=?", (uid,))}
    db.executemany("DELETE FROM camera_access WHERE user_id=? AND camera_id=?", ((uid, cid) for cid in old - new))
    db.executemany("INSERT INTO camera_access (user_id,camera_id) VALUES (?,?)", ((uid, cid) for cid in new - old))


def set_cameras(name, ids):
    with database(write=True) as db:
        row = db.execute("SELECT id FROM users WHERE name=?", (name,)).fetchone()
        if row:
            _set_cameras(db, row["id"], ids)


def notify_prefs(name):
    with database() as db:
        row = db.execute("SELECT id,notify_all FROM users WHERE name=?", (name,)).fetchone()
        if not row:
            return True, set()
        return bool(row["notify_all"]), {r[0] for r in db.execute(
            "SELECT camera_id FROM notification_mutes WHERE user_id=?", (row["id"],))}


def wants_push(name, cam_id):
    all_on, off = notify_prefs(name)
    return all_on and cam_id not in off


def set_notify(name, camera, on, *, expected_id=None):
    """A None camera denotes the general switch."""
    with database(write=True) as db:
        row = db.execute("SELECT id FROM users WHERE name=?", (name,)).fetchone()
        if not row or (expected_id and row["id"] != expected_id):
            return False
        if camera is None:
            db.execute("UPDATE users SET notify_all=? WHERE id=? AND notify_all!=?", (bool(on), row["id"], bool(on)))
        elif on:
            db.execute("DELETE FROM notification_mutes WHERE user_id=? AND camera_id=?", (row["id"], camera))
        else:
            db.execute("INSERT OR IGNORE INTO notification_mutes VALUES (?,?)", (row["id"], camera))
        return True


def forget_camera(cam_id):
    with database(write=True) as db:
        db.execute("DELETE FROM camera_access WHERE camera_id=?", (cam_id,))
        db.execute("DELETE FROM notification_mutes WHERE camera_id=?", (cam_id,))
        db.execute("DELETE FROM shares WHERE camera=?", (cam_id,))


def delete_user(name, *, expected_id=None):
    with database(write=True) as db:
        row = db.execute("SELECT id,role FROM users WHERE name_key=?", (name.casefold(),)).fetchone()
        if not row or row["role"] == ADMIN or (expected_id and row["id"] != expected_id):
            return False
        db.execute("INSERT OR IGNORE INTO revocations VALUES (?)", (row["id"],))
        db.execute("DELETE FROM users WHERE id=?", (row["id"],))
        return True


def find(name):
    with database() as db:
        row = db.execute("SELECT name FROM users WHERE name_key=?", (name.casefold(),)).fetchone()
        return row[0] if row else None


def authenticate(name, password):
    with database() as db:
        row = db.execute("SELECT name,id,role,hash,salt FROM users WHERE name_key=?", (name.casefold(),)).fetchone()
    if not row:
        _hash(password, "00" * 16)
        return None
    return row if hmac.compare_digest(_hash(password, row["salt"]), row["hash"]) else None


def verify(name, password):
    row = authenticate(name, password)
    return row["role"] if row else None


def user_id(name):
    with database() as db:
        row = db.execute("SELECT id FROM users WHERE name=?", (name,)).fetchone()
        return row[0] if row else None


def role_of(name):
    with database() as db:
        row = db.execute("SELECT role FROM users WHERE name=?", (name,)).fetchone()
        return row[0] if row else None


def cloud_user(reference):
    with database() as db:
        if reference == ADMIN:
            return db.execute("SELECT name,id,role FROM users WHERE role='admin'").fetchone()
        if access_store.LOCAL_USER_ID.fullmatch(reference):
            return db.execute("SELECT name,id,role FROM users WHERE id=? AND role!='admin'", (reference,)).fetchone()
        return None


def camera_recipients(camera, *, notify=False):
    """IDs and names eligible for archive events, using one database snapshot."""
    with database() as db:
        return [dict(row) for row in db.execute(
            "SELECT u.id,u.name,u.role FROM users u WHERE u.role!='liveviewer' "
            "AND (u.role='admin' OR EXISTS (SELECT 1 FROM camera_access a WHERE a.user_id=u.id AND a.camera_id=?)) "
            "AND (?=0 OR (u.notify_all=1 AND NOT EXISTS "
            "(SELECT 1 FROM notification_mutes m WHERE m.user_id=u.id AND m.camera_id=?)))", (camera, notify, camera))]


def cloud_members():
    with database() as db:
        return [dict(row) for row in db.execute("SELECT id,name FROM users WHERE role!='admin' ORDER BY name_key")]


def add_session(key, uid, origin, now, max_age, password_hash=None):
    with database(write=True) as db:
        db.execute("DELETE FROM sessions WHERE expires<=?", (now,))
        return bool(db.execute(
            "INSERT INTO sessions SELECT ?,id,?,? FROM users WHERE id=? AND (? IS NULL OR hash=?)",
            (key, origin, now + max_age, uid, password_hash, password_hash)).rowcount)


def _read_session(db, key, now, origin):
    return db.execute("SELECT u.name,u.id,u.role,s.origin,s.expires FROM sessions s JOIN users u ON u.id=s.user_id "
                      "WHERE s.token_hash=? AND s.expires>? AND (? IS NULL OR s.origin=?)",
                      (key, now, origin, origin)).fetchone()


def session(key, now, max_age, refresh_interval, origin=None):
    with database() as db:
        row = _read_session(db, key, now, origin)
    if row is None:
        return None
    if row["expires"] - now >= max_age - refresh_interval:
        return dict(row, refreshed=False)
    with database(write=True) as db:
        row = _read_session(db, key, now, origin)
        if row is None:
            return None
        refresh = row["expires"] - now < max_age - refresh_interval
        if refresh:
            db.execute("UPDATE sessions SET expires=? WHERE token_hash=?", (now + max_age, key))
        return dict(row, refreshed=refresh)


def end_sessions(name, keep=None):
    with database(write=True) as db:
        return db.execute("DELETE FROM sessions WHERE user_id=(SELECT id FROM users WHERE name=?) AND token_hash!=?",
                          (name, keep or "")).rowcount


def drop_session(key):
    with database(write=True) as db:
        db.execute("DELETE FROM sessions WHERE token_hash=?", (key,))


if __name__ == "__main__":
    args = sys.argv[1:]
    try:
        if args == ["init"]:
            print("Access store initialized" if initialize() else "Access store already initialized")
        elif args == ["setup-pending"]:
            sys.exit(0 if setup_needed() else 1)
        elif args == ["list"]:
            users = load()
            if not users:
                print("no users yet: open the gallery in a browser to run the setup wizard")
            for name, u in sorted(users.items()):
                cams = "every camera" if u["role"] == ADMIN else ", ".join(sorted(cameras_of(name))) or "no cameras"
                print(f"{name:20} {u['role']:10} {ROLE_TITLES[u['role']]}; cameras: {cams}")
        elif args[:1] == ["set"]:
            flags = {a for a in args[1:] if a.startswith("--")}
            names = [a for a in args[1:] if not a.startswith("--")]
            if len(names) != 2 or flags - {"--initial", "--password-stdin"}:
                sys.exit(__doc__)
            if "--password-stdin" in flags:
                p1 = sys.stdin.readline().rstrip("\r\n")
            else:
                p1 = getpass.getpass(f"Password for {names[0]}: ")
                if p1 != getpass.getpass("Repeat: "):
                    sys.exit("passwords do not match")
            set_user(names[0], names[1], p1, initial="--initial" in flags)
            print(f"saved: {names[0]} ({names[1]}). Previous sessions were closed.")
            if "--initial" in flags:
                print("the password is marked as set by the installer: the gallery asks to change it at the first sign-in")
            if names[1] != ADMIN and not cameras_of(names[0]):
                print("this user sees no camera yet: switch the cameras on on Settings -> Users")
        elif args[:1] == ["del"] and len(args) == 2:
            print("deleted" if delete_user(args[1]) else "no such non-administrator user")
        else:
            sys.exit(__doc__)
    except access_store.Unavailable as exc:
        print(f"error: {exc}", file=sys.stderr)
        sys.exit(2)
    except ValueError as exc:
        sys.exit(f"error: {exc}")
