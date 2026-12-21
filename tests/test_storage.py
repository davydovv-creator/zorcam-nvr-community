"""The recordings disk (app/storage/zorcam_storage.py, run as root): which disks may be used, moving the recordings
from the SD card, requests of the gallery, the state when the disk is gone."""
import errno
import json
import os
from types import SimpleNamespace

import pytest

import zorcam_storage

LSBLK = {"blockdevices": [
    {"name": "mmcblk0", "path": "/dev/mmcblk0", "size": 32000000000, "tran": None, "type": "disk", "children": [
        {"name": "mmcblk0p1", "path": "/dev/mmcblk0p1", "type": "part", "mountpoints": ["/boot/firmware"]},
        {"name": "mmcblk0p2", "path": "/dev/mmcblk0p2", "type": "part", "mountpoints": ["/"]}]},
    {"name": "sda", "path": "/dev/sda", "size": 256000000000, "vendor": "Samsung ", "model": "T7 ", "serial": "S1",
     "tran": "usb", "type": "disk", "mountpoints": [None], "children": [
         {"name": "sda1", "path": "/dev/sda1", "type": "part", "fstype": "ext4", "uuid": "u-1", "label": "zorcam",
          "mountpoints": ["/mnt/zorcam-nvr-disk"]}]},
    {"name": "sdb", "path": "/dev/sdb", "size": 64000000000, "vendor": None, "model": "Flash", "serial": "S2",
     "tran": "usb", "type": "disk", "mountpoints": [None], "children": [
         {"name": "sdb1", "path": "/dev/sdb1", "type": "part", "fstype": "exfat", "uuid": "u-2", "mountpoints": [None]}]},
    {"name": "sdc", "path": "/dev/sdc", "size": 120000000000, "model": "Boot SSD", "tran": "usb", "type": "disk",
     "children": [{"name": "sdc2", "path": "/dev/sdc2", "type": "part", "fstype": "ext4", "uuid": "u-3",
                   "mountpoints": ["/"]}]},
]}


def test_only_usb_disks_without_the_system():
    """The SD card and a USB disk the Pi boots from are never offered; an ext4 disk can be connected as it is."""
    disks = zorcam_storage.usb_disks(LSBLK)
    assert [d["path"] for d in disks] == ["/dev/sda", "/dev/sdb"]
    sda, sdb = disks
    assert sda["model"] == "Samsung T7" and sda["ext4"] == {"path": "/dev/sda1", "uuid": "u-1", "label": "zorcam"}
    assert sda["mounted_here"] and sda["uuids"] == ["u-1"]
    assert sdb["model"] == "Flash" and sdb["ext4"] is None and not sdb["mounted_here"]
    assert zorcam_storage.usb_disks({}) == []


def test_requests_are_checked_again(monkeypatch):
    """A request of the gallery names a disk: here it must be a USB disk without the system, else nothing is run."""
    ran = []
    monkeypatch.setattr(zorcam_storage, "run", lambda cmd, check=True: ran.append(cmd) or "")
    disks = zorcam_storage.usb_disks(LSBLK)
    for path in ("/dev/mmcblk0", "/dev/sdc", "/dev/sdz"):
        with pytest.raises(RuntimeError):
            zorcam_storage.format_disk(path, disks)
    with pytest.raises(RuntimeError):
        zorcam_storage.connect_disk("/dev/sdb", disks)  # exFAT: only formatting
    assert ran == []
    with pytest.raises(RuntimeError):
        zorcam_storage.handle_request({"action": "rm -rf"})


def mp4_box(kind, data):
    return (len(data) + 8).to_bytes(4, "big") + kind + data


def jpeg(body):
    return b"\xff\xd8" + body + b"\xff\xd9"


def test_recordings_move_from_the_sd_card(tmp_path):
    sd, disk = tmp_path / "sd", tmp_path / "disk"
    footage = sd / "cam1_videos"
    footage.mkdir(parents=True)
    (sd / "cam1").mkdir()
    (footage / "c.mp4.part").write_bytes(b"unfinished")
    (footage / "d.failed").touch()
    clip = footage / "b.mp4"
    video = mp4_box(b"ftyp", b"isom\x00\x00\x02\x00") + mp4_box(b"moov", b"metadata") + mp4_box(b"mdat", b"video")
    clip.write_bytes(video)
    os.utime(clip, ns=(1234567899876543210, 1234567899876543210))
    secret = tmp_path / "shadow"
    secret.write_bytes(b"secret")
    (sd / "cam1" / "link.jpg").symlink_to(secret)
    (sd / "evil").symlink_to(tmp_path, target_is_directory=True)
    os.mkfifo(sd / "cam1" / "fifo.jpg")

    assert zorcam_storage.move_tree(str(sd), str(disk)) == 2
    assert (disk / "cam1_videos" / "d.failed").read_bytes() == b""
    assert not (footage / "d.failed").exists()
    copied = disk / "cam1_videos" / "b.mp4"
    assert copied.read_bytes() == video
    assert copied.stat().st_mtime_ns == 1234567899876543210
    assert not clip.exists() and (footage / "c.mp4.part").exists()
    assert not (disk / "cam1" / "link.jpg").exists() and not (disk / "evil").exists()
    assert not (disk / "cam1" / "fifo.jpg").exists()


def test_truncated_mp4_with_final_name_is_retained(tmp_path):
    sd, disk = tmp_path / "sd", tmp_path / "disk"
    sd.mkdir()
    video = mp4_box(b"ftyp", b"isom\x00\x00\x02\x00") + mp4_box(b"moov", b"metadata") + mp4_box(b"mdat", b"video")
    damaged = sd / "broken.mp4"
    damaged.write_bytes(video[:-1])
    (sd / "a.jpg").write_bytes(jpeg(b"frame"))

    with pytest.raises(zorcam_storage.ArchiveConflict, match="incomplete MP4"):
        zorcam_storage.move_tree(str(sd), str(disk))

    assert damaged.read_bytes() == video[:-1]
    assert not (disk / damaged.name).exists()
    assert (disk / "a.jpg").read_bytes() == jpeg(b"frame")


@pytest.mark.parametrize("damaged_jpeg", [jpeg(b"frame")[:-2], jpeg(b"frame")[2:]])
def test_incomplete_jpeg_with_final_name_is_retained(tmp_path, damaged_jpeg):
    sd, disk = tmp_path / "sd", tmp_path / "disk"
    sd.mkdir()
    damaged = sd / "broken.jpg"
    damaged.write_bytes(damaged_jpeg)
    (sd / "a.jpg").write_bytes(jpeg(b"frame"))

    with pytest.raises(zorcam_storage.ArchiveConflict, match="incomplete JPEG"):
        zorcam_storage.move_tree(str(sd), str(disk))

    assert damaged.read_bytes() == damaged_jpeg
    assert not (disk / damaged.name).exists()
    assert (disk / "a.jpg").read_bytes() == jpeg(b"frame")


@pytest.mark.parametrize("collision", ["different bytes", "symlink", "directory"])
def test_conflicting_destination_keeps_the_sd_copy(tmp_path, collision):
    sd, disk = tmp_path / "sd", tmp_path / "disk"
    sd.mkdir()
    disk.mkdir()
    source = sd / "same.jpg"
    source.write_bytes(jpeg(b"new"))
    (sd / "other.jpg").write_bytes(jpeg(b"another recording"))
    target = disk / "same.jpg"
    if collision == "different bytes":
        target.write_bytes(jpeg(b"old"))
        mtime = source.stat().st_mtime_ns
        os.utime(target, ns=(mtime, mtime))
    elif collision == "symlink":
        target.symlink_to(source)
    else:
        target.mkdir()

    with pytest.raises(RuntimeError, match="conflict"):
        zorcam_storage.move_tree(str(sd), str(disk))

    assert source.read_bytes() == jpeg(b"new")
    assert (disk / "other.jpg").read_bytes() == jpeg(b"another recording")
    if collision == "different bytes":
        assert target.read_bytes() == jpeg(b"old")
    elif collision == "symlink":
        assert target.is_symlink()
    else:
        assert target.is_dir()


def test_link_in_place_of_destination_folder_is_rejected(tmp_path):
    sd, disk = tmp_path / "sd", tmp_path / "disk"
    (sd / "cam1").mkdir(parents=True)
    (sd / "cam1" / "a.jpg").write_bytes(jpeg(b"a"))
    disk.mkdir()
    (disk / "cam1").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(RuntimeError):
        zorcam_storage.move_tree(str(sd), str(disk))
    assert (sd / "cam1" / "a.jpg").exists()
    assert not (tmp_path / "a.jpg").exists()


@pytest.mark.parametrize("failure", ["disk full", "copy incomplete", "file sync", "directory sync"])
def test_failed_copy_is_retried_without_losing_source(tmp_path, monkeypatch, failure):
    sd, disk = tmp_path / "sd", tmp_path / "disk"
    (sd / "cam1").mkdir(parents=True)
    source = sd / "cam1" / "a.jpg"
    source.write_bytes(jpeg(b"complete"))
    target = disk / "cam1" / "a.jpg"
    fsync = os.fsync

    def incomplete_copy(fin, fout, length):
        fout.write(fin.read(3))
        if failure == "disk full":
            raise OSError(errno.ENOSPC, "disk full")

    def fail_sync(fd):
        if (failure == "file sync" and os.fstat(fd).st_size == len(jpeg(b"complete"))
                or failure == "directory sync" and target.exists()):
            raise OSError(errno.EIO, "sync failed")
        fsync(fd)

    with monkeypatch.context() as patch:
        if failure in ("disk full", "copy incomplete"):
            patch.setattr(zorcam_storage.shutil, "copyfileobj", incomplete_copy)
        else:
            patch.setattr(zorcam_storage.os, "fsync", fail_sync)
        with pytest.raises((OSError, RuntimeError)):
            zorcam_storage.move_tree(str(sd), str(disk))

    assert source.read_bytes() == jpeg(b"complete")
    if failure == "directory sync":
        assert target.read_bytes() == jpeg(b"complete")
    else:
        assert not target.exists()
    zorcam_storage.move_tree(str(sd), str(disk))
    assert target.read_bytes() == jpeg(b"complete")
    assert not source.exists()


def test_destination_created_during_transfer_is_preserved(tmp_path, monkeypatch):
    sd, disk = tmp_path / "sd", tmp_path / "disk"
    sd.mkdir()
    source = sd / "a.jpg"
    source.write_bytes(jpeg(b"source"))
    destination = disk / "a.jpg"
    copyfileobj = zorcam_storage.shutil.copyfileobj

    def copy_and_create_destination(fin, fout, length):
        copyfileobj(fin, fout, length)
        destination.write_bytes(jpeg(b"another recording"))

    monkeypatch.setattr(zorcam_storage.shutil, "copyfileobj", copy_and_create_destination)
    with pytest.raises(RuntimeError, match="conflict"):
        zorcam_storage.move_tree(str(sd), str(disk))
    assert source.read_bytes() == jpeg(b"source")
    assert destination.read_bytes() == jpeg(b"another recording")


def test_replaced_source_is_preserved(tmp_path, monkeypatch):
    sd, disk = tmp_path / "sd", tmp_path / "disk"
    sd.mkdir()
    source = sd / "a.jpg"
    source.write_bytes(jpeg(b"old source"))
    copyfileobj = zorcam_storage.shutil.copyfileobj

    def copy_and_replace_source(fin, fout, length):
        copyfileobj(fin, fout, length)
        source.rename(sd / "old.jpg.part")
        source.write_bytes(jpeg(b"new source"))

    monkeypatch.setattr(zorcam_storage.shutil, "copyfileobj", copy_and_replace_source)
    with pytest.raises(RuntimeError):
        zorcam_storage.move_tree(str(sd), str(disk))
    assert source.read_bytes() == jpeg(b"new source")
    assert (sd / "old.jpg.part").read_bytes() == jpeg(b"old source")


def test_state_files_are_not_written_through_links(tmp_path):
    target = tmp_path / "victim"
    target.write_text("keep")
    path = tmp_path / "state.json"
    (tmp_path / f"state.json.{__import__('os').getpid()}.tmp").symlink_to(target)
    zorcam_storage.write_json(str(path), {"a": 1})
    assert target.read_text() == "keep" and json.loads(path.read_text()) == {"a": 1}
    link = tmp_path / "request.json"
    link.symlink_to(path)
    assert zorcam_storage.read_json(str(link)) is None


def test_a_missing_disk_means_the_sd_card(tmp_path, monkeypatch):
    """No disk chosen: the SD card. A chosen disk that is gone: state "missing" (the gallery shows the problem) and,
    if it was unplugged while connected, the folder is freed so that the recordings go to the SD card."""
    monkeypatch.setattr(zorcam_storage, "DISK_FILE", str(tmp_path / "disk.json"))
    monkeypatch.setattr(zorcam_storage, "STATE_FILE", str(tmp_path / "state.json"))
    monkeypatch.setattr(zorcam_storage, "SD_VIEW", str(tmp_path / "sd"))
    ran = []
    monkeypatch.setattr(zorcam_storage, "run", lambda cmd, check=True: ran.append(cmd) or "")
    zorcam_storage.check()
    assert json.loads((tmp_path / "state.json").read_text())["phase"] == "sd" and ran == []
    zorcam_storage.write_json(str(tmp_path / "disk.json"), {"uuid": "u-1", "model": "T7", "size": 1, "serial": ""})
    monkeypatch.setattr(zorcam_storage, "disk_present", lambda uuid: False)
    monkeypatch.setattr(zorcam_storage, "is_mount", lambda path: path == zorcam_storage.RECORDINGS)
    zorcam_storage.check()
    assert json.loads((tmp_path / "state.json").read_text())["phase"] == "missing"
    assert ["umount", "-l", zorcam_storage.RECORDINGS] in ran
    before = (tmp_path / "state.json").stat().st_mtime_ns
    zorcam_storage.check()  # the same state is not written again (no SD write every minute)
    assert (tmp_path / "state.json").stat().st_mtime_ns == before


def fake_mounts(monkeypatch, mounted):
    """mounted: the set of mount points; the `mount` command adds to it."""
    ran = []

    def run(cmd, check=True):
        ran.append(cmd)
        if cmd[0] == "mount":
            mounted.add(cmd[-1])
        elif cmd[0] == "umount":
            mounted.discard(cmd[-1])
        return ""
    monkeypatch.setattr(zorcam_storage, "run", run)
    monkeypatch.setattr(zorcam_storage, "is_mount", lambda path: path in mounted)
    return ran


def test_the_disk_is_mounted_without_devices_setuid_and_exec(tmp_path, monkeypatch):
    """A disk prepared by somebody else may hold a device file of the SD card or a setuid program: the disk and the
    recordings folder on top of the SD card are mounted with nodev,nosuid,noexec."""
    monkeypatch.setattr(zorcam_storage, "MOUNT", str(tmp_path / "disk"))
    monkeypatch.setattr(zorcam_storage, "RECORDINGS", str(tmp_path / "recordings"))
    monkeypatch.setattr(zorcam_storage, "SD_VIEW", str(tmp_path / "sd"))
    monkeypatch.setattr(zorcam_storage, "svc_ids", lambda user=None: None)
    monkeypatch.setattr(zorcam_storage, "recordings_device", lambda disk: tmp_path.stat().st_dev)
    monkeypatch.setattr(zorcam_storage, "set_state", lambda *a, **k: None)
    (tmp_path / "recordings").mkdir()
    mounted = set()
    ran = fake_mounts(monkeypatch, mounted)
    monkeypatch.setattr(zorcam_storage, "is_mount", lambda path: path in mounted and path != str(tmp_path / "sd"))
    zorcam_storage.attach({"uuid": "u-1", "model": "T7"})
    disk_mount = next(c for c in ran if c[:2] == ["mount", "-o"] and "UUID=u-1" in c)
    assert {"nodev", "nosuid", "noexec"} <= set(disk_mount[2].split(","))
    assert ["mount", "-o", "remount,bind,nodev,nosuid,noexec", str(tmp_path / "recordings")] in ran
    assert ran.index(["mount", "--bind", str(tmp_path / "disk" / "recordings"), str(tmp_path / "recordings")]) \
        < ran.index(["mount", "-o", "remount,bind,nodev,nosuid,noexec", str(tmp_path / "recordings")])
    del ran[:]
    zorcam_storage.attach({"uuid": "u-1", "model": "T7"})  # the check every minute: both mounted, nothing to do
    assert ran == []


def test_existing_recordings_mount_is_checked_even_after_the_migration(tmp_path, monkeypatch):
    mount = tmp_path / "disk"
    recordings = tmp_path / "recordings"
    mount.mkdir()
    recordings.mkdir()
    device = mount.stat().st_dev
    monkeypatch.setattr(zorcam_storage, "MOUNT", str(mount))
    monkeypatch.setattr(zorcam_storage, "RECORDINGS", str(recordings))
    monkeypatch.setattr(zorcam_storage, "SD_VIEW", str(tmp_path / "sd"))
    monkeypatch.setattr(zorcam_storage, "recordings_device", lambda disk: device)
    ran = fake_mounts(monkeypatch, {str(mount), str(recordings)})
    real_stat = os.stat

    def stat_mounts(path, *args, **kwargs):
        if path == str(recordings):
            return SimpleNamespace(st_dev=device + 1)
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(zorcam_storage.os, "stat", stat_mounts)
    with pytest.raises(RuntimeError, match="unexpected device"):
        zorcam_storage.attach({"uuid": "u-1", "model": "T7"})
    assert not ran


def test_failed_migration_retains_the_sd_view_and_retries(tmp_path, monkeypatch):
    state_dir = tmp_path / "state"
    disk_path = tmp_path / "disk"
    recordings = tmp_path / "recordings"
    sd_view = tmp_path / "sd"
    monkeypatch.setattr(zorcam_storage, "ROOT_DIR", str(state_dir))
    monkeypatch.setattr(zorcam_storage, "STATE_FILE", str(state_dir / "state.json"))
    monkeypatch.setattr(zorcam_storage, "DISK_FILE", str(state_dir / "disk.json"))
    monkeypatch.setattr(zorcam_storage, "REQUEST_FILE", str(tmp_path / "request.json"))
    monkeypatch.setattr(zorcam_storage, "MOUNT", str(disk_path))
    monkeypatch.setattr(zorcam_storage, "RECORDINGS", str(recordings))
    monkeypatch.setattr(zorcam_storage, "SD_VIEW", str(sd_view))
    monkeypatch.setattr(zorcam_storage, "svc_ids", lambda: None)
    monkeypatch.setattr(zorcam_storage, "disk_present", lambda uuid: True)
    monkeypatch.setattr(zorcam_storage, "recordings_device", lambda disk: recordings.stat().st_dev)
    monkeypatch.setattr(zorcam_storage.sys, "argv", ["zorcam_storage.py", "run"])
    state_dir.mkdir()
    recordings.mkdir()
    zorcam_storage.write_json(zorcam_storage.DISK_FILE, {"uuid": "u-1", "model": "T7"})
    mounted = set()
    ran = fake_mounts(monkeypatch, mounted)
    transfers = []

    def migrate(src, dst, ids, *, device):
        transfers.append((src, dst))
        if len(transfers) == 1:
            raise zorcam_storage.ArchiveConflict("Archive conflict at 'cam1/a.jpg'")
        return 1

    monkeypatch.setattr(zorcam_storage, "move_tree", migrate)
    assert zorcam_storage.main() == 0
    assert ["systemctl", "--no-block", "try-restart", "zorcam-nvr-capture"] in ran
    assert str(sd_view) in mounted and str(recordings) in mounted
    assert transfers == []

    ran.clear()
    assert zorcam_storage.main() == 1
    state = zorcam_storage.read_json(zorcam_storage.STATE_FILE)
    assert state["phase"] == "error" and "conflict" in state["message"]
    assert str(sd_view) in mounted and str(recordings) in mounted
    assert ran == []

    assert zorcam_storage.main() == 0
    assert transfers == [(str(sd_view), str(disk_path / "recordings"))] * 2
    assert ran == [["umount", str(sd_view)]]
    assert zorcam_storage.read_json(zorcam_storage.STATE_FILE)["phase"] == "disk"


def test_retries_archive_staging_after_an_interruption(tmp_path):
    sd, disk = tmp_path / "sd", tmp_path / "disk"
    sd.mkdir()
    source = sd / "a.jpg"
    source.write_bytes(jpeg(b"complete"))
    staging = disk / zorcam_storage.STAGING_DIR
    staging.mkdir(mode=0o700, parents=True)
    (staging / zorcam_storage.STAGED_FILE).write_bytes(b"cut short")

    assert zorcam_storage.move_tree(str(sd), str(disk)) == 1
    assert (disk / "a.jpg").read_bytes() == jpeg(b"complete")
    assert not list(staging.iterdir()) and not source.exists()


def test_source_is_retained_if_the_destination_is_on_the_wrong_device(tmp_path):
    sd, disk = tmp_path / "sd", tmp_path / "disk"
    sd.mkdir()
    source = sd / "a.jpg"
    source.write_bytes(jpeg(b"source"))
    with pytest.raises(RuntimeError, match="no longer mounted"):
        zorcam_storage.move_tree(str(sd), str(disk), device=tmp_path.stat().st_dev + 1)
    assert source.read_bytes() == jpeg(b"source")
    assert not disk.exists()


def test_disks_are_listed_without_the_device_nodes():
    """The gallery runs with PrivateDevices: lsblk reads /sys, but may find no node in /dev and leave PATH empty."""
    bare = json.loads(json.dumps(LSBLK))
    for dev in bare["blockdevices"]:
        dev.pop("path", None)
        for part in dev.get("children") or []:
            part.pop("path", None)
    assert zorcam_storage.usb_disks(bare) == zorcam_storage.usb_disks(LSBLK)
