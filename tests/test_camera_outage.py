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
    monkeypatch.setattr(app.Health, "queue_outage_push", lambda self, title, body: enqueued.append(title.key))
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
    monkeypatch.setattr(app.Health, "queue_outage_push", lambda self, title, body: enqueued.append(title.key))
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


def test_admin_subscriptions_get_localized_pushes_even_when_provider_is_offline(scene, monkeypatch):
    first, second, _ = scene.statuses
    scene.statuses[first] = scene.statuses[second] = scene.stale
    monkeypatch.setattr(app.zorcam_users, "load", lambda: {
        "admin": {"role": "admin"}, "viewer": {"role": "viewer"}, "live": {"role": "liveviewer"},
    })
    service = object.__new__(app.webpush.PushService)
    service.lock = threading.Lock()
    service.subscriptions = {f"https://web.push.apple.com/{name}": {"keys": {}, **sub} for name, sub in {
        "en": {"user": "admin", "lang": "en"}, "ru": {"user": "admin", "lang": "en", "pick": "ru"},
        "viewer": {"user": "viewer"}, "live": {"user": "live"}, "gone": {"user": "deleted"}, "legacy": {},
    }.items()}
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
    monkeypatch.setattr(app.zorcam_users, "load", lambda: {"admin": {"role": "viewer"}})
    send_attempts = []
    monkeypatch.setattr(app, "PUSH", SimpleNamespace(send_all=lambda *args, **kwargs: send_attempts.append(args)))
    app.camera_outage_push(app.Msg(OUTAGE), app.Msg(OUTAGE + "_body"))
    assert send_attempts == []
