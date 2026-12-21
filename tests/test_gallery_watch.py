"""Exercise the actual HTTP loop and watchdog with temporary state. No systemd required."""
import http.client
from pathlib import Path
import threading
import time
from types import SimpleNamespace

import pytest

import app
import gallery_watch as watch
from conftest import SRC


@pytest.fixture(autouse=True)
def incident_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(watch, "INCIDENT_DIR", str(tmp_path))


@pytest.fixture
def local(monkeypatch, tmp_path):
    monkeypatch.setattr(app, "SESSIONS", {})
    monkeypatch.setattr(app, "SESSIONS_FILE", str(tmp_path / "sessions.json"))
    monkeypatch.setattr(app.zorcam_users, "USERS_FILE", str(tmp_path / "users.json"))
    monkeypatch.setattr(app, "DEBUG", False)
    monkeypatch.setattr(app, "_sessions_lock", threading.Lock())
    with app.Server(("127.0.0.1", 0), app.Handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        yield server
        server.shutdown()
        thread.join(2)
        assert not thread.is_alive()


def get(server, path):
    conn = http.client.HTTPConnection(*server.server_address, timeout=3)
    try:
        conn.request("GET", path)
        with conn.getresponse() as response:
            return response.status, response.read()
    finally:
        conn.close()


def test_login_probe_handles_first_install_and_full_listener(local, monkeypatch, tmp_path):
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
    assert get(local, "/login")[0] == 303
    assert watch.probe(local.server_port, app.SESSION_COOKIE)
    app.zorcam_users.set_user("admin", "admin", "test-password")
    for _ in range(local.max_connections):
        assert local.slots.acquire(blocking=False)
    assert watch.probe(local.server_port, app.SESSION_COOKIE)
    assert not app.SESSIONS and not (tmp_path / "sessions.json").exists()


@pytest.mark.parametrize("blocked", ["sessions", "users"])
def test_blocked_login_suppresses_heartbeat_even_while_healthz_works(local, monkeypatch, blocked):
    app.zorcam_users.set_user("admin", "admin", "test-password")
    monkeypatch.setattr(watch, "SLOW_PROBE", 0.15)
    release, warning = threading.Event(), threading.Event()
    calls, messages, logs = [], [], []

    def delayed():
        assert release.wait(5)
        return False

    def probe():
        calls.append(1)
        return watch.probe(local.server_port, app.SESSION_COOKIE)

    def report(line):
        logs.append(line)
        warning.set()

    if blocked == "sessions":
        app._sessions_lock.acquire()
    else:
        monkeypatch.setattr(app, "setup_needed", delayed)
    monitor = watch.Watchdog([local.activity], probe, messages.append, report)
    tick = threading.Thread(target=monitor.tick, daemon=True)
    tick.start()
    try:
        assert warning.wait(3)
        assert get(local, "/healthz") == (200, b"ok")
        assert logs[0].startswith("gallery watchdog: slow lan ")
        assert messages == [] and calls == [1]
        assert tick.is_alive()
    finally:
        if blocked == "sessions":
            app._sessions_lock.release()
        release.set()
        tick.join(4)
    assert not tick.is_alive()
    assert messages == ["WATCHDOG=1"] and calls == [1]
    assert "recovered" in logs[-1]
    assert not app.SESSIONS


def test_slow_role_lookup_does_not_block_another_user_or_restore_a_revoked_session(local, monkeypatch):
    alice = app.create_session("alice")
    bob = app.create_session("bob")
    started, release = threading.Event(), threading.Event()
    results = []

    def read_role(user):
        if user == "alice":
            started.set()
            assert release.wait(5)
        return "viewer"

    monkeypatch.setattr(app.zorcam_users, "role_of", read_role)
    reader = threading.Thread(target=lambda: results.append(app.check_session(alice)), daemon=True)
    reader.start()
    try:
        assert started.wait(2)
        assert app._sessions_lock.acquire(timeout=0.5)
        app._sessions_lock.release()
        assert app.check_session(bob) == ("bob", "viewer", False)
        app.drop_session(alice)
    finally:
        release.set()
        reader.join(3)
    assert results == [(None, None, False)]


def test_no_heartbeat_on_probe_errors_and_no_repeat_logging():
    results = iter([False, False, True, True])
    notices, logs = [], []
    monitor = watch.Watchdog([], lambda: next(results), notices.append, logs.append)
    for _ in range(2):
        monitor.tick()
    assert not notices and len(logs) == 1 and "failed" in logs[0]
    for _ in range(2):
        monitor.tick()
    assert notices == ["WATCHDOG=1"] * 2 and len(logs) == 2 and "recovered" in logs[-1]


def test_busy_tunnel_closes_keep_alive_and_accounts_for_refused_connections(monkeypatch):
    monkeypatch.setattr(app.Server, "max_connections", 1)
    with app.Server(("127.0.0.1", 0), app.Handler, tunnel=True) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        conn = http.client.HTTPConnection(*server.server_address, timeout=3)
        try:
            conn.connect()
            deadline = time.monotonic() + 2
            while not server.activity.busy() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert server.activity.busy()
            with pytest.raises((ConnectionError, http.client.RemoteDisconnected)):
                get(server, "/healthz")
            assert "refused=1" in server.activity.sample()[1]
            conn.request("GET", "/healthz")
            with conn.getresponse() as response:
                assert response.read() == b"ok" and response.will_close
        finally:
            conn.close()
            server.shutdown()
            thread.join(2)
        assert not server.activity.busy() and not server.activity.started


def test_pressure_is_separate_from_restart_and_logging_is_bounded(monkeypatch):
    now = 0
    monkeypatch.setattr(watch, "time", SimpleNamespace(monotonic=lambda: now))
    lan, tunnel = watch.Activity("lan", 96), watch.Activity("tunnel", 96)
    logs, notices = [], []
    monitor = watch.Watchdog([lan, tunnel], lambda: True, notices.append, logs.append)
    lan.begin()
    now = 31
    monitor.tick()
    assert "pressure lan slots=0/96 active=1 oldest_s=31" in logs[0]
    lan.finish()
    tunnel.connection(72)
    tunnel.reject()
    now = 51
    monitor.tick()
    assert len(logs) == 1
    now = 91
    monitor.tick()
    assert len(logs) == 2
    assert "tunnel slots=72/96 active=0 oldest_s=0 refused=1" in logs[1]
    assert notices == ["WATCHDOG=1"] * 3


def test_watchdog_is_installed_and_only_the_gallery_restarts():
    install = (Path(SRC) / "install.sh").read_text()
    assert 'copy "$SRC/gallery/gallery_watch.py"' in install
    unit = (Path(SRC) / "gallery/zorcam-nvr-gallery.service").read_text()
    assert "WatchdogSec=90" in unit and "Restart=always" in unit
    for name in ("capture", "go2rtc"):
        other = (Path(SRC) / name / f"zorcam-nvr-{name}.service").read_text()
        assert "zorcam-nvr-gallery" not in other


def test_io_pressure_is_optional_and_uses_some_avg10(monkeypatch, tmp_path):
    source = tmp_path / "io"
    monkeypatch.setattr(watch, "open", lambda *a, **k: source.open(), raising=False)
    assert watch.io_pressure() == "unknown"
    source.write_text("some avg10=51.29 avg60=2.11\nfull avg10=3.0\n")
    assert watch.io_pressure() == "51.29"
    source.write_text("some avg10=invalid\n")
    assert watch.io_pressure() == "unknown"


def test_invalid_login_page_cannot_kick_watchdog(local, monkeypatch):
    monkeypatch.setattr(app, "setup_needed", lambda: False)
    monkeypatch.setattr(app, "login_page", lambda lang: "ok")
    assert get(local, "/healthz") == (200, b"ok")
    assert not watch.probe(local.server_port, app.SESSION_COOKIE)


def test_bad_health_blocks_heartbeat_even_when_login_works(local, monkeypatch):
    app.zorcam_users.set_user("admin", "admin", "test-password")
    normal = app.Handler.do_GET

    def broken_health(self):
        if self.path == "/healthz":
            self.send_error(503)
        else:
            normal(self)

    monkeypatch.setattr(app.Handler, "do_GET", broken_health)
    assert get(local, "/login")[0] == 200
    assert not watch.probe(local.server_port, app.SESSION_COOKIE)


def test_successful_watchdog_probes_do_not_fill_debug_journal(local, monkeypatch, capsys):
    monkeypatch.setattr(app, "DEBUG", True)
    assert watch.probe(local.server_port, app.SESSION_COOKIE)
    assert "debug: GET" not in capsys.readouterr().out
    assert get(local, "/healthz") == (200, b"ok")
    assert "debug: GET /healthz" in capsys.readouterr().out


def test_incident_survives_restart_is_bounded_and_optional(tmp_path, monkeypatch):
    monkeypatch.setattr(watch, "io_pressure", lambda: "unknown")
    lan = watch.Activity("lan", 96)
    for _ in range(12):
        monitor = watch.Watchdog([lan], lambda: False, pytest.fail, lambda _: None)
        monitor.tick()
    files = sorted(tmp_path.glob("zorcam_incident_*.txt"))
    assert len(files) == 8
    for path in files:
        assert path.stat().st_mode & 0o007 == 0
        data = path.read_text()
        assert "failed lan slots=0/96" in data and "blocked=" in data and "available_kb=" in data
        assert "io_some_10s=unknown" in data
    monkeypatch.setattr(watch, "INCIDENT_DIR", str(tmp_path / "missing"))
    signals = []
    steps = iter([False, True])
    monitor = watch.Watchdog([lan], lambda: next(steps), signals.append, lambda _: None)
    monitor.tick()
    monitor.tick()
    assert signals == ["WATCHDOG=1"]
