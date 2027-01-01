"""Regression tests for the clean access store (SPEC-004)."""
from pathlib import Path
import sqlite3

import pytest

import access_store
import zorcam_users


@pytest.fixture
def access(tmp_path, monkeypatch):
    path = tmp_path / "access.sqlite3"
    monkeypatch.setattr(zorcam_users, "USERS_FILE", str(path))
    return path


def test_setup_requires_explicit_init_and_keeps_corruption_closed(access):
    """[SPEC-004 AC-1] Missing and corrupt databases never mean setup is pending."""
    with pytest.raises(access_store.Unavailable):
        zorcam_users.setup_needed()
    zorcam_users.initialize()
    assert zorcam_users.setup_needed()
    assert Path(access_store.marker_path(access)).is_file()
    assert zorcam_users.create_admin("first-password")
    assert not zorcam_users.create_admin("second-password")
    assert not zorcam_users.setup_needed()
    access.unlink()
    with pytest.raises(access_store.Unavailable):
        zorcam_users.setup_needed()
    with pytest.raises(access_store.Unavailable):
        zorcam_users.initialize()


def test_no_implicit_import_from_old_installation(access):
    """[SPEC-004 AC-1] A legacy access file needs explicit isolation."""
    access.with_name("users.json").write_text('{"admin":{"role":"admin"}}')
    with pytest.raises(access_store.Unavailable):
        zorcam_users.initialize()
    assert not access.exists()


def test_deletion_revokes_relations_for_same_name(access):
    """[SPEC-004 AC-2] An ID and its dependent privileges disappear atomically."""
    zorcam_users.initialize()
    zorcam_users.set_user("viewer", "viewer", "first-password")
    zorcam_users.set_user("other", "viewer", "other-password")
    before = zorcam_users.user_id("viewer")
    other = zorcam_users.user_id("other")
    zorcam_users.set_cameras("viewer", {"cam"})
    zorcam_users.add_session("stored-token", before, "lan", 100, 1000)
    zorcam_users.add_session("other-token", other, "lan", 100, 1000)
    with zorcam_users.database(write=True) as db:
        db.execute("INSERT INTO push_subscriptions VALUES (?,?,?,?,?,?,?)",
                   ("https://fcm.googleapis.com/fcm/send/fixture", before, "key", "auth", "", "en", None))
        db.execute("INSERT INTO shares (id,token_hash,creator,camera,label,created) VALUES (?,?,?,?,?,?)",
                   ("old-share", "digest", before, "cam", "fixture", 100))
    assert zorcam_users.delete_user("VIEWER")
    zorcam_users.set_user("Viewer", "viewer", "second-password")
    assert zorcam_users.user_id("Viewer") != before
    assert zorcam_users.cloud_user(before) is None
    assert zorcam_users.cameras_of("Viewer") == set()
    assert zorcam_users.session("stored-token", 100, 1000, 100) is None
    assert zorcam_users.session("other-token", 100, 1000, 100)["id"] == other
    with sqlite3.connect(access) as db:
        assert db.execute("SELECT COUNT(*) FROM push_subscriptions").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM shares").fetchone()[0] == 0
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
