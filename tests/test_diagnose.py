"""app/diagnose.py on logs like the ones of the frozen Pi 3 (under-voltage, SD card stall, hard reset)."""
import importlib.util
import os

from conftest import REPO

spec = importlib.util.spec_from_file_location("diagnose", os.path.join(REPO, "app", "diagnose.py"))
diagnose = importlib.util.module_from_spec(spec)
spec.loader.exec_module(diagnose)

FROZEN = {
    "kernel": [
        "2026-09-27T16:24:14+03:00 nvr kernel: EXT4-fs (mmcblk0p2): orphan cleanup on readonly fs",
        "2026-09-27T16:24:27+03:00 nvr kernel: hwmon hwmon1: Undervoltage detected!",
        "2026-09-27T16:34:20+03:00 nvr kernel: INFO: task jbd2/mmcblk0p2-8:156 blocked for more than 120 seconds.",
    ],
    "services": [
        "2026-09-27T16:30:00+03:00 nvr daemon.py[740]: [2026-09-27T16:30:00] debug: slow write 1.jpg: 3.2 s",
        "2026-09-27T16:31:00+03:00 nvr systemd[1]: zorcam-nvr-capture.service: Watchdog timeout (limit 1min)!",
        "2026-09-27T16:31:05+03:00 nvr systemd[1]: zorcam-nvr-capture.service: Scheduled restart job, restart counter is at 1.",
    ],
    "monitor": ["2026-09-27T16:33:00+03:00 nvr zorcam-nvr-debug[1]: throttled=0x50005 temp=51.0'C arm=600MHz "
                "load=7.05,5.14,2.64 mem_avail=560M swap_used=0M io_pressure=45.10 zorcam-nvr-capture=60M "
                "D-state: jbd2/mmcblk0p2-8(156) daemon.py(740)"],
    "throttled": "throttled=0x50000", "boots": 3, "persistent": True, "disk": None, "origin": "test",
}
HEALTHY = {"kernel": [], "services": [], "monitor": ["x throttled=0x0 temp=48.0'C mem_avail=500M io_pressure=0.10 "
                                                     "D-state: none"],
           "throttled": "throttled=0x0", "boots": 2, "persistent": True, "disk": None, "origin": "test"}


def by_area(findings):
    return {area: (status, summary) for status, area, summary, *_ in findings}


def test_frozen_pi_points_at_the_power_supply():
    found = by_area(diagnose.analyze(FROZEN))
    assert found["Power"][0] == diagnose.BAD
    assert found["CPU throttling"][0] == diagnose.WARN and "under-voltage" in found["CPU throttling"][1]
    assert found["SD card"][0] == diagnose.BAD and "hung task" in found["SD card"][1]
    assert found["Shutdowns"][0] == diagnose.WARN
    assert "zorcam-nvr-capture x2" in found["Services"][1]
    assert diagnose.verdict(diagnose.analyze(FROZEN)).startswith("Most likely cause: the power supply")


def test_healthy_pi_has_no_problems():
    findings = diagnose.analyze(HEALTHY)
    assert all(status in (diagnose.OK, diagnose.INFO) for status, *_ in findings), findings
    assert diagnose.verdict(findings) == "No problems found in the logs."


def test_a_waiting_card_detection_is_not_a_failing_card():
    """Hung task warnings of the card detection only (kworker in mmc_rescan): the card was busy, it did not fail."""
    trace = ["2026-10-03T21:04:57+03:00 nvr kernel: INFO: task kworker/3:2:37050 blocked for more than 120 seconds.",
             "2026-10-03T21:04:57+03:00 nvr kernel: Workqueue: events_freezable mmc_rescan",
             "2026-10-03T21:06:58+03:00 nvr kernel: INFO: task kworker/3:2:37050 blocked for more than 241 seconds.",
             "2026-10-03T21:06:58+03:00 nvr kernel: Workqueue: events_freezable mmc_rescan"]
    found = by_area(diagnose.analyze({**HEALTHY, "kernel": trace}))
    assert found["SD card"] == (diagnose.WARN, "busy with long writes: the card detection waited 2 times "
                                               "(no card errors, no stuck programs)")
    assert not diagnose.verdict(diagnose.analyze({**HEALTHY, "kernel": trace})).startswith("Most likely cause: the SD")
    # a program stuck as well: the card stalls
    stuck = [*trace, "2026-10-03T21:07:00+03:00 nvr kernel: INFO: task jbd2/mmcblk0p2-8:156 blocked for more than 120 seconds."]
    assert by_area(diagnose.analyze({**HEALTHY, "kernel": stuck}))["SD card"][0] == diagnose.BAD


def test_throttled_bits():
    assert diagnose.decode_throttled("throttled=0x50000") == (0x50000, ["under-voltage has occurred",
                                                                         "throttling has occurred"])
    assert diagnose.decode_throttled("") == (None, [])


def test_restarts_to_apply_new_settings_are_not_problems():
    logs = {**HEALTHY, "services": [
        "2026-09-28T01:04:15+03:00 nvr python3[2111]: [2026-09-28T01:04:15] zorcam.conf, cameras.json or secrets.env "
        "changed, restarting",
        "2026-09-28T01:04:20+03:00 nvr systemd[1]: zorcam-nvr-capture.service: Scheduled restart job, restart counter is at 1.",
    ]}
    assert by_area(diagnose.analyze(logs))["Services"][0] == diagnose.OK
    logs["services"].append("2026-09-28T02:00:00+03:00 nvr systemd[1]: zorcam-nvr-capture.service: Scheduled restart job, "
                            "restart counter is at 2.")  # an hour later: a real one
    assert by_area(diagnose.analyze(logs))["Services"] == (diagnose.WARN, "restarts: zorcam-nvr-capture x1")


def test_overloaded_pi_with_five_cameras():
    """Like the Pi with 5 cameras: the capture service throttled at MemoryHigh millions of times, reconnects per
    camera, clips without stream segments — all three are named, with the cameras."""
    line = "2026-10-02T09:06:{:02d}+03:00 nvr python3[5089]: [2026-10-02T09:06:{:02d}] [{}] {}"
    logs = {**HEALTHY, "memory_events": {"zorcam-nvr-capture": {"low": 0, "high": 12191852, "max": 0}},
            "services": [line.format(i, i, "Nelly-bedroom", "no frames for 15 s, reconnecting") for i in range(9)]
            + [line.format(i, i, "nelly-hall", "no frames for 15 s, reconnecting") for i in range(4)]
            + [line.format(50, 50, "home", "stream clip error for 20261002_090650_000: no stream segments for the clip")]}
    found = by_area(diagnose.analyze(logs))
    assert found["Memory"][0] == diagnose.WARN and "12191852 times" in found["Memory"][1]
    assert "Nelly-bedroom reconnects x9" in found["Camera"][1] and "nelly-hall reconnects x4" in found["Camera"][1]
    assert found["Clips"][0] == diagnose.WARN and found["Clips"][1].startswith("1 clips not saved")


def test_motion_push_lines_are_not_camera_errors():
    """The gallery logs "motion push cam94: delivered to 0 of 0 subscriptions (none of users who can see the camera: -)":
    not a camera connection problem."""
    push = ("2026-10-15T18:46:43+03:00 nvr2 python3[971]: [2026-10-15T18:46:43] motion push cam94: delivered to 0 of 0 "
            "subscriptions (none of users who can see the camera: -)")
    found = by_area(diagnose.analyze({**HEALTHY, "services": [push] * 5}))
    assert found["Camera"][0] == diagnose.OK


def test_unknown_external_address_is_a_warning():
    """The gallery logs the STUN result only when it changes; the last line is the state."""
    head = "nvr python3[971]: [2026-10-16T10:00:00] stun: external address"
    lost = f"2026-10-16T10:00:00+03:00 {head} not determined: no STUN server answered"
    found = f"2026-10-16T09:00:00+03:00 {head} 93.184.216.34 (via stun.cloudflare.com:3478)"
    area = by_area(diagnose.analyze({**HEALTHY, "services": [lost]}))
    assert area["External address"][0] == diagnose.WARN
    assert by_area(diagnose.analyze({**HEALTHY, "services": [found, lost]}))["External address"][0] == diagnose.WARN
    ok = by_area(diagnose.analyze({**HEALTHY, "services": [lost, found]}))["External address"]
    assert ok[0] == diagnose.OK and "93.184.216.34" in ok[1]
    assert "External address" not in by_area(diagnose.analyze(HEALTHY))
    assert by_area(diagnose.analyze({**HEALTHY, "services": [lost]}))["Camera"][0] == diagnose.OK


def test_memory_events_file(tmp_path):
    path = tmp_path / "memory.events"
    path.write_text("low 0\nhigh 42\nmax 0\noom 0\n")
    assert diagnose.memory_events(str(path))["high"] == 42
    assert diagnose.memory_events(str(tmp_path / "missing")) == {}


def test_gallery_memory_limit_on_file_cache_is_normal():
    """The gallery reaches MemoryHigh on the page cache of the clips it sends (seen 17.10.2026: high 828, anon 55 MB)."""
    mb = 2**20
    logs = {**HEALTHY, "memory_events": {"zorcam-nvr-gallery": {"high": 828}},
            "memory_stat": {"zorcam-nvr-gallery": {"anon": 55 * mb, "file": 23 * mb}}}
    level, text = by_area(diagnose.analyze(logs))["Gallery memory"]
    assert level == diagnose.OK and "828" in text and "55 MB" in text
    logs["memory_stat"]["zorcam-nvr-gallery"]["anon"] = 150 * mb
    assert by_area(diagnose.analyze(logs))["Gallery memory"][0] == diagnose.WARN
    assert "Gallery memory" not in by_area(diagnose.analyze(HEALTHY))


def test_gallery_pressure_and_temporary_login_stall_are_distinct_from_restarts():
    services = [f"nvr app.py: gallery watchdog: {event} lan slots=1/96 active=1 oldest_s=10 refused=0 io_some_10s=41.05"
                for event in ("pressure", "slow", "recovered")]
    result = by_area(diagnose.analyze({**HEALTHY, "services": services}))
    assert result["Gallery HTTP"] == (diagnose.WARN, "pressure x1, slow x1, recovered x1")
    assert result["Services"][0] == diagnose.OK
    assert "Gallery HTTP" not in by_area(diagnose.analyze(HEALTHY))


def test_sampled_writes_are_a_lower_bound_not_a_failed_card():
    source = {**HEALTHY, "services": ["nvr daemon.py: slow snapshot write: 2.3 s (rate limited)"]}
    results = diagnose.analyze(source)
    status, summary = by_area(results)["SD card"]
    assert status == diagnose.WARN and "at least 1 slow frame write" in summary
    assert "replace" not in diagnose.verdict(results).lower()
    assert "replace" not in next(row[4] for row in results if row[1] == "SD card").lower()


def test_gallery_diagnostics_show_both_ports_and_no_request_data():
    line = ("2026-12-17T19:50:00+03:00 nvr python3[1]: [2026-12-17T19:50:00] gallery watchdog: slow "
            "lan slots=3/96 active=2 oldest_s=15 refused=0 tunnel slots=96/96 active=91 oldest_s=42 refused=6 "
            "io_some_10s=30.12")
    services = [line, "junk " + line + " debug: /s/private"]
    row, = [r for r in diagnose.analyze({**HEALTHY, "services": services}) if r[1] == "Gallery HTTP"]
    assert row[2] == "slow x1"
    assert row[3][0].endswith("tunnel slots=96/96 active=91 oldest_s=42 refused=6 io_some_10s=30.12")
    assert "/s/private" not in str(row)


def test_history_reads_only_bounded_numeric_metrics(tmp_path):
    import json
    import time
    import gallery_watch
    from unittest.mock import patch

    now = int(time.time())
    bucket = {"hour": now // 3600 * 3600, "writes": 4, "errors": 1, "slow": 2, "max_ms": 3200}
    status = {"camera": "secret", "last_error_msg": "secret", "snapshot_io": {"pending_ms": 1500, "hours": [bucket]}}
    (tmp_path / "zorcam_capture_cam1.json").write_text(json.dumps(status))
    (tmp_path / "zorcam_capture_cam2.json").write_text("{")
    (tmp_path / "zorcam_capture_cam3.json").symlink_to(tmp_path / "zorcam_capture_cam1.json")
    (tmp_path / "zorcam_incident_7.txt").write_text("secret")
    with patch.object(gallery_watch, "INCIDENT_DIR", str(tmp_path)):
        gallery_watch.Watchdog([gallery_watch.Activity("lan", 96)], lambda: False, None, lambda _: None).tick()
    result = "\n".join(diagnose.history(tmp_path))
    assert "secret" not in result and "failed lan slots=" in result
    assert "writes=4 slow=2 errors=1 max_ms=3200" in result and "pending_ms=1500" in result
    assert diagnose.history(tmp_path / "missing") == []


def test_ethernet_tracks_one_outage_per_link_and_boot():
    """[SPEC-003 AC-1] [SPEC-003 AC-4] No device identifiers or raw journal lines."""
    lines = ["2027-01-01T21:48:51+03:00 private kernel: lan78xx usb eth0: Link is Down",
             "2027-01-01T21:48:55+03:00 private kernel: eth0: Link is Down",
             "2027-01-01T21:48:56+03:00 private kernel: wlan0: Link is Up",
             "2027-01-01T21:49:39+03:00 private kernel: lan78xx usb eth0: Link is Up - 1Gbps/Full"]
    row = next(r for r in diagnose.analyze(dict(HEALTHY, kernel=lines)) if r[1] == "Ethernet")
    assert row[0] == diagnose.WARN and "48 s" in str(row) and "21:48:51" in str(row) and "private" not in str(row)
    for boundary in ("-- Boot abc --", "kernel: Linux version 6.18"):
        assert "48 s" not in str(diagnose.ethernet_report([lines[0], boundary, lines[-1]], None))
    now = diagnose.line_time(lines[-1]).timestamp()
    assert "48 s" in str(diagnose.ethernet_report(lines[:1], False, now))
    assert "49 s" in str(diagnose.ethernet_report(lines[:1], False, now + 1))
    assert diagnose.ethernet_report([], None)[0] == diagnose.INFO
    assert diagnose.ethernet_report([], False)[0] == diagnose.WARN
    assert diagnose.ethernet_report([], True)[0] == diagnose.OK


def test_ethernet_in_archive_respects_boot_boundary_and_unknown_dates(tmp_path):
    """[SPEC-003 AC-4] A debug archive must never use today's carrier or span two boots."""
    import io
    import tarfile
    data = {
        "journal-previous-boot.txt": "2027-01-01T10:00:00+03:00 pi kernel: eth0: Link is Down",
        "journal-this-boot.txt": "2027-01-01T10:30:00+03:00 pi kernel: eth0: Link is Up\n"
                                 "2027-01-01T10:31:00+03:00 pi kernel: eth0: Link is Down\n"
                                 "2027-01-01T10:31:45+03:00 pi kernel: eth0: Link is Up",
    }
    path = tmp_path / "debug.tar"
    with tarfile.open(path, "w") as archive:
        for name, value in data.items():
            item = tarfile.TarInfo(name)
            item.size = len(value)
            archive.addfile(item, io.BytesIO(value.encode()))
    row = next(r for r in diagnose.analyze(diagnose.archive_sources(path)) if r[1] == "Ethernet")
    assert "45 s" in str(row) and "1800 s" not in str(row) and "now unknown" in str(row)
    assert "duration unknown" in str(diagnose.ethernet_report(["Jan 01 10:30:00 pi kernel: eth0: Link is Down"], None))
