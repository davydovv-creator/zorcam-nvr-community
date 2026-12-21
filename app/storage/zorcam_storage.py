#!/usr/bin/env python3
"""Записи на USB-диск (сервис zorcam-nvr-storage, от root).

Диск форматируется в ext4 и монтируется в /mnt/zorcam-nvr-disk; его папка recordings подключается (bind) поверх
/var/lib/zorcam-nvr/recordings — детектор и галерея пишут и читают там же, где всегда. Диска нет (выдернули,
отказал) — записи идут в ту же папку на SD-карте; диск вернулся —
сервис сам подключает его и переносит накопленное на SD. Галерея показывает проблему «Диск для записей».

Запускается раз в минуту (таймер), при загрузке — до детектора и галереи, и по заявке галереи (path-юнит):
галерея без прав root только кладёт заявку в /var/lib/zorcam-nvr/storage/request.json, здесь она проверяется
заново — форматируется только USB-диск, на котором нет системы. Что выбрано и что сейчас (disk.json, state.json) —
в папке root (/var/lib/zorcam-nvr-storage): сервисы zorcam-nvr её только читают. Всё, что может подложить
zorcam-nvr (ссылки в записях, в заявке), root не открывает по ссылке.

    zorcam_storage.py run       # заявка (если есть) и проверка подключения
    zorcam_storage.py list      # USB-диски, JSON
"""
import fcntl
import json
import os
import pwd
import shutil
import stat
import subprocess
import sys
import time
from contextlib import contextmanager

sys.path.insert(1, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "common"))
from zorcam_media import complete_mp4  # noqa: E402

STATE_DIR = os.environ.get("ZORCAM_STATE_DIR", "/var/lib/zorcam-nvr")
ROOT_DIR = os.environ.get("ZORCAM_STORAGE_DIR", "/var/lib/zorcam-nvr-storage")  # root:zorcam-nvr 750
DISK_FILE = os.path.join(ROOT_DIR, "disk.json")  # какой диск выбран: uuid, модель, размер
STATE_FILE = os.path.join(ROOT_DIR, "state.json")  # что сейчас: для галереи
STORAGE_DIR = os.path.join(STATE_DIR, "storage")  # zorcam-nvr: сюда галерея кладёт заявку
REQUEST_FILE = os.path.join(STORAGE_DIR, "request.json")  # заявка галереи: use, connect (диск) или forget
RECORDINGS = os.path.join(STATE_DIR, "recordings")
MOUNT = os.environ.get("ZORCAM_STORAGE_MOUNT", "/mnt/zorcam-nvr-disk")
SD_VIEW = "/run/zorcam-nvr-sd-recordings"  # папка записей на SD, пока поверх неё подключён диск: перенос
SVC_USER = "zorcam-nvr"
SYSTEM_MOUNTS = ("/", "/boot", "/boot/firmware")  # диск с такой точкой монтирования — системный, не трогать
# Диск подготовить мог кто угодно: ext4 с файлом устройства, указывающим на SD-карту, дал бы пользователю zorcam-nvr
# сырой доступ к ней (а setuid-файл — права root), поэтому ни устройств, ни setuid, ни запуска файлов на нём нет
SAFE_FLAGS = ("nodev", "nosuid", "noexec")
LSBLK = ["lsblk", "-J", "-b", "-o", "NAME,PATH,SIZE,MODEL,VENDOR,SERIAL,TRAN,TYPE,UUID,FSTYPE,LABEL,MOUNTPOINTS"]


def log(msg):
    sys.stdout.write(msg + "\n")
    sys.stdout.flush()


def run(cmd, check=True):
    """Команда; check=False — необязательный шаг: его ошибка (и отсутствие самой программы) не останавливает."""
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    except FileNotFoundError:
        if check:
            raise RuntimeError(f"{cmd[0]} is not installed") from None
        return ""
    if check and p.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd)}: {(p.stderr or p.stdout).strip()[-300:]}")
    return p.stdout


def read_json(path):
    """JSON-файл; ссылка (её мог подложить zorcam-nvr) не открывается."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def write_json(path, data, mode=0o644):
    """Через временный файл: создаётся заново (O_EXCL), не по ссылке, права — у открытого файла."""
    tmp = f"{path}.{os.getpid()}.tmp"
    try:
        os.unlink(tmp)
    except OSError:
        pass
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        os.fchmod(f.fileno(), mode)
        json.dump(data, f)
    os.replace(tmp, path)


def mountpoints(dev):
    return [m for m in (dev.get("mountpoints") or []) if m]


def usb_disks(lsblk_json):
    """USB-диски из вывода lsblk: целиком диск (TYPE disk, TRAN usb), без системных разделов (/, /boot) — Pi может
    загружаться и с USB. Мы сами смонтированный диск тоже в списке (mounted_here)."""
    disks = []
    for dev in (lsblk_json or {}).get("blockdevices", []):
        # у сервиса галереи /dev закрыт (PrivateDevices): lsblk может не дать PATH — имя узла берём из NAME
        dev = {**dev, "path": dev.get("path") or f"/dev/{dev.get('name', '')}",
               "children": [{**p, "path": p.get("path") or f"/dev/{p.get('name', '')}"} for p in dev.get("children") or []]}
        if dev.get("type") != "disk" or (dev.get("tran") or "") != "usb":
            continue
        parts = [dev] + list(dev.get("children") or [])
        mounts = [m for p in parts for m in mountpoints(p)]
        if any(m in SYSTEM_MOUNTS for m in mounts):
            continue
        disks.append({"path": dev["path"], "size": int(dev.get("size") or 0),
                      "model": " ".join(x for x in ((dev.get("vendor") or "").strip(), (dev.get("model") or "").strip())
                                        if x) or dev["name"],
                      "serial": (dev.get("serial") or "").strip(),
                      "uuids": [p["uuid"] for p in parts if p.get("uuid")],
                      # раздел ext4 (диск уже готовили для записей, в том числе на другой Zorcam): подключается
                      # без форматирования
                      "ext4": next(({"path": p["path"], "uuid": p["uuid"], "label": p.get("label") or ""}
                                    for p in parts if p.get("fstype") == "ext4" and p.get("uuid")), None),
                      "mounted_here": MOUNT in mounts})
    return disks


def list_disks():
    return usb_disks(json.loads(run(LSBLK)))


def set_state(phase, message="", **extra):
    """Состояние для галереи; то же самое не переписывается (проверка раз в минуту — не запись на SD каждую минуту)."""
    state = {"phase": phase, "message": message, **extra}
    old = read_json(STATE_FILE) or {}
    old.pop("time", None)
    if old != state:
        write_json(STATE_FILE, {**state, "time": time.time()})


def is_mount(path):
    return os.path.ismount(path)


def disk_present(uuid):
    return os.path.exists(f"/dev/disk/by-uuid/{uuid}")


def svc_ids(user=SVC_USER):
    try:
        pw = pwd.getpwnam(user)
        return pw.pw_uid, pw.pw_gid
    except KeyError:
        return None


def safe_dir(path, ids):
    """Папка для записей на диске: создать, если нет; ссылка (её мог подложить zorcam-nvr) — отказ."""
    try:
        os.mkdir(path, 0o750)
        if ids:
            os.lchown(path, *ids)
    except FileExistsError:
        pass
    if not stat.S_ISDIR(os.lstat(path).st_mode):
        raise RuntimeError(f"{path} is not a folder")


DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
ARCHIVE_BLOCK = 1 << 20
STAGING_DIR = ".zorcam-transfer"
STAGED_FILE = "recording.part"
RESTART_CAPTURE = ["systemctl", "--no-block", "try-restart", "zorcam-nvr-capture"]


class ArchiveConflict(RuntimeError):
    """The source and destination need to be kept as separate copies."""


@contextmanager
def archive_dir(path, parent=None, *, create=False, ids=None):
    if create:
        try:
            os.mkdir(path, 0o750, dir_fd=parent)
        except FileExistsError:
            pass
        else:
            if ids:
                os.chown(path, *ids, dir_fd=parent, follow_symlinks=False)
        if parent is not None:
            os.fsync(parent)
    try:
        fd = os.open(path, DIRECTORY_FLAGS, dir_fd=parent)
    except NotADirectoryError as exc:
        raise RuntimeError(f"Archive directory {path!r} is unsafe") from exc
    try:
        yield fd
    finally:
        os.close(fd)


def archive_stat(fd, name):
    return os.stat(name, dir_fd=fd, follow_symlinks=False)


def file_version(st):
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def matching_content(source, copy, original):
    st = os.fstat(copy.fileno())
    if not stat.S_ISREG(st.st_mode) or st.st_size != original.st_size or st.st_mtime_ns != original.st_mtime_ns:
        return False
    source.seek(0)
    copy.seek(0)
    while True:
        block = source.read(ARCHIVE_BLOCK)
        if block != copy.read(ARCHIVE_BLOCK):
            return False
        if not block:
            return True


def verify_existing(source, original, target, name, conflict):
    try:
        if not stat.S_ISREG(archive_stat(target, name).st_mode):
            raise conflict
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=target)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise conflict from exc
    with os.fdopen(fd, "rb") as copy:
        before = os.fstat(fd)
        if before.st_dev != os.fstat(target).st_dev or not matching_content(source, copy, original):
            raise conflict
        os.fsync(fd)
        if file_version(before) != file_version(archive_stat(target, name)):
            raise conflict
        return before


def publish_copy(source, original, target, staging, name, relative, ids):
    fd = os.open(STAGED_FILE, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=staging)
    with os.fdopen(fd, "w+b") as copy:
        try:
            shutil.copyfileobj(source, copy, ARCHIVE_BLOCK)
            copy.flush()
            if ids:
                os.fchown(fd, *ids)
            os.fchmod(fd, stat.S_IMODE(original.st_mode) & 0o777)
            os.utime(fd, ns=(original.st_atime_ns, original.st_mtime_ns))
            os.fsync(fd)
            if (not matching_content(source, copy, original)
                    or file_version(original) != file_version(os.fstat(source.fileno()))):
                raise RuntimeError(f"Archive copy verification failed for {relative!r}")
            os.link(STAGED_FILE, name, src_dir_fd=staging, dst_dir_fd=target, follow_symlinks=False)
        finally:
            os.unlink(STAGED_FILE, dir_fd=staging)
        return os.fstat(fd)


def complete_jpeg(source, size):
    """Check JPEG boundary markers on the open source without decoding it."""
    if size < 4:
        return False
    try:
        if source.read(2) != b"\xff\xd8":
            return False
        source.seek(size - 2)
        return source.read(2) == b"\xff\xd9"
    finally:
        source.seek(0)


def move_file(src, target, staging, name, relative, ids):
    original = archive_stat(src, name)
    if not stat.S_ISREG(original.st_mode):
        return False
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=src)
    with os.fdopen(fd, "rb") as source:
        if file_version(original) != file_version(os.fstat(fd)):
            raise RuntimeError(f"Archive source changed during transfer: {relative!r}")
        suffix = os.path.splitext(name)[1].lower()
        if suffix == ".mp4" and not complete_mp4(source):
            raise ArchiveConflict(f"Archive conflict at {relative!r}; the incomplete MP4 was kept on the SD card")
        if suffix in (".jpg", ".jpeg") and not complete_jpeg(source, original.st_size):
            raise ArchiveConflict(f"Archive conflict at {relative!r}; the incomplete JPEG was kept on the SD card")
        conflict = ArchiveConflict(f"Archive conflict at {relative!r}; the SD copy was kept")
        try:
            published = verify_existing(source, original, target, name, conflict)
        except FileNotFoundError:
            try:
                published = publish_copy(source, original, target, staging, name, relative, ids)
            except FileExistsError:
                published = verify_existing(source, original, target, name, conflict)
        os.fsync(target)
        if os.path.samestat(original, published) or file_version(published) != file_version(archive_stat(target, name)):
            raise conflict
        if file_version(original) != file_version(archive_stat(src, name)):
            raise RuntimeError(f"Archive source changed during transfer: {relative!r}")
        os.unlink(name, dir_fd=src)
        return True


def move_archive_dir(src, dst, staging, relative, ids, conflicts):
    moved = 0
    with os.scandir(src) as entries:
        for entry in entries:
            name = entry.name
            if name.endswith(".part"):
                continue
            path = os.path.join(relative, name)
            try:
                if entry.is_dir(follow_symlinks=False):
                    if name == STAGING_DIR and not relative:
                        raise ArchiveConflict(f"Archive conflict at {path!r}; the SD directory was kept")
                    with archive_dir(name, src) as subtree, archive_dir(name, dst, create=True, ids=ids) as target:
                        moved += move_archive_dir(subtree, target, staging, path, ids, conflicts)
                elif entry.is_file(follow_symlinks=False):
                    moved += move_file(src, dst, staging, name, path, ids)
            except ArchiveConflict as exc:
                if not conflicts:
                    conflicts.append(exc)
    return moved


def move_tree(src, dst, ids=None, *, device=None):
    """Move completed files after a verified copy is durable on the selected disk."""
    parent, name = os.path.split(dst)
    with archive_dir(src) as source, archive_dir(parent or ".") as parent_fd:
        if device is not None and os.fstat(parent_fd).st_dev != device:
            raise RuntimeError("The selected recordings disk is no longer mounted")
        with archive_dir(name, parent_fd, create=True, ids=ids) as target:
            target_device = os.fstat(target).st_dev
            if target_device != os.fstat(parent_fd).st_dev or (device is not None and os.fstat(source).st_dev == device):
                raise RuntimeError("The recordings directory is on an unexpected device")
            try:
                os.mkdir(STAGING_DIR, 0o700, dir_fd=target)
            except FileExistsError:
                pass
            with archive_dir(STAGING_DIR, target) as staging:
                info = os.fstat(staging)
                if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700 or info.st_dev != target_device:
                    raise RuntimeError("The archive staging directory is unsafe")
                fcntl.flock(staging, fcntl.LOCK_EX | fcntl.LOCK_NB)
                try:
                    os.unlink(STAGED_FILE, dir_fd=staging)
                except FileNotFoundError:
                    pass
                conflicts = []
                moved = move_archive_dir(source, target, staging, "", ids, conflicts)
                if conflicts:
                    raise conflicts[0]
                return moved


def plain_dir(path):
    """Папка, а не ссылка: поверх ссылки root смонтировал бы диск куда она указывает."""
    return stat.S_ISDIR(os.lstat(path).st_mode)


def unmount_sd_view():
    if is_mount(SD_VIEW):
        run(["umount", SD_VIEW])
    try:
        os.rmdir(SD_VIEW)
    except FileNotFoundError:
        pass


def recordings_device(disk):
    return os.stat(f"/dev/disk/by-uuid/{disk['uuid']}").st_rdev


def attach(disk):
    """Switch recording immediately and move the SD archive on a subsequent check."""
    if not is_mount(MOUNT):
        os.makedirs(MOUNT, exist_ok=True)
        run(["mount", "-o", "noatime,commit=60," + ",".join(SAFE_FLAGS), f"UUID={disk['uuid']}", MOUNT])
        log(f"mounted the disk {disk['model']} at {MOUNT}")
    device = recordings_device(disk)
    if os.stat(MOUNT).st_dev != device:
        raise RuntimeError("The selected recordings disk is no longer mounted")
    on_disk = os.path.join(MOUNT, "recordings")
    if is_mount(RECORDINGS):
        if os.stat(RECORDINGS).st_dev != device:
            raise RuntimeError("The recordings directory is on an unexpected device")
        if not is_mount(SD_VIEW):
            return 0
        if (read_json(STATE_FILE) or {}).get("phase") != "error":
            set_state("moving", disk=disk)
        moved = move_tree(SD_VIEW, on_disk, svc_ids(), device=device)
        unmount_sd_view()
        if moved:
            log(f"moved {moved} files from the SD card to the disk")
        return moved
    if not plain_dir(RECORDINGS):
        raise RuntimeError(f"{RECORDINGS} is not a folder")
    safe_dir(on_disk, svc_ids())
    os.makedirs(SD_VIEW, exist_ok=True)
    if not is_mount(SD_VIEW):
        run(["mount", "--bind", RECORDINGS, SD_VIEW])
    run(["mount", "--bind", on_disk, RECORDINGS])
    try:
        run(["mount", "-o", "remount,bind," + ",".join(SAFE_FLAGS), RECORDINGS])
    except (RuntimeError, OSError, subprocess.SubprocessError):
        run(["umount", "-l", RECORDINGS], check=False)
        raise
    run(RESTART_CAPTURE, check=False)
    log(f"recordings are on the disk now ({on_disk})")
    return 0


def detach():
    """Перестать писать на диск: отключить его от папки записей и размонтировать; записи на диске остаются, новые
    идут на SD."""
    unmount_sd_view()
    if is_mount(RECORDINGS):
        run(["umount", RECORDINGS])
    if is_mount(MOUNT):
        run(["umount", MOUNT])
    run(RESTART_CAPTURE, check=False)


def format_disk(path, disks):
    """Один раздел ext4 на весь диск. path — только из списка USB-дисков (заново по lsblk, не из заявки)."""
    disk = next((d for d in disks if d["path"] == path), None)
    if disk is None:
        raise RuntimeError(f"{path} is not a USB disk without the system")
    if disk["mounted_here"]:
        detach()
    for dev in json.loads(run(LSBLK)).get("blockdevices", []):  # смонтированное системой (автомонтирование) — снять
        if dev.get("path") == path:
            for part in dev.get("children") or []:
                for m in mountpoints(part):
                    run(["umount", m], check=False)
    run(["wipefs", "-a", path])
    p = subprocess.run(["sfdisk", "--quiet", path], input="label: dos\ntype=83\n", capture_output=True, text=True,
                       timeout=120)
    if p.returncode != 0:
        raise RuntimeError(f"sfdisk {path}: {p.stderr.strip()[-300:]}")
    run(["blockdev", "--rereadpt", path], check=False)
    part = None
    for _ in range(15):  # раздел появляется не сразу: ядро перечитывает таблицу, udev создаёт устройство
        run(["udevadm", "settle"], check=False)
        part = next((p["path"] for d in json.loads(run(LSBLK)).get("blockdevices", []) if d.get("path") == path
                     for p in d.get("children") or []), None)
        if part and os.path.exists(part):
            break
        time.sleep(1)
    if not part:
        raise RuntimeError(f"no partition on {path} after partitioning")
    run(["mkfs.ext4", "-F", "-q", "-L", "zorcam", "-m", "0", part])
    run(["udevadm", "settle"], check=False)
    uuid = run(["blkid", "-s", "UUID", "-o", "value", part]).strip()
    if not uuid:
        raise RuntimeError(f"no UUID of {part}")
    return {"uuid": uuid, "model": disk["model"], "size": disk["size"], "serial": disk["serial"]}


def connect_disk(path, disks):
    """Подключить без форматирования: только USB-диск без системы и только его раздел ext4."""
    disk = next((d for d in disks if d["path"] == path), None)
    if disk is None or not disk["ext4"]:
        raise RuntimeError(f"{path} is not a USB disk with an ext4 partition")
    for dev in json.loads(run(LSBLK)).get("blockdevices", []):  # смонтированное системой (автомонтирование) — снять
        if dev.get("path") == path:
            for part in dev.get("children") or []:
                for m in mountpoints(part):
                    if m != MOUNT:
                        run(["umount", m], check=False)
    return {"uuid": disk["ext4"]["uuid"], "model": disk["model"], "size": disk["size"], "serial": disk["serial"]}


def handle_request(req):
    action = (req or {}).get("action")
    if action == "connect":
        if read_json(DISK_FILE):
            detach()
        disk = connect_disk(req.get("disk"), list_disks())
        write_json(DISK_FILE, disk)
        log(f"the disk {disk['model']} (UUID {disk['uuid']}) is connected for the recordings, not formatted "
            f"(asked by {req.get('user', '?')})")
    elif action == "use":
        if read_json(DISK_FILE):
            detach()
        set_state("formatting", disk={"path": req.get("disk")})
        log(f"formatting {req.get('disk')} for the recordings (asked by {req.get('user', '?')})")
        disk = format_disk(req.get("disk"), list_disks())
        write_json(DISK_FILE, disk)
        log(f"the disk {disk['model']} (UUID {disk['uuid']}) is for the recordings now")
    elif action == "forget":
        detach()
        try:
            os.remove(DISK_FILE)
        except OSError:
            pass
        log("the recordings are on the SD card again; the disk keeps what was recorded on it")
    else:
        raise RuntimeError(f"unknown request: {action!r}")


def check():
    """Раз в минуту: выбранный диск подключён, если он вставлен."""
    disk = read_json(DISK_FILE)
    if not disk:
        set_state("sd")
        return
    if not disk_present(disk["uuid"]):
        if is_mount(RECORDINGS):  # выдернули на ходу: отключить, чтобы писать на SD, а не в пустоту
            run(["umount", "-l", RECORDINGS], check=False)
            run(RESTART_CAPTURE, check=False)
            log("the recordings disk is gone: recording to the SD card")
        if is_mount(MOUNT):
            run(["umount", "-l", MOUNT], check=False)
        unmount_sd_view()
        set_state("missing", disk=disk)
        return
    attach(disk)
    set_state("disk", disk=disk)


def main():
    if sys.argv[1:2] == ["list"]:
        print(json.dumps(list_disks(), indent=1))
        return 0
    if sys.argv[1:2] != ["run"]:
        print(__doc__)
        return 2
    os.makedirs(ROOT_DIR, exist_ok=True)
    req = read_json(REQUEST_FILE)
    if os.path.lexists(REQUEST_FILE):
        os.remove(REQUEST_FILE)
    try:
        if req:
            handle_request(req)
        check()
    except (RuntimeError, OSError, subprocess.SubprocessError, ValueError) as e:
        log(f"error: {e}")
        set_state("error", str(e), disk=read_json(DISK_FILE))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
