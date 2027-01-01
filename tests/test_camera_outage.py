"""The local multi-camera outage journal and admin Web Push delivery."""

import json
import os
import threading
from types import SimpleNamespace

import app
import pytest


OUTAGE = "health.event_camera_outage"
RECOVERED = "health.event_camera_outage_recovered"


@pytest.fixture
def scene(monkeypatch, tmp_path):
    now = 5_000
    monkeypatch.setattr(app.time, "time", lambda: now)
    monkeypatch.setattr(app, "run_quiet", lambda cmd: "")
    monkeypatch.setattr(app, "cpu_temp", lambda: None)
    monkeypatch.setattr(app, "storage_disk", lambda: None)
    monkeypatch.setattr(app, "CAPTURE_MEMORY_EVENTS", str(tmp_path / "missing"))
    monkeypatch.setattr(app.zorcam_cloud, "HEALTH_FILE", str(tmp_path / "health.json"))
    monkeypatch.setattr(app, "LANG_SETTING", "auto")
    monkeypatch.setattr(app, "PUSH", None)
    cams = [{"id": name, "name": name} for name in ("sensitive-front", "sensitive-back", "sensitive-yard")]
    monkeypatch.setattr(app, "cameras", lambda: cams)
    limit = app.CFG.get("health", "no_frames_seconds")
    recent = {"last_frame": now - 1}
    stale = {"last_frame": now - limit - 1}
    statuses = {cam["id"]: recent for cam in cams}
    path = tmp_path / "camera-outage.json"
    monkeypatch.setattr(app.Health, "capture_status", lambda self, cam_id: statuses[cam_id])
    health = app.Health(outage_file=path)

    def poll(monitor=None):
        monitor = monitor or health
        fresh_frames = set()
        checks = monitor.run_checks(fresh_frames=fresh_frames)
        monitor.evaluate(checks, fresh_frames=fresh_frames)

    def events(monitor=None):
        return [(title.key, recovered) for _, title, _, recovered in (monitor or health).events
                if title.key in (OUTAGE, RECOVERED)]

    return SimpleNamespace(health=health, poll=poll, events=events, cams=cams, statuses=statuses, now=now,
                           recent=recent, stale=stale, limit=limit, path=path)


def test_two_overdue_cameras_start_one_episode_until_all_have_frames(scene):
    first, second, third = scene.statuses
    scene.statuses[first] = scene.stale
    scene.statuses[second] = {"last_frame": scene.now - scene.limit}
    scene.poll()
    assert scene.events() == []
    scene.statuses[second] = scene.stale
    scene.poll()
    assert scene.events() == [(OUTAGE, False)]
    assert [title.key for _, title, _, _ in scene.health.events].count("health.event_problem") == 1
    assert set(scene.health.problems) == {f"frames:{first}", f"frames:{second}"}
    scene.statuses[first] = scene.recent
    scene.statuses[second] = {"started": scene.now}  # a restarted detector has no fresh frame yet
    scene.poll()
    assert scene.events() == [(OUTAGE, False)]
    scene.statuses[second] = scene.stale
    scene.statuses[third] = scene.stale
    scene.poll()
    assert scene.events() == [(OUTAGE, False)]
    scene.statuses[third] = scene.recent
    scene.poll()
    assert scene.events() == [(OUTAGE, False)]
    scene.statuses[second] = scene.recent
    scene.poll()
    scene.poll()
    assert scene.events() == [(RECOVERED, True), (OUTAGE, False)]
    for lang in ("en", "ru"):
        for _, title, body, _ in list(scene.health.events)[:2]:
            assert title.text(lang) != title.key and body.text(lang) != body.key
            assert all(camera not in title.text(lang) + body.text(lang) for camera in scene.statuses)


@pytest.mark.parametrize("remove", [False, True])
def test_disabling_or_removing_a_failed_camera_is_not_recovery(scene, remove):
    first, second, third = scene.statuses
    scene.statuses[first] = scene.statuses[second] = scene.stale
    scene.poll()
    if remove:
        scene.cams.pop(0)
    else:
        scene.cams[0]["enabled"] = False
    scene.poll()
    assert scene.events() == [(OUTAGE, False)]
    scene.statuses[third] = scene.stale
    scene.poll()
    assert scene.events() == [(OUTAGE, False)]
    scene.statuses[second] = scene.statuses[third] = scene.recent
    scene.poll()
    assert scene.events() == [(OUTAGE, False)]
    scene.statuses[second] = scene.statuses[third] = scene.stale
    scene.poll()
    assert scene.events() == [(OUTAGE, False), (OUTAGE, False)]


def test_episode_survives_gallery_restart_without_duplicate_push(scene, monkeypatch):
    first, second, _ = scene.statuses
    scene.statuses[first] = scene.statuses[second] = scene.stale
    enqueued = []
    monkeypatch.setattr(app.Health, "queue_health_push", lambda self, title, body: enqueued.append(title.key))
    scene.poll()
    assert scene.path.stat().st_mode & 0o777 == 0o600
    assert enqueued == [OUTAGE]
    restarted = app.Health(outage_file=scene.path)
    scene.poll(restarted)
    assert scene.events(restarted) == [(OUTAGE, False)]
    assert enqueued == [OUTAGE]
    scene.statuses[first] = scene.statuses[second] = scene.recent
    scene.poll(restarted)
    assert enqueued == [OUTAGE, RECOVERED]
    assert scene.events(app.Health(outage_file=scene.path)) == []


@pytest.mark.parametrize("restart_while_disabled", [False, True])
def test_temporarily_disabled_camera_can_confirm_recovery(scene, monkeypatch, restart_while_disabled):
    first, second, _ = scene.statuses
    scene.statuses[first] = scene.statuses[second] = scene.stale
    enqueued = []
    monkeypatch.setattr(app.Health, "queue_health_push", lambda self, title, body: enqueued.append(title.key))
    scene.poll()
    scene.cams[0]["enabled"] = False
    scene.poll()
    monitor = app.Health(outage_file=scene.path) if restart_while_disabled else scene.health
    scene.poll(monitor)
    assert scene.events(monitor) == [(OUTAGE, False)]
    assert enqueued == [OUTAGE]
    scene.cams[0]["enabled"] = True
    scene.statuses[first] = scene.recent
    scene.poll(monitor)
    assert enqueued == [OUTAGE]
    scene.statuses[second] = scene.recent
    scene.poll(monitor)
    assert enqueued == [OUTAGE, RECOVERED]
    assert scene.events(monitor) == [(RECOVERED, True), (OUTAGE, False)]


def test_outage_state_never_follows_a_symlink(scene):
    first, second, _ = scene.statuses
    state = json.dumps({"since": scene.now, "pending": [f"frames:{first}"]})
    target = scene.path.with_name("other-file.json")
    target.write_text(state, encoding="utf-8")
    target.chmod(0o600)
    scene.path.symlink_to(target)
    old_temp = scene.path.with_name(f"{scene.path.name}.{os.getpid()}.tmp")
    old_temp.symlink_to(target)
    monitor = app.Health(outage_file=scene.path)
    assert scene.events(monitor) == []
    scene.statuses[first] = scene.statuses[second] = scene.stale
    scene.poll(monitor)
    assert scene.events(monitor) == [(OUTAGE, False)]
    assert not scene.path.is_symlink()
    assert scene.path.stat().st_mode & 0o777 == 0o600
    assert target.read_text(encoding="utf-8") == state


def test_outage_state_does_not_wait_for_a_fifo_writer(scene):
    os.mkfifo(scene.path, 0o600)
    loaded = threading.Event()
    monitors = []

    def load():
        monitors.append(app.Health(outage_file=scene.path))
        loaded.set()

    threading.Thread(target=load, daemon=True).start()
    assert loaded.wait(2)
    assert scene.events(monitors[0]) == []


def test_unavailable_tmpfs_still_deduplicates_in_process(scene):
    broken_path = scene.path.parent / "not-a-directory"
    broken_path.touch()
    monitor = app.Health(outage_file=broken_path / "state.json")
    first, second, _ = scene.statuses
    scene.statuses[first] = scene.statuses[second] = scene.stale
    scene.poll(monitor)
    scene.poll(monitor)
    scene.statuses[first] = scene.statuses[second] = scene.recent
    scene.poll(monitor)
    assert scene.events(monitor) == [(RECOVERED, True), (OUTAGE, False)]


def test_admin_subscriptions_get_localized_pushes_even_when_provider_is_offline(scene, monkeypatch, tmp_path):
    first, second, _ = scene.statuses
    scene.statuses[first] = scene.statuses[second] = scene.stale
    monkeypatch.setattr(app.zorcam_users, "USERS_FILE", str(tmp_path / "access.sqlite3"))
    app.zorcam_users.initialize()
    ids = {role: app.zorcam_users.set_user(role, role, "fixture-password")
           for role in ("admin", "viewer", "liveviewer")}
    service = object.__new__(app.webpush.PushService)
    with app.zorcam_users.database(write=True) as db:
        db.executemany("INSERT INTO push_subscriptions VALUES (?,?,?,?,?,?,?)", (
            (f"https://web.push.apple.com/{name}", ids[role], "fixture", "fixture", "", "en", pick)
            for name, role, pick in (("en", "admin", None), ("ru", "admin", "ru"),
                                     ("viewer", "viewer", None), ("live", "liveviewer", None))
        ))
    sending, release, done = threading.Event(), threading.Event(), threading.Event()
    sent = []

    def send_one(endpoint, keys, payload):
        assert scene.health.lock.acquire(blocking=False)
        scene.health.lock.release()
        sent.append((endpoint.rsplit("/", 1)[-1], payload))
        sending.set()
        assert release.wait(5)
        if len(sent) == 4:
            done.set()
        return 0, ""  # same result as a connection error, without network I/O

    monkeypatch.setattr(service, "send_one", send_one)
    monkeypatch.setattr(app, "PUSH", service)
    try:
        scene.poll()
        assert sending.wait(5)
        scene.statuses[first] = scene.statuses[second] = scene.recent
        scene.poll()  # a pending network operation does not hold up the recovery poll
        assert scene.events() == [(RECOVERED, True), (OUTAGE, False)]
        scene.poll()
    finally:
        release.set()
    assert done.wait(5)
    assert [(lang, payload["title"]) for lang, payload in sent] == [
        (lang, app.t(lang, key)) for key in (OUTAGE, RECOVERED) for lang in ("en", "ru")
    ]
    assert all(payload["url"] == "/settings?tab=status" for _, payload in sent)
    assert all(name not in str(sent) for name in scene.statuses)


def test_queued_alert_does_not_send_without_a_current_admin(monkeypatch):
    monkeypatch.setattr(app.zorcam_users, "user_id", lambda _: None)
    send_attempts = []
    monkeypatch.setattr(app, "PUSH", SimpleNamespace(send_all=lambda *args, **kwargs: send_attempts.append(args)))
    app.admin_health_push(app.Msg(OUTAGE), app.Msg(OUTAGE + "_body"))
    assert send_attempts == []


def test_two_missing_clips_are_two_private_admin_alerts(scene, monkeypatch, tmp_path):
    """[SPEC-003 AC-3] Fail even the placeholder. No repeated pushes across gallery restart."""
    import daemon
    from concurrent.futures import ThreadPoolExecutor
    alerts = tmp_path / "alerts"
    monkeypatch.setattr(app.zorcam_config, "CLIP_ALERTS", str(alerts))
    monkeypatch.setattr(daemon, "CAMERA_ID", "private-camera")
    monkeypatch.setattr(daemon, "VIDEO_DIR", str(tmp_path / "missing"))
    monkeypatch.setattr(app.zorcam_users, "user_id", lambda _: "u_fixture")
    sent, done = [], threading.Event()

    def send(message, log, user_ids):
        assert user_ids == {"u_fixture"}
        sent.append([message({"lang": lang, "user": "admin"}) for lang in ("ru", "en")])
        if len(sent) == 2:
            done.set()
        raise OSError("offline")

    monkeypatch.setattr(app, "PUSH", SimpleNamespace(send_all=send))
    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(lambda name: daemon.save_event(b"jpeg", name, (0, 1)), ("one", "one", "two")))
    scene.poll()
    scene.poll()
    assert done.wait(3)
    assert len(scene.health.events) == 2
    for ru, en in sent:
        assert ru["title"] != en["title"] and ru["body"] != en["body"]
        assert "private-camera" not in str((ru, en))
    assert sent[0][0]["tag"] != sent[1][0]["tag"]
    daemon.save_event(b"jpeg", "one", (0, 1))
    other = app.Health(outage_file=scene.path)
    scene.poll(other)
    assert len(other.events) == 2 and len(sent) == 2
    assert "clip" not in open(app.zorcam_cloud.HEALTH_FILE).read()


def test_clip_alert_directory_does_not_follow_links(scene, monkeypatch, tmp_path):
    target = tmp_path / "target"
    target.mkdir()
    link = tmp_path / "link"
    link.symlink_to(target)
    monkeypatch.setattr(app.zorcam_config, "CLIP_ALERTS", str(link))
    assert not app.zorcam_config.report_clip_failure("test", "event")
    scene.poll()
    assert not list(target.iterdir()) and not scene.health.events


def test_alerts_are_bounded_and_keep_working_after_a_burst(scene, monkeypatch, tmp_path):
    """[SPEC-003 AC-3] Private RAM markers, bounded pending set and replay receipts."""
    config = app.zorcam_config
    monkeypatch.setattr(config, "CLIP_ALERTS", str(tmp_path / "alerts"))
    monkeypatch.setattr(config, "CLIP_ALERT_LIMIT", 4)
    for i in range(4):
        assert config.report_clip_failure("test", str(i))
    assert not config.report_clip_failure("test", "overflow")
    for _, key, _ in config.clip_failures():
        assert config.claim_clip_failure(key)
        assert not config.claim_clip_failure(key)
    assert config.report_clip_failure("test", "next")
    assert sum(not seen for _, _, seen in config.clip_failures()) == 1


def test_gallery_restart_does_not_lose_unsent_clip(scene, monkeypatch, tmp_path):
    """[SPEC-003 AC-3] A gallery restart before dispatch leaves the pending signal intact."""
    config = app.zorcam_config
    monkeypatch.setattr(config, "CLIP_ALERTS", str(tmp_path / "alerts"))
    monkeypatch.setattr(app, "PUSH", object())
    sent = threading.Event()
    monkeypatch.setattr(app, "admin_health_push", lambda *args: sent.set())
    assert config.report_clip_failure("test", "event")
    scene.health.health_push_running = True  # worker busy with another delivery
    scene.poll()
    scene.poll()
    assert len(scene.health.health_push_queue) == 1
    assert len(scene.health.events) == 1 and not sent.is_set()
    other = app.Health(outage_file=scene.path)
    scene.poll(other)
    assert sent.wait(3) and len(other.events) == 1
    assert config.clip_failures()[0][2]
