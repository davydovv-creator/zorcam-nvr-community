#!/usr/bin/env python3
import os
import collections
import base64
import hashlib
import http.client
import heapq
import ipaddress
import queue
import socket
import sys
import json
import re
import secrets
import shutil
import stat
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from string import Template
from urllib.parse import urlparse, unquote, parse_qs, quote

from PIL import Image

sys.path.insert(1, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "common"))  # запуск из репозитория
sys.path.insert(2, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "storage"))
import zorcam_config  # noqa: E402
import zorcam_users  # noqa: E402
import access_store  # noqa: E402
import onvif  # noqa: E402
import zorcam_cloud  # noqa: E402
import brand  # noqa: E402
import gallery_watch  # noqa: E402
from gallery_archive import Archive, TIMELAPSE_PERIODS, accepts_gzip, cam_dirs, parse_timelapse_day  # noqa: E402
from gallery_camera_admin import CameraAdmin  # noqa: E402
from gallery_configuration import Configuration  # noqa: E402
from gallery_forms import HOST_INPUT, LIVE_URL, banner, post_button, settings_url  # noqa: E402
from gallery_integrations import Integrations, is_yandex_path  # noqa: E402
from gallery_user_pages import PASSWORD_URL, USER_ROLES, UserPages, password_error  # noqa: E402
import zorcam_storage  # noqa: E402
import yandex  # noqa: E402
import mqtt  # noqa: E402
import shares  # noqa: E402
import live_leases  # noqa: E402
import stun  # noqa: E402
import zorcam_i18n as i18n  # noqa: E402
from zorcam_i18n import Msg, Raw, t  # noqa: E402
from zorcam_html import cat, esc, h, js_json, trusted  # noqa: E402

CFG = zorcam_config.load()
try:  # секрет детектора для /internal/motion; нет прав на папку настроек — движение не принимается, остальное работает
    INTERNAL_TOKEN = zorcam_config.internal_token(create=True)
except OSError as e:
    INTERNAL_TOKEN = None
    print(f"internal token unavailable, motion signals are refused: {e}", flush=True)

try:
    import push as webpush  # push.py рядом с app.py; нужен python3-cryptography
except ImportError as e:
    webpush = None
    print(f"push notifications disabled: {e}", flush=True)

DEBUG = os.environ.get("ZORCAM_DEBUG") == "1"  # app/debug.sh on
CHILD_ENV = {k: v for k, v in os.environ.items() if k != "NOTIFY_SOCKET"}  # иначе systemctl шлёт свой статус в наш сокет
VERSION = "0.6.1"  # номер релиза; меняется вместе с CHANGELOG.md и тегом X.Y.Z


def installed_build():
    """Установленный коммит (файл BUILD пишет install.sh), или VERSION — запуск из клона."""
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "BUILD")) as f:
            return f.read().split()[0]
    except (OSError, IndexError):
        return VERSION


BASE_DIR = zorcam_config.DATA_DIR  # /var/lib/zorcam-nvr/recordings; кадры и ролики камеры — в <id> и <id>_videos
PORT = 80
TUNNEL_PORT = zorcam_cloud.TUNNEL_PORT  # второй порт, только 127.0.0.1: туда приходит туннель облака (frpc), см. Handler.on_tunnel
MAX_CONNECTIONS = 96  # одновременно обрабатываемых соединений на порт; сверх — сразу закрываем (каждое — поток)
HOST_IPS_MAX = 64  # записей в кеше DNS адресов, по которым открыта галерея (Host приходит от клиента)
ENVIRONMENT = CFG.get("gallery", "environment")  # prod, stage или test: стенд этого устройства
VIDEOS_PER_PAGE = CFG.get("gallery", "videos_per_page")
TABS = ["live", "records"]  # вкладки нижней панели; «Записи» — переключатель двух панелей RECORD_TABS
RECORD_TABS = ("all", "videos")  # панели «Записи» (порядок — как в переключателе): Timelapse и Видео
RECORDS_DEFAULT = "all"  # «Записи» открываются на Timelapse (решение владельца 13.10.2026)
DEFAULT_TAB = "live"

LIVE_DIR = "/dev/shm/zorcam_live"  # HLS камеры — в <id>/, в оперативной памяти, чтобы не изнашивать SD-карту
LIVE_IDLE_TIMEOUT = CFG.get("live", "hls_idle_timeout")  # сек без запросов плеера — ffmpeg останавливается
WEBRTC_FALLBACK = CFG.get("live", "webrtc_fallback_seconds")
stun.configure(ENVIRONMENT, CFG.get("live", "stun_servers"))
GO2RTC_WEBRTC_URL = "http://127.0.0.1:1984/api/zorcam/whep"  # API go2rtc слушает только localhost
MAX_SDP_SIZE = 65536
HLS_JS_FILE = "hls.min.js"  # hls.js 1.7.3 (Apache-2.0, текст — static/hls.LICENSE.txt) лежит в static/ как есть, без CDN
SHARE_VIEWERS_MAX = CFG.get("gallery", "share_viewers_max")  # одновременных зрителей по ссылкам без входа, все ссылки вместе
WEBRTC_PORT = 8555  # webrtc.listen в go2rtc.yaml; этот же порт проброшен на роутере

ROLE_LEVEL = {"liveviewer": 0, "viewer": 1, "admin": 2}  # liveviewer — только Live, без записей и push
SESSION_COOKIE = "zorcam_session"
SESSION_MAX_AGE = 86400 * max(1, CFG.get("gallery", "session_days"))  # продлевается при заходе, не чаще раза в сутки
SESSION_REFRESH = 60 * 60 * 24
THUMB_DIR = "/dev/shm/zorcam_thumbs"  # уменьшенные превью для сеток, в оперативной памяти
THUMB_SIZE = (320, 180)
THUMB_PRUNE_INTERVAL = 600  # сек: удаление превью, чьи исходные кадры уже стёрты
# сек: удаление записей старше сроков камер; сроки — в днях, а проверка возраста — это stat каждого файла
# (десятки тысяч снимков), так что не при каждой проверке состояния
CLEANUP_INTERVAL = 600
# папка записей -> (файлов, байт, когда посчитано); пишет Health.cleanup() раз в CLEANUP_INTERVAL, читает «Настройки»
RECORDINGS_STATS = {}
# места меньше min_free_disk_mb: удалить самые старые записи, чтобы стало min_free_disk_mb + столько — с запасом,
# а не понемногу на каждой проверке
FREE_MARGIN_MB = 512
LANG_SETTING = CFG.get("language", "language")  # auto — язык устройства (Accept-Language), иначе en или ru
PUSH_COOLDOWN = CFG.get("notifications", "motion_cooldown")  # сек: не чаще одного уведомления о движении
# счётчик high в memory.events: сколько раз ядро притормаживало процессы детектора у его MemoryHigh;
# растёт — детекторам не хватает памяти, они теряют кадры и переподключаются (камер больше, чем тянет Pi)
CAPTURE_MEMORY_EVENTS = "/sys/fs/cgroup/system.slice/zorcam-nvr-capture.service/memory.events"
MEMORY_HIGH_LIMIT = 100  # столько торможений за одну проверку — уже проблема
STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
TEMPLATE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "templates")
# адрес значка -> файл в static/; значок из папки brand/ надстройки (brand.py) заменяет одноимённый: ICON_FILES, см. apply_brand
STATIC_FILES = {
    "/apple-touch-icon.png": "apple-touch-icon.png",
    "/apple-touch-icon-precomposed.png": "apple-touch-icon.png",  # iOS ищет и эти адреса, если ссылка не сработала
    "/apple-touch-icon-180x180.png": "apple-touch-icon.png",
    "/icon-192.png": "icon-192.png",
    "/icon-512.png": "icon-512.png",
    "/favicon.ico": "icon-192.png",
}


def icon_url(path):
    """Адрес значка с хешем содержимого: Safari хранит значок домашнего экрана по адресу и, несмотря на no-cache,
    при новом добавлении берёт старый — новый рисунок должен прийти по новому адресу."""
    try:
        with open(ICON_FILES[path], "rb") as f:
            return f"{path}?v={hashlib.sha256(f.read()).hexdigest()[:12]}"
    except OSError:
        return path


def icon_data_url(path):
    """Значок «На экран Домой» прямо в странице: через прокси роутера (KeenDNS и т.п.) iPhone не мог скачать его
    отдельным запросом (тот идёт без входа на прокси) и рисовал букву «Z»; data: качать не нужно."""
    try:
        with open(ICON_FILES[path], "rb") as f:
            return "data:image/png;base64," + base64.b64encode(f.read()).decode()
    except OSError:
        return ICON_URLS[path]


SETUP_COOKIE = "zorcam_setup"  # CSRF мастера первичной настройки, пока нет ни одного пользователя

_failed_lock = threading.Lock()
FAILED_ATTEMPTS = {}
MAX_ATTEMPTS = 30  # неудачных входов с одного адреса за ATTEMPT_WINDOW: защита от перебора по многим именам
ATTEMPT_WINDOW = 300
# вход под одним именем закрывается растущей паузой: после USER_LOCK_AFTER неудач подряд — на минуту, каждая следующая
# неудача удваивает паузу до 15 минут; верный вход сбрасывает счёт. Имя считается как набрано (без учёта регистра),
# существует ли оно — не важно: ответ не выдаёт, есть ли такой пользователь
USER_LOCK_AFTER = 5
USER_LOCK_FIRST = 60
USER_LOCK_MAX = 900
USER_FAILS_IDLE = 3600  # сек без неудач после конца паузы — счёт забывается
USER_FAILS_MAX = 2000  # записей в памяти; имена придумывает тот, кто перебирает
USER_FAILS = {}  # имя (casefold) -> [неудач подряд, закрыто до, время последней неудачи]


def is_locked_out(ip):
    now = time.time()
    with _failed_lock:
        attempts = [t for t in FAILED_ATTEMPTS.pop(ip, []) if now - t < ATTEMPT_WINDOW]
        if attempts:  # без пустых записей: иначе в словаре оставался бы каждый адрес, с которого пытались войти
            FAILED_ATTEMPTS[ip] = attempts
        return len(attempts) >= MAX_ATTEMPTS


def register_failed(ip):
    now = time.time()
    with _failed_lock:
        if len(FAILED_ATTEMPTS) > 1000:  # перебор с многих адресов: забыть тех, чьё окно уже прошло
            for old in [a for a, times in FAILED_ATTEMPTS.items() if now - times[-1] >= ATTEMPT_WINDOW]:
                del FAILED_ATTEMPTS[old]
        FAILED_ATTEMPTS.setdefault(ip, []).append(now)


def login_key(name):
    return (name or "").strip().casefold()[:64]


def user_locked_out(name):
    """Сколько секунд вход под этим именем ещё закрыт (0 — открыт)."""
    now = time.time()
    with _failed_lock:
        entry = USER_FAILS.get(login_key(name))
        return max(0, int(entry[1] - now) + 1) if entry and entry[1] > now else 0


def register_user_failed(name):
    """Неудачный вход под именем. Возвращает паузу (сек), на которую вход закрыт, или 0."""
    now = time.time()
    key = login_key(name)
    with _failed_lock:
        entry = USER_FAILS.get(key)
        if entry is None or now - max(entry[1], entry[2]) > USER_FAILS_IDLE:
            entry = [0, 0.0, now]
        entry[0] += 1
        entry[2] = now
        pause = 0
        if entry[0] >= USER_LOCK_AFTER:
            pause = min(USER_LOCK_MAX, USER_LOCK_FIRST * 2 ** min(entry[0] - USER_LOCK_AFTER, 10))
            entry[1] = now + pause
        USER_FAILS.pop(key, None)
        USER_FAILS[key] = entry  # порядок словаря — по последней неудаче
        if len(USER_FAILS) > USER_FAILS_MAX:  # забыть сначала тех, чья пауза и запас времени прошли, потом самых давних
            for old in [k for k, v in USER_FAILS.items() if v[1] <= now and now - v[2] > USER_FAILS_IDLE]:
                del USER_FAILS[old]
            while len(USER_FAILS) > USER_FAILS_MAX:
                del USER_FAILS[next(iter(USER_FAILS))]
        return pause


def clear_user_failed(name):
    with _failed_lock:
        USER_FAILS.pop(login_key(name), None)


def parse_proxies(raw):
    """Адреса из trusted_proxies: IP через запятую; непонятное пропускается."""
    out = set()
    for part in (raw or "").split(","):
        try:
            out.add(str(ipaddress.ip_address(part.strip())))
        except ValueError:
            pass
    return out


TRUSTED_PROXIES = parse_proxies(CFG.get("gallery", "trusted_proxies"))


def _token_key(token):
    return hashlib.sha256(token.encode()).hexdigest()


def create_session(user, *, user_id=None, origin="lan", password_hash=None):
    uid = user_id or zorcam_users.user_id(user)
    if uid is None:
        return None
    token = secrets.token_hex(32)
    return token if zorcam_users.add_session(_token_key(token), uid, origin, time.time(), SESSION_MAX_AGE,
                                            password_hash=password_hash) else None


def session_details(token, origin=None):
    if not token:
        return None
    return zorcam_users.session(_token_key(token), time.time(), SESSION_MAX_AGE, SESSION_REFRESH, origin)


def check_session(token, origin=None):
    row = session_details(token, origin)
    return (row["name"], row["role"], row["refreshed"]) if row else (None, None, False)


def end_sessions(user, keep=None):
    keep_key = _token_key(keep) if keep else None
    gone = zorcam_users.end_sessions(user, keep_key)
    with _cloud_sessions_lock:
        shared = _cloud_sessions.get(user)
        if shared and _token_key(shared) != keep_key:
            del _cloud_sessions[user]
    return gone


def is_valid_session(token):
    return check_session(token)[0] is not None


def push_users(cam_id):
    return {row["name"] for row in zorcam_users.camera_recipients(cam_id, notify=True)} if camera(cam_id) else set()


def motion_push_url(cam_id, at=None):
    """Адрес, который открывает push о движении: Timelapse камеры на моменте движения (at — YYYYMMDD_HHMMSS);
    времени нет — просто Timelapse камеры."""
    return f"/?tab=all&cam={quote(cam_id, safe='')}" + (f"&at={at}" if at else "")


def motion_push(cam_id, body, at=None):
    """Push о движении тем, кому доступна камера; итог — в журнал."""
    recipients = zorcam_users.camera_recipients(cam_id, notify=True) if camera(cam_id) else []
    users = {row["name"] for row in recipients}
    user_ids = {row["id"] for row in recipients}
    delivered, total = PUSH.send_all(lambda s: {
        "title": t(push_lang(s), "push.motion"), "body": body, "tag": "motion-" + cam_id,
        "url": motion_push_url(cam_id, at),
    }, log, user_ids=user_ids)
    log(f"motion push {cam_id}: delivered to {delivered} of {total} subscriptions"
        + ("" if total else f" (none of users who can see the camera: {', '.join(sorted(users)) or '-'})"))


def admin_health_push(title, body):
    admin = zorcam_users.ADMIN
    if PUSH is None:
        return
    admin_id = zorcam_users.user_id(admin)
    if not admin_id:
        return

    tag = "clip-" + secrets.token_hex(8) if title.key == "health.clip_failed" else "camera-outage"

    def message(subscription):
        lang = push_lang(subscription)
        return {"title": title.text(lang), "body": body.text(lang), "tag": tag,
                "url": "/settings?tab=status"}

    delivered, total = PUSH.send_all(message, lambda _: None, user_ids={admin_id})
    if delivered < total:
        log(f"admin health push: delivered to {delivered} of {total} subscriptions")


_cloud_sessions = {}  # пользователь галереи -> сессия входа через облако
_cloud_sessions_lock = threading.Lock()
_cloud_events = queue.Queue(maxsize=50)  # события движения для облака: один поток, очередь ограничена


CLOUD_EVENT_RETRIES = (5, 30, 120)  # сек: паузы перед повторами — облако или связь пропали ненадолго


def deliver_cloud_event(cam_id, cam_name, name, viewers, device_id=None, sleep=time.sleep):
    ts = time.time()  # время движения, а не удачной попытки
    for pause in (*CLOUD_EVENT_RETRIES, None):
        binding = {"expected_device": device_id} if device_id else {}
        status = zorcam_cloud.send_event(cam_id, cam_name, name, viewers, ts=ts, **binding)
        # не привязана к облаку или 4xx — облако отказало (устройство отвязано): повтор не поможет
        if status in (200, None) or 400 <= status < 500 or pause is None:
            break
        sleep(pause)
    if status != 200:
        log(f"cloud: motion event {cam_id} not delivered ({status or 'no connection'})")
    return status


def cloud_event_loop():
    while True:
        deliver_cloud_event(*_cloud_events.get())


def setup_needed():
    """Мастер первичной настройки: пока нет ни одного пользователя."""
    return zorcam_users.setup_needed()


def is_local_client(ip, forwarded=None):
    """Адрес из домашней сети (или сам Pi), в том числе за обратным прокси: мастер настройки доступен только так —
    иначе первым администратором мог бы стать любой, кто откроет проброшенный порт раньше владельца."""
    for addr in [ip] + [a.strip() for a in (forwarded or "").split(",") if a.strip()]:
        try:
            a = ipaddress.ip_address(addr)
        except ValueError:
            return False
        if not (a.is_private or a.is_loopback or a.is_link_local):
            return False
    return True


# ---------------------------------------------------------------- камеры

_cameras_cache = [None, []]


def cameras():
    """Камеры из cameras.json по порядку; файл перечитывается при изменении — галерея не перезапускается."""
    try:
        st = os.stat(zorcam_config.CAMERAS_FILE)
        sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        sig = None
    if sig != _cameras_cache[0]:
        _cameras_cache[:] = [sig, zorcam_config.load_cameras()]
    return _cameras_cache[1]


def camera(cam_id):
    return next((c for c in cameras() if c["id"] == cam_id), None)


def known_dirs(cams=None):
    return {d for c in (cameras() if cams is None else cams) for d in cam_dirs(c["id"])}


def user_cameras(user, role):
    """Камеры, доступные пользователю: admin — все, остальным — включённые на вкладке «Польз.»
    (новая камера закрыта всем, пока admin не включит её пользователю)."""
    if ROLE_LEVEL.get(role, -1) >= ROLE_LEVEL["admin"]:
        return cameras()
    allowed = zorcam_users.cameras_of(user)
    return [c for c in cameras() if c["id"] in allowed]


def can_see(user, role, cam_id):
    return any(c["id"] == cam_id for c in user_cameras(user, role))


def drop_session(token):
    if token:
        zorcam_users.drop_session(_token_key(token))


def session_cookie(token, secure=False):
    """secure — страница открыта по HTTPS (через облако): cookie не уйдёт по HTTP."""
    return (f"{SESSION_COOKIE}={token}; Path=/; HttpOnly; SameSite=Lax; Max-Age={SESSION_MAX_AGE}"
            + ("; Secure" if secure else ""))


def parse_ts(filename):
    try:
        return datetime.strptime(filename[:15], "%Y%m%d_%H%M%S")
    except ValueError:
        return None


def format_caption(filename):
    ts = parse_ts(filename)
    return ts.strftime("%H:%M:%S %d.%m.%Y") if ts else filename


def card_caption(filename):
    """Подпись карточки в «Видео»: время и дата всегда в две строки."""
    ts = parse_ts(filename)
    if not ts:
        return h("div", filename, class_="cap")
    return h("div", h("span", ts.strftime("%H:%M:%S")), h("span", ts.strftime("%d.%m.%Y")), class_="cap")


TIMEZONE_LINK, TIMEZONE_FILE = "/etc/localtime", "/etc/timezone"
TZ_CACHE_SECONDS = 60
_tz_cache = [0.0, None]


def zone_name():
    """Имя часового пояса в настройках системы (Europe/Moscow) или None. Сначала ссылка /etc/localtime: её меняет
    timedatectl, а /etc/timezone в новых Debian может не быть или он остаётся старым."""
    try:
        link = os.readlink(TIMEZONE_LINK)
        if "zoneinfo/" in link:
            return link.split("zoneinfo/", 1)[1]
    except OSError:
        pass
    try:
        with open(TIMEZONE_FILE) as f:
            return f.read().strip() or None
    except OSError:
        return None


# пояс процесса задаётся при запуске: glibc не перечитывает /etc/localtime (даже по tzset), поэтому новый пояс
# у детектора (имена записей) и галереи — только после их перезапуска
TZ_AT_START = zone_name()


def device_info(model_paths=("/proc/device-tree/model", "/sys/class/dmi/id/product_name"), meminfo="/proc/meminfo"):
    """Модель устройства (из device tree, на x86 — из DMI) и ОЗУ в МБ (MemTotal) для «Статуса»; чего нет — None.
    MemTotal меньше номинала (часть памяти забирают видеоядро и ядро): номинал — ближайшая степень двойки сверху,
    если до неё не больше четверти, иначе — как есть."""
    model = None
    for path in model_paths:
        try:
            with open(path, "rb") as f:
                model = f.read(200).decode(errors="replace").strip("\0 \n") or None
        except OSError:
            continue
        if model:
            break
    ram = None
    try:
        with open(meminfo) as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    ram = int(line.split()[1]) // 1024
                    break
    except (OSError, ValueError, IndexError):
        pass
    if ram:
        nominal = 1 << (ram - 1).bit_length()
        ram = nominal if ram >= nominal * 3 // 4 else ram
    return model, ram


def fmt_ram(lang, mb):
    return t(lang, "st.ram_gb", n=f"{round(mb / 1024, 1):g}") if mb >= 1024 else t(lang, "st.ram_mb", n=mb)


def pi_timezone():
    """Часовой пояс, по которому идут время записей и снимков: {"name": "Europe/Moscow", "abbr": "MSK",
    "offset": "UTC+03:00", "label": короткое обозначение для показа ("MSK"; если его нет или это цифры вида
    "+03" — смещение), "pending": пояс, выставленный в системе после запуска (нужен перезапуск), или None}.
    Кэш на TZ_CACHE_SECONDS: перезапуска галереи для проверки не нужно."""
    now = time.monotonic()
    if _tz_cache[1] is not None and now - _tz_cache[0] < TZ_CACHE_SECONDS:
        return _tz_cache[1]
    lt = time.localtime()
    off = lt.tm_gmtoff or 0
    offset = f"UTC{'+' if off >= 0 else '-'}{abs(off) // 3600:02d}:{abs(off) % 3600 // 60:02d}"
    abbr = lt.tm_zone or time.strftime("%Z")
    current = zone_name()
    info = {"name": TZ_AT_START or time.tzname[lt.tm_isdst > 0] or offset, "abbr": abbr, "offset": offset,
            "label": abbr if abbr.isalpha() else offset,
            "pending": current if TZ_AT_START and current and current != TZ_AT_START else None}
    _tz_cache[:] = [now, info]
    return info


def motion_box_html(box):
    """Оранжевая рамка области движения поверх постера: проценты контейнера, в котором кадр во всю площадь; если
    картинка в нём обрезана или с полями, JS (placeBox) пересчитывает по её размеру."""
    x0, y0, x1, y1 = box
    return h("span", class_="mbox", data_box=json.dumps(box),
             style=f"left:{x0 * 100:g}%;top:{y0 * 100:g}%;width:{(x1 - x0) * 100:g}%;height:{(y1 - y0) * 100:g}%")


def watch_media(cam_id, video_dir, name, meta, lang):
    """Плеер страницы просмотра ролика. Есть метаданные детектора — рамка поверх кадра, значок «Движение» и шкала
    с засечкой момента движения (показывает JS страницы по currentTime); нет — просто видео."""
    video = h("video", src=f"/vid/{cam_id}/{name}.mp4", poster=f"/img/{video_dir}/{name}.jpg",
              controls=True, autoplay=True, muted=True, playsinline=True)
    if not meta:
        return video
    at = meta["motion_at"]
    overlay = cat(motion_box_html(meta["box"]) if meta["box"] else "",
                  h("span", t(lang, "watch.motion"), class_="mbadge") if at is not None else "")
    scale = (h("div", h("div", class_="mprog"),
               h("button", type="button", class_="mtick", aria_label=t(lang, "watch.jump"), title=t(lang, "watch.jump")),
               class_="mscale") if at is not None else "")
    return h("div", h("div", video, overlay, class_="vframe", data_motion=at), scale, class_="vwrap")


def login_page(lang, error=""):
    """Страница входа; error — ключ сообщения над формой (неверный пароль, слишком много попыток)."""
    return render_template("login", lang, error=h("div", t(lang, error), class_="error") if error else "")


# иконки нижней панели: тонкие линейные, как SF Symbols; активная вкладка красится цветом текста (currentColor)
ICONS = {
    "live": '<svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="3" fill="currentColor"/><path d="M7.8 7.8a6 6 0 0 0 0 8.4M16.2 7.8a6 6 0 0 1 0 8.4M5 5a10 10 0 0 0 0 14M19 5a10 10 0 0 1 0 14" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/></svg>',
    "records": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round"><rect x="2.5" y="6" width="13" height="12" rx="2.5"/><path d="M15.5 10.5 21 7.5v9l-5.5-3"/></svg>',
    "settings": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.7 1.7 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.7 1.7 0 0 0-1.8-.3 1.7 1.7 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1a1.7 1.7 0 0 0-1.1-1.5 1.7 1.7 0 0 0-1.8.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.7 1.7 0 0 0 .3-1.8 1.7 1.7 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1a1.7 1.7 0 0 0 1.5-1.1 1.7 1.7 0 0 0-.3-1.8l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.7 1.7 0 0 0 1.8.3H9a1.7 1.7 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.7 1.7 0 0 0 1 1.5 1.7 1.7 0 0 0 1.8-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.7 1.7 0 0 0-.3 1.8V9a1.7 1.7 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.1a1.7 1.7 0 0 0-1.5 1z"/></svg>',
}
# кнопки «в ряд» в Live: n прямоугольников (кадров) в ряд — 1, 2, 3, а на широком экране ещё 4
COLS_ICON = {n: '<svg viewBox="0 0 24 24" width="18" height="18">' + "".join(
    f'<rect x="{2 + i * 20 / n + (1 if n > 1 else 0):.3g}" y="4" width="{20 / n - (2 if n > 1 else 0):.3g}" height="16" rx="1.6" '
    f'fill="currentColor"/>' for i in range(n)) + '</svg>' for n in (1, 2, 3, 4)}
RELOAD_ICON = ('<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2.2" '
               'stroke-linecap="round" stroke-linejoin="round"><path d="M20 12a8 8 0 1 1-2.3-5.6"/><path d="M20 4v5h-5"/></svg>')
BACK_ICON = '<svg viewBox="0 0 12 20" width="12" height="20" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="M10 2 2 10l8 8"/></svg>'
# динамик для кнопки звука в Live: со звуковыми волнами (включён) и перечёркнутый (выключен)
SOUND_ICON = ('<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2.2" '
              'stroke-linecap="round" stroke-linejoin="round"><path d="M11 5L6 9H2v6h4l5 4z" fill="currentColor"/>'
              '<path class="waves" d="M15.5 8.5a5 5 0 0 1 0 7M18.5 5.5a9 9 0 0 1 0 13"/>'
              '<path class="mute" d="M16 9l6 6M22 9l-6 6"/></svg>')
PLAY_ICON = '<svg viewBox="0 0 24 24" width="30" height="30"><rect x="1" y="1" width="22" height="22" fill="rgba(0,0,0,0.6)"/><path d="M10 8l6 4-6 4z" fill="#fff"/></svg>'

# значок стенда рядом с названием: у prod его нет; на обоих языках один и тот же
ENV_BADGE = "" if ENVIRONMENT == "prod" else h("span", ENVIRONMENT.upper(), class_="envbadge")

_MARK_RE = re.compile(r"\[\[([\w.]+)\]\]")
_localized = {}


def localize(template, lang):
    """Шаблон страницы на языке lang: [[ключ]] — текст из zorcam_i18n, [[lang]] — код языка. Результат кэшируется;
    дальше шаблон заполняется через string.Template, поэтому «$» в тексте удваивается."""
    key = (id(template), lang)
    if key not in _localized:
        _localized[key] = _MARK_RE.sub(
            lambda m: lang if m.group(1) == "lang" else t(lang, m.group(1)).replace("$", "$$"), template)
    return _localized[key]


# Service worker: показывает push-уведомления, по нажатию открывает Live.
SW_JS = """self.addEventListener('install', function() { self.skipWaiting(); });
self.addEventListener('activate', function(e) { e.waitUntil(self.clients.claim()); });

self.addEventListener('push', function(e) {
  var d = {};
  try { d = e.data ? e.data.json() : {}; } catch (err) {}
  e.waitUntil(self.registration.showNotification(d.title || 'Zorcam', {
    body: d.body || '',
    tag: d.tag || 'zorcam',
    renotify: true,
    icon: '/icon-192.png',
    badge: '/icon-192.png',
    data: { url: d.url || '/?tab=live' }
  }));
});

self.addEventListener('notificationclick', function(e) {
  e.notification.close();
  var url = new URL((e.notification.data && e.notification.data.url) || '/?tab=live', self.location.origin).href;
  e.waitUntil(self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then(function(list) {
    for (var i = 0; i < list.length; i++) {
      var c = list[i];
      if (new URL(c.url).origin !== self.location.origin) continue;
      // the gallery is open: a push with a moment (at) goes there, the others just switch to Live
      if (new URL(c.url).pathname === '/' && new URL(url).pathname === '/' && !new URL(url).searchParams.has('at')) {
        c.postMessage({ type: 'open-live' });  // the gallery is already open: switch to Live
        return c.focus();
      }
      if ('navigate' in c) return c.navigate(url).then(function(w) { return (w || c).focus(); });
    }
    return self.clients.openWindow(url);
  }));
});
""".encode()

# яблоко Apple: кнопка подсказки «как установить приложение на iPhone» (видна только в Safari на iPhone)
APPLE_ICON = ('<svg viewBox="0 0 24 24" width="20" height="20" fill="currentColor"><path d="M12.152 6.896c-.948 0-2.415'
              '-1.078-3.96-1.04-2.04.027-3.91 1.183-4.961 3.014-2.117 3.675-.546 9.103 1.519 12.09 1.013 1.454 2.208 3.09 '
              '3.792 3.039 1.52-.065 2.09-.987 3.935-.987 1.831 0 2.35.987 3.96.948 1.637-.026 2.676-1.48 3.676-2.948 1.156'
              '-1.688 1.636-3.325 1.662-3.415-.039-.013-3.182-1.221-3.22-4.857-.026-3.04 2.48-4.494 2.597-4.559-1.429-2.09'
              '-3.623-2.324-4.39-2.376-2-.156-3.675 1.09-4.61 1.09zM15.53 3.83c.843-1.012 1.4-2.427 1.245-3.83-1.207.052'
              '-2.662.805-3.532 1.818-.78.896-1.454 2.338-1.273 3.714 1.338.104 2.715-.688 3.559-1.701"/></svg>')

SHARE_ICON = '<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3v12M8 7l4-4 4 4"/><path d="M6 11H5a1 1 0 0 0-1 1v8a1 1 0 0 0 1 1h14a1 1 0 0 0 1-1v-8a1 1 0 0 0-1-1h-1"/></svg>'

# значок режима просмотра в шапке: «устройство» (открыто напрямую) и «облако» (через облако Zorcam)
_MODE_SVG = ('<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.8" '
             'stroke-linecap="round" stroke-linejoin="round">%s</svg>')
MODE_ICONS = {
    "nvr": _MODE_SVG % '<rect x="3" y="7" width="18" height="10" rx="1.5"/><path d="M7 12h5"/><path d="M17 12h.01"/>',
    "cloud": _MODE_SVG % '<path d="M7 18a4 4 0 0 1-.7-7.94A5.5 5.5 0 0 1 17 9.6 4.2 4.2 0 0 1 17.5 18z"/>',
}
BELL_ICON = '<svg viewBox="0 0 24 24" width="24" height="24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M6 8a6 6 0 0 1 12 0c0 7 3 9 3 9H3s3-2 3-9"/><path d="M10.3 21a1.94 1.94 0 0 0 3.4 0"/><path class="slash" d="M3 3l18 18"/></svg>'


# Вёрстка лежит в файлах, не в строках кода: templates/*.html (каркасы страниц, string.Template: $имя; тексты — [[ключ]]) и
# static/*.css, static/*.js. Всё читается один раз при старте (install.sh перезапускает галерею при любом их изменении),
# поэтому хеш содержимого в адресе (?v=) считается тоже один раз: браузер хранит файл «вечно» и берёт новый после обновления.
ASSET_TYPES = {".css": "text/css; charset=utf-8", ".js": "application/javascript; charset=utf-8"}


def load_assets():
    """{имя файла: (содержимое, Content-Type, версия)} для CSS и JS из static/."""
    assets = {}
    for name in sorted(os.listdir(STATIC_DIR)):
        ctype = ASSET_TYPES.get(os.path.splitext(name)[1])
        if ctype:
            with open(os.path.join(STATIC_DIR, name), "rb") as f:
                body = f.read()
            assets[name] = (body, ctype, hashlib.sha256(body).hexdigest()[:12])
    return assets


def load_templates():
    """{имя без .html: текст} для templates/."""
    out = {}
    for name in sorted(os.listdir(TEMPLATE_DIR)):
        if name.endswith(".html"):
            with open(os.path.join(TEMPLATE_DIR, name), encoding="utf-8") as f:
                out[name[:-5]] = f.read().rstrip("\n")
    return out


ASSETS = load_assets()
TEMPLATES = load_templates()
_T_KEY_RE = re.compile(r"""\bT\[['"]([\w.]+)['"]\]""")
# чужой файл (hls.js) не разбираем: ключей T[...] в нём нет, а читать 600 КБ минифицированного кода незачем
JS_KEYS = {name: sorted(set(_T_KEY_RE.findall(body.decode()))) for name, (body, _, _) in ASSETS.items()
           if name.endswith(".js") and name != HLS_JS_FILE}
# подстановки во всех шаблонах: css_app — адрес /static/app.css?v=<хеш>, js_main — /static/main.js?v=<хеш>;
# то, что зависит от папки brand/ (app_head, app_name, touch_icon, theme_css, login_logo), ставит apply_brand
TEMPLATE_VARS = {
    "version": VERSION,
    "back_icon": trusted(BACK_ICON), "apple_icon": trusted(APPLE_ICON), "share_icon": trusted(SHARE_ICON),
    "ptr": trusted(TEMPLATES["ptr"]),
    **{f"{name.rsplit('.', 1)[1]}_{name.rsplit('.', 1)[0]}": f"/static/{name}?v={version}" for name, (_, _, version) in ASSETS.items() if name != HLS_JS_FILE},
}


def app_head(title, manifest, credentials=False):
    """Теги <head> для «На экран Домой»: на iPhone страница открывается как отдельное приложение, без панелей Safari
    (в Android и обычном браузере они ничего не меняют — Chrome только предложит установить). title — подпись под значком,
    manifest — адрес манифеста; цвет, значки и тёмная строка состояния — из папки brand/ (apply_brand)."""
    return f"""<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="{APP_BAR}">
<meta name="apple-mobile-web-app-title" content="{esc(title)}">
<meta name="theme-color" content="{esc(APP_COLOR)}">
<link rel="apple-touch-icon" sizes="180x180" href="{TOUCH_ICON_DATA}">
<link rel="icon" type="image/png" sizes="192x192" href="{ICON_URLS['/icon-192.png']}">
<link rel="manifest" href="{esc(manifest)}"{' crossorigin="use-credentials"' if credentials else ''}>
"""


def manifest_json(name, start_url, scope, background):
    return json.dumps({
        "name": name,
        "short_name": name,
        "start_url": start_url,
        "scope": scope,
        "display": "standalone",
        "background_color": background,
        "theme_color": APP_COLOR,
        "icons": [
            {"src": ICON_URLS["/icon-192.png"], "sizes": "192x192", "type": "image/png"},
            {"src": ICON_URLS["/icon-512.png"], "sizes": "512x512", "type": "image/png"},
        ],
    }, ensure_ascii=False).encode()


def apply_brand(folder):
    """Всё, что <head> страниц, манифест, значки и шапка берут из папки brand/ надстройки (brand.Brand): имя приложения,
    цвет, значки, theme.css (последним <link> каждой страницы), знак. Папки нет — то, что было всегда. Вызывается при
    запуске; тест подставляет свою папку."""
    global BRAND, APP_NAME, APP_HEAD, MANIFEST, ICON_FILES, ICON_URLS, TOUCH_ICON_DATA, APP_COLOR, APP_BAR
    BRAND = folder if isinstance(folder, brand.Brand) else brand.Brand(folder, log=lambda msg: print(msg, flush=True))
    base = BRAND.app_name or "Zorcam"
    APP_NAME = base if ENVIRONMENT == "prod" else f"{base} {ENVIRONMENT}"  # заголовок вкладки и подпись под иконкой
    color = BRAND.theme_color or "#f3f3f1"
    # тёмный цвет сборки — тёмная строка состояния iPhone в режиме приложения (default там всегда светлая)
    r, g, b = (int(color[i:i + 2], 16) for i in (1, 3, 5))
    bar = "black" if 0.299 * r + 0.587 * g + 0.114 * b < 128 else "default"
    APP_COLOR, APP_BAR = color, bar
    ICON_FILES = {path: BRAND.icons.get(name) or os.path.join(STATIC_DIR, name) for path, name in STATIC_FILES.items()}
    ICON_URLS = {path: icon_url(path) for path in STATIC_FILES}
    TOUCH_ICON_DATA = icon_data_url("/apple-touch-icon.png")
    APP_HEAD = app_head(APP_NAME, "/manifest.webmanifest", credentials=True)
    MANIFEST = manifest_json(base, "/?tab=live", "/", color)
    TEMPLATE_VARS.update(
        app_head=trusted(APP_HEAD), app_name=esc(APP_NAME), touch_icon=esc(ICON_URLS["/apple-touch-icon.png"]),
        # theme.css — последним <link> страницы, перед </head>; знак — над формой входа
        theme_css=cat(h("link", rel="stylesheet", href=BRAND.url("theme.css")), "\n") if BRAND.url("theme.css") else "",
        login_logo=logo_html("loginlogo"))


def logo_html(cls):
    """Знак надстройки (brand/logo.svg) как картинка; файла нет — ничего."""
    return h("img", class_=cls, src=BRAND.url("logo.svg"), alt="") if BRAND.url("logo.svg") else ""


apply_brand(zorcam_config.BRAND_DIR)
_templates = {}
_texts = {}


def render_template(name, lang, **values):
    """Страница из templates/<name>.html на языке lang; values — готовый HTML (данные в нём экранирует вызывающий: h(), esc())."""
    if (name, lang) not in _templates:
        _templates[name, lang] = Template(localize(TEMPLATES[name], lang))
    return _templates[name, lang].substitute(TEMPLATE_VARS, **values)


def data_script(lang, files, page=None):
    """<script> перед скриптами страницы: window.T — тексты, которые нужны их JS (T['ключ'] в файле), на языке lang,
    window.PAGE — данные страницы (адрес hls.js, ICE-серверы…). «<» в JSON экранирован: строка не закроет <script>."""
    if (lang, files) not in _texts:
        _texts[lang, files] = {k: t(lang, k) for name in files for k in JS_KEYS.get(name, ())}
    code = f"window.T = {js_json(_texts[lang, files])};"
    if page is not None:
        code += f"\nwindow.PAGE = {js_json(page)};"
    return trusted(f"<script>{code}</script>")


# Запрос этого потока пришёл через туннель облака (ставит Handler.parse_request): шапка показывает режим просмотра
REQUEST = threading.local()


def brand_html(lang, cls):
    """Название в шапке: «Zorcam.nvr» (открыто напрямую с устройства) или «Zorcam.cloud» (через облако) со значком режима
    (по наведению или нажатию static/app.js показывает подсказку; открытое напрямую устройство, подключённое к облаку, —
    и ссылку на облако) и значком стенда, если он не prod. Надстройка (brand/) заменяет «Zorcam.nvr» своим названием и
    ставит свой знак перед названием в обоих режимах."""
    mode = "cloud" if getattr(REQUEST, "cloud", False) else "nvr"
    name = (BRAND.name_for(lang) if mode == "nvr" else "") or t(lang, "brand." + mode)
    cloud = yandex_cloud_url() if mode == "nvr" else ""  # адрес этого устройства в облаке, если подключено
    tip = [h("span", t(lang, "brand.tip_" + mode))]
    if cloud:
        tip.append(h("a", t(lang, "brand.open_cloud"), href=cloud + "/"))
    return h("div" if cls == "brand" else "span", logo_html("brandlogo"), h("span", name),
             h("button", trusted(MODE_ICONS[mode]), type="button", class_="modebtn", data_view=mode,
               aria_label=t(lang, "brand.tip_" + mode)),
             h("span", *tip, class_="modetip", hidden=True, role="tooltip"),
             ENV_BADGE, class_=cls)


def clock_html():
    """Часы шапки: время и пояс Pi (pi_timezone), до первого тика JS показано время с сервера."""
    tz = pi_timezone()
    return h("span", time.strftime("%H:%M:%S"), class_="clock", id="clock", data_off=time.localtime().tm_gmtoff or 0,
             title=f'{tz["name"]} ({tz["offset"]})')


# Таймлапс (вкладка Timelapse): кадры за период, 15 к/с, ×1/×2/×4. Кадры подгружаются с опережением
# несколькими запросами и выгружаются после показа: на iPhone в памяти не больше AHEAD картинок.
PAUSE_ICON = ('<svg viewBox="0 0 24 24" width="26" height="26" fill="none" stroke="currentColor" stroke-width="2" '
              'stroke-linecap="round" stroke-linejoin="round"><path d="M8.5 5.5v13M15.5 5.5v13"/></svg>')
START_ICON = ('<svg viewBox="0 0 24 24" width="26" height="26" fill="none" stroke="currentColor" stroke-width="2" '
              'stroke-linecap="round" stroke-linejoin="round"><path d="M7.5 5.2v13.6a.6.6 0 0 0 .9.5l11-6.8a.6.6 0 0 0 0-1L8.4 4.7a.6.6 0 0 0-.9.5z"/></svg>')

CHEVRON_LEFT = ('<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2.2" '
                'stroke-linecap="round" stroke-linejoin="round"><path d="M15 5l-7 7 7 7"/></svg>')
CHEVRON_RIGHT = CHEVRON_LEFT.replace("M15 5l-7 7 7 7", "M9 5l7 7-7 7")
CHEVRON_UP = CHEVRON_LEFT.replace("M15 5l-7 7 7 7", "M5 15l7-7 7 7")
CHEVRON_DOWN = CHEVRON_LEFT.replace("M15 5l-7 7 7 7", "M5 9l7 7 7-7")
ZOOM_IN_ICON = CHEVRON_LEFT.replace("M15 5l-7 7 7 7", "M12 5v14M5 12h14")
ZOOM_OUT_ICON = CHEVRON_LEFT.replace("M15 5l-7 7 7 7", "M5 12h14")
PTZ_BUTTONS = (("left", CHEVRON_LEFT), ("up", CHEVRON_UP), ("down", CHEVRON_DOWN), ("right", CHEVRON_RIGHT),
               ("out", ZOOM_OUT_ICON), ("in", ZOOM_IN_ICON))

def pager(page, pages, total, per_page, lang, href):
    """Навигация по страницам «Видео»; href — адрес страницы без её номера (…&vpage=)."""
    if pages <= 1:
        return ""
    first = (page - 1) * per_page + 1
    last = min(page * per_page, total)

    def link(p, label):
        return h("a", label, class_="pill", href=f"{href}{p}")
    # записи идут от новых к старым: следующая страница — раньше по времени, поэтому она слева, как на шкале времени
    older, newer = t(lang, "pager.older"), t(lang, "pager.newer")
    earlier = link(page + 1, older) if page < pages else h("span", older, class_="pill disabled")
    later = link(page - 1, newer) if page > 1 else h("span", newer, class_="pill disabled")
    info = t(lang, "pager.info", first=first, last=last, total=total, page=page, pages=pages)
    return h("div", earlier, h("span", info, class_="pager-info"), later, class_="pager")


def grid_cells(items, name_of, cell_of):
    """Ячейки сетки «Видео»; перед первой ячейкой каждого дня — заголовок дня (на широком экране он липнет
    к верху при прокрутке, на телефоне скрыт: там дата в подписи карточки)."""
    out, day = [], None
    for item in items:
        name = name_of(item)
        ts = parse_ts(name)
        if ts and name[:8] != day:
            day = name[:8]
            out.append(h("h3", ts.strftime("%d.%m.%Y"), class_="dayhead"))
        out.append(cell_of(item))
    return cat(out)


def no_cameras(lang, role):
    """Камер ещё нет: администратору — ссылка на добавление; камеры есть, но ни одна не доступна — так и сказать."""
    if cameras() and ROLE_LEVEL[role] < ROLE_LEVEL["admin"]:
        return h("p", t(lang, "cams.no_access"), class_="empty")
    add = (cat(" ", h("a", t(lang, "cams.add"), href="/camera/new")) if ROLE_LEVEL[role] >= ROLE_LEVEL["admin"] else "")
    return h("p", t(lang, "cams.none"), add, class_="empty")


# спидометр перед кнопками скорости таймлапса: без него «×0.25 … ×4» непонятно, к чему относятся
SPEED_ICON = ('<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="1.6" '
              'stroke-linecap="round"><path d="M3.5 17.5a9 9 0 1 1 17 0"/><path d="M12 14.5l4.5-5"/>'
              '<path d="M12 5.5v1.5M5.6 8.1l1 1M18.4 8.1l-1 1"/></svg>')


CLOSE_ICON = ('<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2" '
              'stroke-linecap="round"><path d="M6 6l12 12M18 6 6 18"/></svg>')


def valid_at(at):
    """Момент движения из адреса push: YYYYMMDD_HHMMSS, настоящая дата и время; иное — игнорируется."""
    return bool(at) and re.fullmatch(r"\d{8}_\d{6}", at) is not None and parse_ts(at) is not None


def timelapse_html(cam, lang, at=None):
    """Вкладка Timelapse: плеер таймлапса (его оживляет static/timelapse.js); at — момент (YYYYMMDD_HHMMSS), на котором
    он встаёт (открыт из push о движении)."""
    auto = h("button", t(lang, "tl.auto"), h("span", class_="tl-rate"), type="button",
             class_="pill active", aria_pressed="true", data_speed="auto")
    speeds = cat(h("button", f"×{n}", type="button", class_="pill", aria_pressed="false", data_speed=n)
                 for n in (0.25, 0.5, 1, 2, 4))
    stage = h("div", h("canvas", class_="tl-canvas", width=320, height=180),
              h("div", h("span", t(lang, "watch.motion"), class_="tl-motion"), class_="tl-top"),
              h("div", h("span", class_="tl-time"), class_="tl-bottom"),
              h("div", class_="tl-msg"), class_="tl-stage")
    controls = h("div",
                 h("button", h("span", trusted(START_ICON), class_="i-play"), h("span", trusted(PAUSE_ICON), class_="i-pause"),
                   type="button", class_="tl-play", aria_label=t(lang, "tl.play")),
                 h("input", type="range", class_="tl-range", min=0, max=0, value=0, step=1, disabled=True,
                   aria_label=t(lang, "tl.position")),
                 h("div", class_="tl-strip", aria_label=t(lang, "tl.marks")), class_="tl-controls")
    calendar = h("div",
                 h("button", trusted(CHEVRON_LEFT), type="button", class_="tl-calnav prev", aria_label=t(lang, "tl.days_earlier")),
                 h("div", class_="tl-days", role="group", aria_label=t(lang, "tl.days")),
                 h("button", trusted(CHEVRON_RIGHT), type="button", class_="tl-calnav next", aria_label=t(lang, "tl.days_later")),
                 class_="tl-cal", hidden=True)
    speeds = cat(h("span", trusted(SPEED_ICON), class_="tl-speed-icon", title=t(lang, "tl.speed"), aria_hidden="true"), auto, speeds)
    # окно ролика над плеером (static/timelapse.js кладёт в .tl-modal-body плеер со страницы /watch)
    head = h("div", h("span", class_="tl-modal-time"),
             h("button", trusted(CLOSE_ICON), type="button", class_="tl-modal-x", aria_label=t(lang, "tl.clip_close")),
             class_="tl-modal-head")
    stage_clip = h("div", h("div", class_="tl-modal-body"),
                   h("button", trusted(CHEVRON_LEFT), type="button", class_="tl-clip-arrow tl-clip-prev", hidden=True,
                     aria_label=t(lang, "tl.clip_prev")),
                   h("button", trusted(CHEVRON_RIGHT), type="button", class_="tl-clip-arrow tl-clip-next", hidden=True,
                     aria_label=t(lang, "tl.clip_next")),
                   class_="tl-modal-stage")
    box = h("div", head, stage_clip,
            h("a", t(lang, "tl.clip_download"), href="#", class_="tl-modal-dl", download=True),
            class_="tl-modal-box", role="dialog", aria_modal="true")
    modal = h("div", box, class_="tl-modal", hidden=True)
    return h("div", stage, h("p", class_="tl-note", role="status"),
             h("div", speeds, class_="seg tl-speed", role="group", aria_label=t(lang, "tl.speed")),
             controls, calendar, modal,
             h("p", t(lang, "tl.keys"), class_="tl-keys"),
             class_="tl", data_cam=cam["id"], data_api=f"/timelapse/{cam['id']}", data_at=at)


def ptz_html(c, lang, csrf, opened=False):
    """Блок поворота и зума под плеером: переключатель и кнопки крестом (зум в центре), свёрнутые, кроме Live одной
    камеры (opened); весь скрыт, пока JS не узнает у /ptz/<камера>, что камера это умеет (и какие кнопки показать);
    без адреса ONVIF блока нет."""
    if not c.get("onvif_url"):
        return ""
    buttons = cat(
        h("button", trusted(icon), type="button", class_="ptz-btn", data_dir=d,
          aria_label=t(lang, "ptz." + d), title=t(lang, "ptz." + d)) for d, icon in PTZ_BUTTONS)
    pad = h("div", buttons, h("span", class_="ptz-msg", role="status"), class_="ptz-pad", hidden=not opened)
    toggle = h("button", t(lang, "ptz.toggle"), type="button", class_="ptz-toggle", aria_expanded="true" if opened else "false")
    return h("div", toggle, pad, class_="ptz", role="group",
             aria_label=t(lang, "ptz.group"), data_cam=c["id"], data_csrf=csrf, hidden=True)


def live_cam_html(c, lang, csrf="", link=False, ptz_open=False, share=False):
    """Плеер Live одной камеры: название, кадр, статус (его оживляет Player в static/main.js); csrf — для
    кнопок поворота (viewer и выше, не во встроенном плеере); link — название ведёт в Live только этой камеры;
    ptz_open — кнопки поворота сразу раскрыты (Live одной камеры); share — кнопка «Поделиться» (ссылки без входа камеры):
    только admin, её нет во встроенном плеере и на странице по ссылке."""
    audio = bool(c.get("audio"))
    wrap = h("div", h("video", muted=True, playsinline=True, controls=True),
             h("span", t(lang, "js.connecting"), class_="live-status"),
             h("button", trusted(SOUND_ICON), type="button", class_="live-sound", aria_label=t(lang, "live.sound_on"),
               title=t(lang, "live.sound_on")) if audio else "",
             h("a", trusted(SHARE_ICON), class_="live-share", href=f"/camera/{quote(c['id'], safe='')}/shares?from=live",
               aria_label=t(lang, "live.share"), title=t(lang, "live.share")) if share else "",
             class_="live-wrap", data_cam=c["id"], data_audio=audio)
    name = (h("h2", h("a", h("span", c["name"]), h("span", "›", aria_hidden="true", class_="go"),
                      href=f"/?tab=live&cam={quote(c['id'], safe='')}", aria_label=t(lang, "live.only_cam")),
              class_="camera-name link")
            if link else h("h2", c["name"], class_="camera-name"))
    return h("div", name, wrap, h("div", class_="live-note"),
             ptz_html(c, lang, csrf, ptz_open) if csrf else "", class_="cam has-share" if share else "cam")


def page_data(ice=(), live_base=None):
    """window.PAGE главной страницы: что подставлялось в JS через .format (адрес hls.js, ICE-серверы облака, пауза до HLS).
    live_base — страница по ссылке без входа: все запросы Live плеера идут под /s/<токен> (static/main.js)."""
    data = {"hlsUrl": f"/static/{HLS_JS_FILE}?v={ASSETS[HLS_JS_FILE][2]}",
            "webrtcFallbackMs": WEBRTC_FALLBACK * 1000, "iceServers": list(ice)}
    if live_base:
        data["liveBase"] = live_base
    return data


PAGE_SCRIPTS = ("app.js", "timelapse.js", "main.js")  # скрипты главной страницы по порядку; тексты для них — window.T


def render_embed(role, user, lang, cam_id, ice=()):
    """Встроенный Live (?tab=live&cam=ID&embed=1): только плеер одной камеры, без шапки, вкладок и заголовка.
    Камера не названа, закрыта пользователю, выключена или не существует — страница без плеера и с одним и тем же
    сообщением, чтобы по ответу нельзя было узнать, есть ли такая камера."""
    cam = next((c for c in user_cameras(user, role) if c["id"] == cam_id and c.get("enabled", True)), None)
    body = live_cam_html(cam, lang) if cam else h("p", t(lang, "live.embed_unavailable"), class_="empty")
    return render_template("page", lang, body_class="embed", chrome="", tabbar="", panels=body,
                           data_script=data_script(lang, PAGE_SCRIPTS, page_data(ice)))


def share_unavailable(lang, status_key="live.embed_unavailable"):
    """Страница ссылки без плеера: ссылка неизвестна, истекла, удалена, камера выключена или удалена — одно и то же
    сообщение, по ответу не понять, была ли такая ссылка; слишком много зрителей — своё."""
    return render_template("page", lang, body_class="embed", chrome="", tabbar="", panels=h("p", t(lang, status_key), class_="empty"),
                           data_script=data_script(lang, PAGE_SCRIPTS, page_data()), version="")


def render_share(lang, token, cam, ice=()):
    """Страница по ссылке без входа /s/<токен>: Live одной камеры, как встроенный (render_embed), без шапки, вкладок и
    кнопок поворота. Своя подпись «На экран Домой» (название камеры) и свой манифест; запросы плеера — под /s/<токен>."""
    base = f"/s/{token}"
    return render_template("page", lang, body_class="embed", chrome="", tabbar="", panels=live_cam_html(cam, lang),
                           data_script=data_script(lang, PAGE_SCRIPTS, page_data(ice, base)),
                           app_head=trusted(app_head(cam["name"], base + "/manifest.webmanifest")),
                           app_name=esc(cam["name"]), version="")


def share_manifest(token, cam):
    base = f"/s/{token}"
    return manifest_json(cam["name"], base, base, "#000000")


def render(active_tab, role="viewer", user="", vpage=1, lang=i18n.DEFAULT, cam_id=None, ice=(), csrf="", at=None):
    live_only = role == "liveviewer"
    if live_only or active_tab not in ("live",) + RECORD_TABS:
        active_tab = "live"
    cams = user_cameras(user, role)
    found = next((c for c in cams if c["id"] == cam_id), None)
    cam = found or (cams[0] if cams else None)
    at = at if found and valid_at(at) else None  # момент из push — только для камеры, которая названа и видна
    raw_dir, video_dir = cam_dirs(cam["id"]) if cam else ("", "")
    videos = [] if live_only or not cam else ARCHIVE.list_videos(cam["id"], pending=True)

    def cam_tabs(tab, items=None, first=None, active=None):
        """Подвкладки камер во «Видео» и Timelapse (переключатель): названия камер; стрелки по краям (static/main.js)
        появляются, когда полоса не помещается и её можно прокрутить. В Live items — включённые камеры, first — вкладка
        «Все» перед ними, active — открытая камера (None — «Все»)."""
        active = cam if items is None else active
        tabs = h("div", first or "",
                 (h("a", c["name"], class_="pill active" if c is active else "pill", href=f"/?tab={tab}&cam={c['id']}")
                  for c in (cams if items is None else items)), class_="horizon-pills camtabs")
        return h("div", tabs,
                 h("button", trusted(CHEVRON_LEFT), type="button", class_="camarr prev", hidden=True,
                   aria_label=t(lang, "cam.tabs_prev")),
                 h("button", trusted(CHEVRON_RIGHT), type="button", class_="camarr next", hidden=True,
                   aria_label=t(lang, "cam.tabs_next")), class_="camtabs-wrap")

    if not cam:
        videos_body = no_cameras(lang, role)
    elif videos:
        pages = max(1, -(-len(videos) // VIDEOS_PER_PAGE))
        vpage = min(max(1, vpage), pages)
        shown = videos[(vpage - 1) * VIDEOS_PER_PAGE: vpage * VIDEOS_PER_PAGE]
        # ролик, который ещё пишется или кодируется, — постер с надписью; JS заменит его роликом, когда тот готов
        prep = t(lang, "videos.preparing")

        def box_html(video_dir, n):  # рамка движения из <имя>.json детектора
            meta = ARCHIVE.video_meta(video_dir, n)
            return motion_box_html(meta["box"]) if meta and meta["box"] else ""

        def card(v):
            # ролик, который не сохранился, — только постер с надписью «Could not save the video», его не открыть
            name, state = v
            kind = {"ready": "card", "failed": "card failed"}.get(state, "card pending")
            return h("a", h("img", src=f"/thumb/{video_dir}/{name}.jpg{ARCHIVE.poster_version(video_dir, name)}", loading="lazy", alt=""),
                     box_html(video_dir, name) if state != "failed" else "",
                     h("span", trusted(PLAY_ICON), class_="play"), h("span", prep, class_="prep"), card_caption(name),
                     class_=kind, href=f"/watch/{cam['id']}/{name}",
                     data_vid=f"/vid/{cam['id']}/{name}.mp4" if kind == "card pending" else None)
        cells = grid_cells(shown, lambda v: v[0], card)
        nav = pager(vpage, pages, len(videos), VIDEOS_PER_PAGE, lang, f"/?tab=videos&cam={cam['id']}&vpage=")
        videos_body = cat(h("div", cam_tabs("videos"), class_="toolbar"), h("div", cells, class_="grid"), nav)
    else:
        videos_body = cat(h("div", cam_tabs("videos"), class_="toolbar"), h("p", t(lang, "videos.empty"), class_="empty"))

    if not cam:
        all_body = no_cameras(lang, role)
    else:
        all_body = cat(h("div", cam_tabs("all"), class_="toolbar"), timelapse_html(cam, lang, at))

    # Live: камеры в 1, 2 или 3 колонки (выбор хранится на устройстве, см. JS), над каждой — её название;
    # выключенных камер в Live нет, их записи остаются в «Видео» и в Timelapse
    live_cams = [c for c in cams if c.get("enabled", True)]
    ptz_csrf = csrf if csrf and not live_only else ""  # liveviewer не управляет камерами
    # ?tab=live&cam=ID — Live одной камеры (только включённая и доступная; иначе «Все»); выбор нигде не хранится
    # (cam в «Записях» — выбор их камеры, поэтому режим одной камеры только при tab=live)
    single = next((c for c in live_cams if c["id"] == cam_id), None) if len(live_cams) > 1 and active_tab == "live" else None
    can_share = role == "admin"  # ссылки без входа создаёт только admin
    live_body = cat(live_cam_html(c, lang, ptz_csrf, link=len(live_cams) > 1 and not single, share=can_share)
                    for c in live_cams)
    # «Переподключить»: в приложении на iPhone жест «потянуть» над видео не срабатывает (касания забирает плеер)
    reload_btn = h("button", trusted(RELOAD_ICON), type="button", class_="pill reload", id="live-reload",
                   aria_label=t(lang, "live.reload"), title=t(lang, "live.reload"))
    # при двух и более камерах над Live всегда полоса «Все» + камеры; «Все» (без cam) — сетка всех камер
    all_tab = h("a", t(lang, "live.all_cams"), class_="pill" if single else "pill active", href="/?tab=live")
    live_tabs = h("div", cam_tabs("live", live_cams, all_tab, single), class_="toolbar") if len(live_cams) > 1 else ""
    if single:
        live_body = cat(live_tabs, h("div", reload_btn, class_="horizon-pills livecols"),
                        h("div", live_cam_html(single, lang, ptz_csrf, ptz_open=True, share=can_share), class_="live-single"))
    elif len(live_cams) > 1:
        # на телефоне 1/2/3, на широком экране (от 1024 px) 2/3/4: лишнее прячет CSS (.only-narrow, .only-wide)
        cols = cat(
            h("button", trusted(COLS_ICON[n]), type="button",
              class_="pill" + (" active" if n == 1 else "") + (" only-narrow" if n == 1 else " only-wide" if n == 4 else ""),
              data_cols=n, aria_label=t(lang, "live.columns", n=n), title=t(lang, "live.columns", n=n))
            for n in (1, 2, 3, 4))
        live_body = cat(live_tabs, h("div", h("div", cols, class_="seg"), reload_btn, class_="horizon-pills livecols"),
                        h("div", live_body, class_="live-grid", data_cols=1))
    elif live_cams:
        live_body = cat(h("div", reload_btn, class_="horizon-pills livecols"), live_body)
    live_body = live_body or no_cameras(lang, role)

    def panel(tab, body):
        head, switch = t(lang, "tab." + ("records" if tab in RECORD_TABS else tab)), ""
        if tab in RECORD_TABS:  # Timelapse / Видео
            switch = h("div", (h("button", t(lang, "tab." + k), type="button", class_="pill active" if k == tab else "pill", data_go=k)
                               for k in RECORD_TABS), class_="seg recseg")
        return h("div", h("h1", head, class_="large"), switch, body, class_="panel", data_panel=tab,
                 data_single=bool(single) if tab == "live" else None, hidden=active_tab != tab)
    panels = cat(panel("live", live_body), "" if live_only else cat(panel("videos", videos_body), panel("all", all_body)))
    bell = ("" if live_only else h("button", trusted(BELL_ICON), class_="bell", id="bell", title=t(lang, "bell"),
                                   aria_label=t(lang, "bell"), data_csrf=csrf))
    chrome = render_template("chrome", lang, brand=brand_html(lang, "appname"), bell=bell, clock=clock_html())
    return render_template("page", lang, body_class="tabbed", chrome=chrome,
                           tabbar=tab_bar(lang, role, active_tab, switch=True, user=user), panels=panels,
                           data_script=data_script(lang, PAGE_SCRIPTS, page_data(ice)))


GO2RTC_PROBE_URL = "http://127.0.0.1:1984/api/streams?video=all&audio=all&src="  # + ID камеры: кодеки её потока


AUDIO_CODECS = ("aac", "pcma", "pcmu", "opus", "pcm", "mp3")
CODEC_NAMES = {"h264": "H.264", "h265": "H.265", "hevc": "H.265", "pcma": "G.711 (PCMA)", "pcmu": "G.711 (PCMU)",
               "pcm_alaw": "G.711 (PCMA)", "pcm_mulaw": "G.711 (PCMU)",
               "aac": "AAC", "opus": "Opus", "mp3": "MP3", "pcm": "PCM"}


def is_audio_codec(name):
    """Кодек звука по имени: go2rtc называет G.711 то pcma/pcmu, то pcm_alaw/pcm_mulaw (любой pcm_*); видео-кодеком
    такое имя считать нельзя, даже если звук идёт в потоке первым."""
    return name in AUDIO_CODECS or name.startswith("pcm")


_codecs = {}  # ID камеры -> (когда спросили, (видео, звук)): «Статус» не спрашивает go2rtc при каждом открытии


def camera_codecs(cam_id, max_age=0):
    """Кодеки основного потока камеры по go2rtc: (видео, звук) — h264, h265, pcma…; None — нет или не ответил.
    max_age — сколько секунд можно отвечать прошлым ответом."""
    cached = _codecs.get(cam_id)
    if max_age and cached and time.time() - cached[0] < max_age:
        return cached[1]
    try:
        with urllib.request.urlopen(GO2RTC_PROBE_URL + quote(cam_id), timeout=5) as resp:
            text = resp.read(200_000).decode("utf-8", errors="replace")
    except (urllib.error.URLError, OSError, ValueError):
        return None, None
    codecs = re.findall(r'"codec_name":\s*"([a-z0-9_]+)"', text)
    found = (next((c for c in codecs if not is_audio_codec(c)), None), next((c for c in codecs if is_audio_codec(c)), None))
    _codecs[cam_id] = (time.time(), found)
    return found


def camera_audio_codec(cam_id):
    """Кодек звука камеры по go2rtc (aac, pcma, pcmu, opus…), или None: звука нет или go2rtc не ответил."""
    return camera_codecs(cam_id)[1]


def hls_audio_args(cam):
    """Звук в HLS: только AAC и только без перекодирования (MPEG-TS берёт его как есть); иначе HLS без звука."""
    if cam and cam.get("audio") and camera_audio_codec(cam["id"]) == "aac":
        return ["-map", "0:v:0", "-map", "0:a:0", "-c", "copy"]
    return ["-an", "-c:v", "copy"]


class LiveStream:
    """HLS-трансляция камеры по запросу: ffmpeg без перекодирования, работает, пока плеер запрашивает поток."""

    def __init__(self, cam_id):
        self.cam_id = cam_id
        self.dir = os.path.join(LIVE_DIR, cam_id)
        self.lock = threading.Lock()
        self.proc = None
        self.last_access = 0.0
        threading.Thread(target=self._reaper, daemon=True).start()

    def touch(self):
        with self.lock:
            self.last_access = time.time()
            if self.proc is None or self.proc.poll() is not None:
                shutil.rmtree(self.dir, ignore_errors=True)
                os.makedirs(self.dir, exist_ok=True)
                self.proc = subprocess.Popen(
                    [
                        "ffmpeg", "-loglevel", "error", "-rtsp_transport", "tcp",
                        "-i", zorcam_config.local_rtsp_url(self.cam_id),
                        *hls_audio_args(camera(self.cam_id)), "-f", "hls", "-hls_time", "1", "-hls_list_size", "6",
                        "-hls_flags", "delete_segments+independent_segments+omit_endlist",
                        "-hls_segment_filename", os.path.join(self.dir, "seg_%05d.ts"),
                        os.path.join(self.dir, "stream.m3u8"),
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    env=CHILD_ENV,
                )

    def _reaper(self):
        while True:
            time.sleep(5)
            with self.lock:
                if self.proc is None or time.time() - self.last_access < LIVE_IDLE_TIMEOUT:
                    continue
                self.proc.terminate()
                try:
                    self.proc.wait(5)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait()
                self.proc = None
                shutil.rmtree(self.dir, ignore_errors=True)

    def wait_playlist(self, timeout=12):
        path = os.path.join(self.dir, "stream.m3u8")
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                with open(path) as f:
                    text = f.read()
                if text.count("#EXTINF") >= 2:
                    return text
            except FileNotFoundError:
                pass
            time.sleep(0.3)
        return None


_lives_lock = threading.Lock()
LIVES = {}  # ID камеры -> LiveStream, создаётся при первом запросе HLS


def live_stream(cam_id):
    with _lives_lock:
        if cam_id not in LIVES:
            LIVES[cam_id] = LiveStream(cam_id)
        return LIVES[cam_id]


try:
    PUSH = webpush.PushService() if webpush else None
except Exception as e:  # например, нет прав на /var/lib/zorcam-nvr/config
    PUSH = None
    print(f"push notifications disabled: {e}", flush=True)
_push_lock = threading.Lock()
_last_push = {}  # ID камеры -> время последнего push о движении


def log(msg):
    """Строка в журнал одной записью: print пишет текст и перевод строки отдельно, и строки потоков склеивались."""
    sys.stdout.write(f"[{datetime.now().isoformat(timespec='seconds')}] {msg}\n")
    sys.stdout.flush()


try:
    YANDEX = yandex.Yandex(log=log, enabled=lambda: bool(yandex_cloud_url()))
except Exception as e:  # например, нет прав на /var/lib/zorcam-nvr/config
    YANDEX = None
    print(f"yandex smart home disabled: {e}", flush=True)


try:
    MQTT = mqtt.Mqtt(cameras=lambda: cameras(), version=VERSION, log=log)
except Exception as e:  # например, нет прав на /var/lib/zorcam-nvr/config
    MQTT = None
    print(f"mqtt disabled: {e}", flush=True)


SHARES = shares.Shares(log=log, max_viewers=lambda: SHARE_VIEWERS_MAX)

_host_ips = {}  # имя -> (IP, когда узнали): DNS не на каждое подключение; не больше HOST_IPS_MAX (Host задаёт клиент)
_host_ips_lock = threading.Lock()


def host_ip(host):
    """IP адреса, по которому открыта галерея (домен DDNS или внешний IP), или None."""
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        pass
    cached = _host_ips.get(host)
    if cached and time.time() - cached[1] < 300:
        return cached[0]
    try:
        ip = socket.getaddrinfo(host, None, socket.AF_INET)[0][4][0]
    except (OSError, IndexError):
        ip = None
    with _host_ips_lock:
        _host_ips.pop(host, None)  # порядок словаря — порядок обновления: лишним уходит самая давняя запись
        _host_ips[host] = (ip, time.time())
        while len(_host_ips) > HOST_IPS_MAX:
            del _host_ips[next(iter(_host_ips))]
    return ip


ICE_URL_RE = re.compile(r"turns?:[a-z0-9.-]+(:\d{1,5})?(\?transport=(udp|tcp))?")


def cloud_ice(raw):
    """TURN-серверы облака из X-Zorcam-Ice (облако добавляет их к каждому запросу через туннель): список для
    RTCPeerConnection. Только понятное: адреса turn:/turns:, логин и пароль — короткие строки; иначе []."""
    try:
        servers = json.loads(raw or "[]")
    except ValueError:
        return []
    if not isinstance(servers, list) or len(servers) > 4:
        return []
    out = []
    for srv in servers:
        if not isinstance(srv, dict):
            return []
        urls, user, cred = srv.get("urls"), srv.get("username"), srv.get("credential")
        if (not isinstance(urls, list) or not urls or len(urls) > 4
                or not all(isinstance(u, str) and ICE_URL_RE.fullmatch(u) for u in urls)
                or not all(isinstance(v, str) and 0 < len(v) <= 256 and v.isprintable() for v in (user, cred))):
            return []
        out.append({"urls": urls, "username": user, "credential": cred})
    return out


def add_candidates(sdp, ip, port=WEBRTC_PORT):
    """Дописать в SDP-ответ go2rtc кандидатов ip:port (UDP и TCP) в каждый медиараздел, если их там нет:
    браузер из интернета подключится по тому же адресу, по которому открыл галерею."""
    if f" {ip} {port} " in sdp:
        return sdp
    eol = "\r\n" if "\r\n" in sdp else "\n"
    extra = [f"a=candidate:zorcam1 1 udp 2130706431 {ip} {port} typ host",
             f"a=candidate:zorcam2 1 tcp 2130706430 {ip} {port} typ host tcptype passive"]
    lines = sdp.split(eol)
    tail = []
    while lines and lines[-1] == "":
        tail.append(lines.pop())
    out, in_media = [], False
    for line in lines:  # в конец каждого m=-раздела
        if line.startswith("m="):
            if in_media:
                out += extra
            in_media = True
        out.append(line)
    if in_media:
        out += extra
    return eol.join(out + tail)


def sdp_candidates(sdp):
    """'udp 1.2.3.4:8555 host, ...' из строк a=candidate SDP-ответа."""
    out = []
    for line in sdp.splitlines():
        if line.startswith("a=candidate:"):
            f = line.split()
            if len(f) >= 8:
                out.append(f"{f[2].lower()} {f[4]}:{f[5]} {f[7]}")
    return ", ".join(out) or "none"


def thumb_path(dirname, name):
    """Путь к превью кадра (создаётся при первом запросе); при ошибке — исходный кадр."""
    src = os.path.join(BASE_DIR, dirname, name)
    dst = os.path.join(THUMB_DIR, dirname, name)
    try:
        if os.path.getmtime(dst) >= os.path.getmtime(src):
            return dst
    except OSError:
        pass
    try:
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        with Image.open(src) as img:
            img.draft("RGB", (THUMB_SIZE[0] * 2, THUMB_SIZE[1] * 2))  # JPEG декодируется сразу в уменьшенном виде
            img = img.convert("RGB")
            img.thumbnail(THUMB_SIZE)
            tmp = f"{dst}.{threading.get_ident()}.tmp"
            img.save(tmp, "JPEG", quality=72)
        os.replace(tmp, dst)
        return dst
    except Exception as e:
        log(f"thumb error {dirname}/{name}: {e}")
        return src


def prune_thumbs():
    while True:
        time.sleep(THUMB_PRUNE_INTERVAL)
        try:
            dirnames = os.listdir(THUMB_DIR)
        except FileNotFoundError:
            continue
        for dirname in dirnames:
            try:
                names = os.listdir(os.path.join(THUMB_DIR, dirname))
            except FileNotFoundError:
                continue
            for name in names:
                if not os.path.exists(os.path.join(BASE_DIR, dirname, name)):
                    try:
                        os.remove(os.path.join(THUMB_DIR, dirname, name))
                    except OSError:
                        pass


def run_quiet(cmd, timeout=3):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=CHILD_ENV).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def usb_disks():
    """USB-диски для записей (без системного): тот же отбор, что у root-сервиса zorcam-nvr-storage."""
    try:
        return zorcam_storage.usb_disks(json.loads(run_quiet(zorcam_storage.LSBLK, timeout=5) or "{}"))
    except ValueError:
        return []


def storage_disk():
    """Выбранный для записей диск (disk.json пишет zorcam-nvr-storage) или None — записи на SD-карте."""
    return zorcam_storage.read_json(zorcam_storage.DISK_FILE)


def fmt_bytes(n, lang):
    for unit in ("b", "kb", "mb", "gb"):
        if n < 1024 or unit == "gb":
            name = t(lang, "units." + unit)
            return f"{n:.0f} {name}" if unit == "b" else f"{n:.1f} {name}"
        n /= 1024


def record_files(base):
    """(время изменения, путь, байт) всех записей всех камер; недописанные .part не трогаются."""
    try:
        dirs = [e.path for e in os.scandir(base)
                if e.name != zorcam_storage.STAGING_DIR and e.is_dir(follow_symlinks=False)]
    except OSError:
        return
    for d in dirs:
        try:
            with os.scandir(d) as it:
                for e in it:
                    if e.name.endswith(".part"):
                        continue
                    try:
                        if e.is_file():
                            st = e.stat()
                            yield st.st_mtime, e.path, st.st_size
                    except OSError:
                        pass
        except OSError:
            pass


def free_disk(base, need, batch=2000):
    """Удалить самые старые записи (у ролика — вместе с постером), пока не освободится need байт.
    Кадров может быть сотни тысяч: в памяти держатся только batch самых старых, обход повторяется.
    Возвращает (удалено файлов, освобождено байт)."""
    removed = freed = 0
    while freed < need:
        before = removed
        for _mtime, path, _size in heapq.nsmallest(batch, record_files(base)):
            stem, ext = os.path.splitext(path)
            # ролик — вместе с постером, метаданными детектора и меткой несохранённого
            pair = [path] + ([p for p in (stem + ".jpg", stem + ".mp4", stem + ".json", stem + ".failed") if p != path]
                             if os.path.basename(os.path.dirname(path)).endswith("_videos") else [])
            for p in pair:
                try:
                    info = os.stat(p, follow_symlinks=False)
                    size = info.st_size if info.st_nlink == 1 else 0
                    os.remove(p)
                except OSError:
                    continue
                removed, freed = removed + 1, freed + size
            if freed >= need:
                break
        if removed == before:  # удалять больше нечего
            break
    return removed, freed


# ---------------------------------------------------------------- мониторинг

CAMERA_OUTAGE_FILE = "/dev/shm/zorcam_camera_outage.json"


class Health:
    """Check camera and device health, notify the admin of multi-camera outages, and prune expired recordings."""

    def __init__(self, *, outage_file=CAMERA_OUTAGE_FILE):
        self.lock = threading.Lock()
        self.started = time.time()
        self.checks = {}      # ключ -> (ok, Msg)
        self.problems = {}    # ключ -> {"since"}
        self.events = collections.deque(maxlen=30)  # (время, Msg заголовка, Msg текста, исправлено ли)
        self.checked = None
        self.interval = max(10, CFG.get("health", "check_interval"))
        self.memory_high = None  # (счётчик high, время) прошлой проверки
        self.outage_file = os.fspath(outage_file)
        self.outage_since = None
        self.outage_pending = set()
        self.health_push_lock = threading.Lock()
        self.health_push_queue = collections.deque(maxlen=zorcam_config.CLIP_ALERT_LIMIT + 8)
        self.health_push_running = False
        self.clip_events = set()
        self.pending_pushes = set()
        self.load_outage()

    def load_outage(self):
        def open_state(path, flags):
            return os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)

        try:
            with open(self.outage_file, encoding="utf-8", opener=open_state) as f:
                info = os.fstat(f.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
                    return
                state = json.loads(f.read(65536))
        except (OSError, ValueError, RecursionError):
            return
        if not isinstance(state, dict):
            return
        since, pending = state.get("since"), state.get("pending")
        if (type(since) not in (int, float) or not 0 < since < 253402300800
                or not isinstance(pending, list) or not pending
                or not all(isinstance(key, str) and key.startswith("frames:") for key in pending)):
            return
        self.outage_since = since
        self.outage_pending = set(pending)
        self.record_outage_event(since, recovered=False)

    def save_outage(self):
        temporary = None
        try:
            if self.outage_since is None:
                os.unlink(self.outage_file)
                return
            state = {"since": self.outage_since, "pending": sorted(self.outage_pending)}
            directory = os.path.dirname(os.path.abspath(self.outage_file))
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory,
                                             prefix=".zorcam_camera_outage.", delete=False) as f:
                temporary = f.name
                json.dump(state, f)
            os.replace(temporary, self.outage_file)
            temporary = None
        except FileNotFoundError:
            if self.outage_since is not None:
                log("camera outage: temporary state is unavailable")
        except OSError:
            log("camera outage: temporary state is unavailable")
        finally:
            if temporary is not None:
                try:
                    os.unlink(temporary)
                except OSError:
                    pass

    def record_outage_event(self, now, recovered):
        key = "health.event_camera_outage_recovered" if recovered else "health.event_camera_outage"
        title, body = Msg(key), Msg(key + "_body")
        self.events.appendleft((now, title, body, recovered))
        return title, body

    def evaluate_outage(self, checks, fresh_frames, now):
        """Health.lock is held. Grace periods and removal do not confirm a camera's recovery."""
        overdue = {key for key, (ok, _) in checks.items() if key.startswith("frames:") and not ok}
        if self.outage_since is None:
            if len(overdue) < 2:
                return None
            self.outage_since, self.outage_pending = now, overdue
            self.save_outage()
            return self.record_outage_event(now, recovered=False)

        # Keep temporarily disabled cameras while at least one enabled camera still needs a fresh frame.
        pending = (self.outage_pending - fresh_frames) | overdue
        if pending & checks.keys():
            if pending != self.outage_pending:
                self.outage_pending = pending
                self.save_outage()
        else:
            self.outage_since, self.outage_pending = None, set()
            self.save_outage()
            if not pending:
                return self.record_outage_event(now, recovered=True)
        return None

    def queue_health_push(self, title, body, clip=None):
        if PUSH is None:
            if clip:
                zorcam_config.claim_clip_failure(clip)
            return
        with self.health_push_lock:
            if clip in self.pending_pushes:
                return
            if len(self.health_push_queue) == self.health_push_queue.maxlen:
                log("admin health push: delivery queue is full")
                return
            self.health_push_queue.append((title, body, clip))
            if clip:
                self.pending_pushes.add(clip)
            if not self.health_push_running:
                threading.Thread(target=self.send_health_pushes, daemon=True).start()
                self.health_push_running = True

    def send_health_pushes(self):
        while True:
            with self.health_push_lock:
                if not self.health_push_queue:
                    self.health_push_running = False
                    return
                title, body, clip = self.health_push_queue.popleft()
            try:
                if not clip or zorcam_config.claim_clip_failure(clip):
                    admin_health_push(title, body)
            except Exception:
                log("admin health push: delivery failed")
            finally:
                if clip:
                    with self.health_push_lock:
                        self.pending_pushes.discard(clip)

    def capture_status(self, cam_id):
        try:
            with open(zorcam_config.capture_status_file(cam_id)) as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    def run_checks(self, *, fresh_frames=None):
        now = time.time()
        checks = {}
        limit = CFG.get("health", "no_frames_seconds")
        for cam in (c for c in cameras() if c.get("enabled", True)):  # кадры каждой включённой камеры: ключ frames:<id>
            key = "frames:" + cam["id"]
            st = self.capture_status(cam["id"])
            last = (st or {}).get("last_frame")
            err = capture_error(st)
            if last:
                age = now - last
                # детектор не получает кадров (Live при этом может работать): «Дом: детектор движения — нет кадров 40 мин»
                text = Msg("health.no_frames_for" if age > limit else "health.last_frame",
                           ago=lambda lang, age=age: fmt_ago(age, lang))
                if age > limit and err:
                    text = Msg("health.with_error", text=text, error=err)
                checks[key] = (age <= limit, text)
                if age <= limit and fresh_frames is not None:
                    fresh_frames.add(key)
            else:
                waited = now - max(self.started, (st or {}).get("started") or 0)
                text = Msg("health.no_frames_yet")
                checks[key] = (waited <= limit, Msg("health.with_error", text=text, error=err) if err else text)

        # оба сервиса одним вызовом systemctl, по строке на сервис; пусто — systemctl недоступен (запуск не на Pi)
        states = run_quiet(["systemctl", "is-active", "zorcam-nvr-capture", "zorcam-nvr-go2rtc"]).split()
        for key, state in zip(("capture", "go2rtc"), states, strict=False):
            checks[key] = (state == "active", Msg("health.running") if state == "active" else Raw(state))

        try:
            free_mb = shutil.disk_usage(BASE_DIR).free / 1048576
            checks["disk"] = (free_mb >= CFG.get("health", "min_free_disk_mb"),
                              Msg("health.free", free=lambda lang: fmt_bytes(free_mb * 1048576, lang)))
        except OSError:
            pass
        disk = storage_disk()
        if disk:  # диск для записей выбран: подключён ли он (нет — записи идут на SD-карту)
            on = os.path.ismount(BASE_DIR)
            checks["storage"] = (on, Msg("health.storage_disk" if on else "health.storage_missing", model=disk["model"]))
        temp = cpu_temp()
        if temp is not None:
            checks["temp"] = (temp <= CFG.get("health", "max_cpu_temp"), Raw(f"{temp:.1f} °C"))
        memory = self.memory_check(now)
        if memory:
            checks["memory"] = memory
        return checks

    def memory_check(self, now):
        """Хватает ли памяти детектору: прирост счётчика high с прошлой проверки. None — нет данных (не Pi,
        первая проверка, сервис перезапущен)."""
        try:
            with open(CAPTURE_MEMORY_EVENTS) as f:
                high = int(next(line.split()[1] for line in f if line.startswith("high ")))
        except (OSError, ValueError, StopIteration, IndexError):
            return None
        prev, self.memory_high = self.memory_high, (high, now)
        if prev is None or high < prev[0]:
            return None
        n, minutes = high - prev[0], max(1, round((now - prev[1]) / 60))
        if n <= MEMORY_HIGH_LIMIT:
            return True, Msg("health.memory_ok")
        return False, Msg("health.memory_short", n=n, minutes=minutes)

    def evaluate(self, checks, *, fresh_frames=frozenset()):
        now = time.time()
        with self.lock:
            outage_was_active = self.outage_since is not None
            notification = self.evaluate_outage(checks, fresh_frames, now)
            group_camera_events = outage_was_active or self.outage_since is not None
            self.checks, self.checked = checks, now
            for key in [k for k in self.problems if k not in checks]:  # удалённая камера: её проблем больше нет
                del self.problems[key]
            for key, (ok, text) in checks.items():
                separate_event = not (group_camera_events and key.startswith("frames:"))
                prob = self.problems.get(key)
                if not ok and prob is None:
                    self.problems[key] = {"since": now}
                    if separate_event:
                        title = Msg("health.event_problem", title=check_title(key))
                        self.events.appendleft((now, title, text, False))
                    log(f"health: problem {key}: {text}")
                elif ok and prob is not None:
                    del self.problems[key]
                    if separate_event:
                        title = Msg("health.event_recovered", title=check_title(key))
                        self.events.appendleft((now, title, text, True))
                    log(f"health: recovered {key}: {text}")
            self.write_summary(checks, now)
        if notification:
            self.queue_health_push(*notification)
        failures = zorcam_config.clip_failures()
        title, body = Msg("health.clip_failed"), Msg("health.clip_failed_body")
        with self.lock:
            self.clip_events.intersection_update(key for _, key, _ in failures)
            for when, key, _ in failures:
                if key not in self.clip_events:
                    self.events.appendleft((when, title, body, False))
                    self.clip_events.add(key)
        for _, key, seen in failures:
            if not seen:
                self.queue_health_push(title, body, key)

    def write_summary(self, checks, now):
        """Итог проверок для отчёта в админку облака (zorcam-nvr-cloud читает его раз в час): только ключи, итог и
        текст проблем по-английски, без названий камер."""
        data = {"checked": now, "checks": {}}
        for key, (ok, text) in checks.items():
            item = {"ok": bool(ok)}
            if not ok:
                item["text"] = text.text("en")[:200]
                item["since"] = (self.problems.get(key) or {}).get("since")
            data["checks"][key] = item
        try:
            zorcam_config._atomic_write(zorcam_cloud.HEALTH_FILE, json.dumps(data), 0o644)
        except OSError as e:
            log(f"health: cannot write {zorcam_cloud.HEALTH_FILE}: {e}")

    def cleanup(self):
        """Сроки хранения каждой камеры (frames_days, videos_days в cameras.json); папки камер, уже удалённых
        из cameras.json, — по срокам по умолчанию."""
        defaults = {k: d for k, d, *_ in zorcam_config.CAMERA_FIELDS}
        ages = {}
        for cam in cameras():
            raw_dir, video_dir = cam_dirs(cam["id"])
            ages[raw_dir], ages[video_dir] = cam["frames_days"] * 86400, cam["videos_days"] * 86400
        now = time.time()
        try:
            dirnames = [e.name for e in os.scandir(BASE_DIR)
                        if e.name != zorcam_storage.STAGING_DIR and e.is_dir(follow_symlinks=False)]
        except OSError:
            dirnames = []
        for dirname in dirnames:
            is_videos = dirname.endswith("_videos")
            max_age = ages.get(dirname, defaults["videos_days" if is_videos else "frames_days"] * 86400)
            count = size = 0  # что осталось после очистки: для «Настройки» → «Камеры» (RECORDINGS_STATS)
            try:
                with os.scandir(os.path.join(BASE_DIR, dirname)) as it:
                    for e in it:
                        try:
                            if not e.is_file():
                                continue
                            st = e.stat()
                            if now - st.st_mtime > max_age:
                                os.remove(e.path)
                                continue
                            # у ролика числом считается его постер .jpg (рядом .mp4, .json, .failed), байты — всех
                            count += e.name.endswith(".jpg") if is_videos else 1
                            size += st.st_size
                        except OSError:
                            pass
            except OSError:
                continue
            RECORDINGS_STATS[dirname] = (count, size, time.time())

    def free_space(self):
        """Места меньше min_free_disk_mb (сроки хранения не успевают): удалить самые старые записи всех камер.
        Проверка «Место на диске» после этого в норме, поэтому очистка записана в события отдельно."""
        limit = CFG.get("health", "min_free_disk_mb")
        try:
            free = shutil.disk_usage(BASE_DIR).free
        except OSError:
            return
        if free >= limit * 1048576:
            return
        removed, freed = free_disk(BASE_DIR, (limit + FREE_MARGIN_MB) * 1048576 - free)
        free_now = free + freed
        log(f"low disk: {free // 1048576} MB free, below {limit} MB: removed {removed} oldest files "
            f"({freed // 1048576} MB), {free_now // 1048576} MB free now")
        text = Msg("health.disk_cleanup", limit=lambda lang: fmt_bytes(limit * 1048576, lang), removed=removed,
                   freed=lambda lang: fmt_bytes(freed, lang), free=lambda lang: fmt_bytes(free_now, lang))
        now = time.time()
        with self.lock:
            self.events.appendleft((now, Msg("health.event_disk_cleanup"), text, False))

    def loop(self):
        cleaned = 0.0
        while True:
            try:
                if time.time() - cleaned >= CLEANUP_INTERVAL:
                    self.cleanup()
                    cleaned = time.time()
                self.free_space()
                fresh_frames = set()
                checks = self.run_checks(fresh_frames=fresh_frames)
                self.evaluate(checks, fresh_frames=fresh_frames)
            except Exception as e:
                log(f"health check error: {e}")
            time.sleep(self.interval)


def restart_self(reason, delay=1.0):
    """Выйти, чтобы systemd (Restart=always) запустил галерею с новыми настройками."""
    if not os.environ.get("INVOCATION_ID"):  # не под systemd — перезапускать некому
        log(f"{reason}; restart the gallery to apply")
        return
    log(f"{reason}, restarting")

    def _exit():
        time.sleep(delay)
        os._exit(0)
    threading.Thread(target=_exit, daemon=True).start()


def config_watch_loop():
    # только zorcam.conf: камеры (cameras.json) и их пароли галерея перечитывает сама, без перезапуска
    sig = zorcam_config.signature((zorcam_config.CONFIG_FILE,))
    while True:
        time.sleep(10)
        if zorcam_config.signature((zorcam_config.CONFIG_FILE,)) != sig:
            restart_self("zorcam.conf changed", delay=0)
            return


def watchdog_loop(activity):
    if os.environ.get("NOTIFY_SOCKET"):
        gallery_watch.Watchdog(activity, lambda: gallery_watch.probe(PORT, SESSION_COOKIE),
                               zorcam_config.sd_notify, log).loop()


def cpu_temp():
    try:
        with open("/sys/class/thermal/thermal_zone0/temp") as f:
            return int(f.read()) / 1000
    except (OSError, ValueError):
        return None


def fmt_ago(sec, lang):
    sec = int(sec)
    if sec < 90:
        return t(lang, "dur.sec", n=sec)
    if sec < 5400:
        return t(lang, "dur.min", n=sec // 60)
    return t(lang, "dur.hm", h=sec // 3600, m=sec % 3600 // 60)


def capture_error(st):
    """Последняя ошибка камеры из файла состояния zorcam-nvr-capture (Msg) или None."""
    data = (st or {}).get("last_error_msg")
    if not isinstance(data, dict):
        return None
    reason = Msg.from_dict(data.get("reason"))
    detail = data.get("detail")
    if detail:
        detail = re.sub(re.escape(zorcam_config.LOCAL_RTSP) + r"[A-Za-z0-9_-]+(?:\.sub)?", "RTSP", detail)
    return Msg("capture.with_detail", reason=reason, detail=detail) if detail else reason


# язык, выбранный в «Настройках», хранится на самом устройстве (в приложении или браузере): cookie, а не на Pi
LANG_COOKIE = "zorcam_lang"


def push_lang(sub):
    """Язык уведомления для подписки: выбранный на этом устройстве (pick), иначе [language] language, при auto —
    язык устройства; оба сохранены в подписке."""
    return (i18n.normalize(sub.get("pick")) or i18n.normalize(LANG_SETTING)
            or i18n.normalize(sub.get("lang")) or i18n.DEFAULT)


def check_title(key):
    """Название проверки: frames:<id> — «<название камеры>: детектор движения», остальные — check.<ключ>."""
    if key.startswith("frames:"):
        cam = camera(key[len("frames:"):])
        return Msg("check.frames_of", name=cam["name"]) if cam else Msg("st.frames")
    return Msg("check." + key)


def fmt_clock(ts):
    return datetime.fromtimestamp(ts).strftime("%H:%M %d.%m")


HEALTH = Health()


# ---------------------------------------------------------------- страница «Настройки»

def status_rows(lang):
    """Разделы «Состояние Zorcam» (итог, общие проверки, журнал событий) и «Состояние камер» (кадры, детектор,
    переподключения, ошибка каждой камеры) — оба видны и на iPhone. Возвращает (строки, строки камер)."""
    na = t(lang, "not_found")

    def row(label, value, cls="", sub=None, sub_cls=""):
        return (label, value, "muted" if value == na else cls, sub, sub_cls)

    with HEALTH.lock:
        checks, checked, problems = dict(HEALTH.checks), HEALTH.checked, dict(HEALTH.problems)
        events = list(HEALTH.events)
    # кодеки включённых камер — у go2rtc, разом (по 5 с на камеру по очереди «Статус» открывался бы долго)
    codecs = {}
    on = [c["id"] for c in cameras() if c.get("enabled", True)]
    probes = [threading.Thread(target=lambda i=i: codecs.__setitem__(i, camera_codecs(i, max_age=300)), daemon=True)
              for i in on]
    for p in probes:
        p.start()
    for p in probes:
        p.join(6)
    # версия надстройки (brand.json) — рядом с редакцией: «Версия» остаётся версией ядра
    edition = " ".join(filter(None, (t(lang, "edition." + zorcam_config.edition()), BRAND.version)))
    rows = [row(t(lang, "st.version"), VERSION), row(t(lang, "st.edition"), edition)]
    serial = zorcam_config.device_serial()  # device.json пишет установщик надстройки; у NVR его нет
    if serial:
        rows.append(row(t(lang, "st.serial"), serial))
    model, ram = device_info()
    if model or ram:
        rows.append(row(t(lang, "st.device"), "\n".join(  # две строки: модель, ОЗУ под ней (.v — pre-line)
            [model] * bool(model) + [t(lang, "st.ram", size=fmt_ram(lang, ram))] * bool(ram))))
    # только совет, янтарным: не проверка и не тревога (в «Итог» не входит); всё в порядке — строки нет
    net = zorcam_config.network_state()
    if net["via"] == "wifi":
        rows.append(row(t(lang, "st.network"), t(lang, "st.network_wifi"), cls="warn",
                        sub=t(lang, "st.network_why_wifi"), sub_cls="warn"))
    elif net["wifi"] or net["bluetooth"]:
        radio = "both" if net["wifi"] and net["bluetooth"] else "wifi" if net["wifi"] else "bt"
        rows.append(row(t(lang, "st.network"), t(lang, f"st.network_radio_{radio}"), cls="warn",
                        sub=t(lang, "st.network_why_radio"), sub_cls="warn"))
    if ENVIRONMENT != "prod":
        rows.append(row(t(lang, "st.environment"), ENVIRONMENT))
    ext = stun.snapshot()  # внешний адрес для WebRTC из интернета: не определён — янтарным, это не тревога
    if ext["checked"]:
        host = ext["server"].rsplit(":", 1)[0] if ext["ip"] else None  # адрес STUN без порта
        rows.append(row(t(lang, "st.external"), t(lang, "st.external_ok", ip=ext["ip"], server=host) if ext["ip"]
                        else t(lang, "st.external_none"), cls="" if ext["ip"] else "warn",
                        sub=None if ext["ip"] else t(lang, "st.external_why_cgnat" if ext["why"] else "st.external_why"),
                        sub_cls="warn"))
    if MQTT is not None and MQTT.enabled():  # брокер недоступен — янтарным: это не неисправность устройства
        st = MQTT.status()
        where = {"host": st["host"], "port": st["port"]}
        if st["state"] == "connected":
            rows.append(row(t(lang, "st.mqtt"), t(lang, "st.mqtt_ok", **where)))
        elif st["error"]:
            rows.append(row(t(lang, "st.mqtt"), t(lang, "st.mqtt_none", **where), cls="warn",
                            sub=st["error"].text(lang), sub_cls="warn"))
        else:
            rows.append(row(t(lang, "st.mqtt"), t(lang, "st.mqtt_connecting", **where)))
    tz = pi_timezone()  # время записей и снимков; пояс сменили, а сервисы не перезапущены — красным
    rows.append(row(t(lang, "st.timezone"), f'{tz["name"]} ({tz["offset"]})', cls="bad" if tz["pending"] else "",
                    sub=t(lang, "st.tz_pending", zone=tz["pending"]) if tz["pending"] else None, sub_cls="bad"))
    if checked is None:
        rows.append(row(t(lang, "st.check"), t(lang, "st.not_yet")))
    else:
        rows.append(row(t(lang, "st.summary"),
                        t(lang, "st.problems", n=len(problems)) if problems else t(lang, "st.all_ok"),
                        cls="bad" if problems else "ok"))
    def check_row(key, title=None):
        ok, text = checks[key]
        title = title or check_title(key).text(lang)
        since = t(lang, "st.since", since=fmt_clock(problems[key]["since"])) if key in problems else ""
        return row(title, t(lang, "st.ok" if ok else "st.problem") + text.text(lang) + since,
                   cls="ok" if ok else "bad")
    rows += [check_row(key) for key in checks if not key.startswith("frames:")]
    cam_rows, capture_errors = [], []
    for cam in cameras():
        st = HEALTH.capture_status(cam["id"]) or {}
        capture_errors += [Msg.from_dict(e) for e in st.get("config_errors") or []]
        has_check = "frames:" + cam["id"] in checks
        if has_check or st:  # название камеры — строка-заголовок, показатели под ней без названия
            cam_rows.append((cam["name"], "", "head"))
        if has_check:
            cam_rows.append(check_row("frames:" + cam["id"], t(lang, "st.frames")))
        if not st:
            continue
        state = st.get("state")
        state_text = t(lang, "st.state." + state) if "st.state." + str(state) in i18n.STRINGS else (state or na)
        cam_rows.append(row(t(lang, "st.detector"), state_text))
        video, audio = codecs.get(cam["id"]) or (None, None)
        if video:  # H.265 по WebRTC показывает WebKit (любой браузер на iPhone, Safari на Mac); Chrome и Firefox — не везде
            text = CODEC_NAMES.get(video, video.upper()) + (
                " · " + t(lang, "st.codec_sound", codec=CODEC_NAMES.get(audio, audio.upper())) if audio else "")
            h265 = video in ("h265", "hevc")  # совет — янтарным, как предупреждение
            cam_rows.append(row(t(lang, "st.codec"), text, cls="",
                                sub=t(lang, "st.codec_h265") if h265 else None, sub_cls="warn" if h265 else ""))
        if st.get("keyframe_fps"):  # сколько ключевых кадров в секунду на самом деле присылает камера
            cam_rows.append(row(t(lang, "st.keyframes"), f'{st["keyframe_fps"]:.1f}'))
        if cam["rtsp_sub_url"]:  # второй поток задан: смотрит ли детектор его
            on_sub = st.get("detector_stream") == "sub"
            cam_rows.append(row(t(lang, "st.detector_stream"),
                                t(lang, "st.stream.sub" if on_sub else "st.stream.main"), cls="" if on_sub else "bad"))
        cam_rows.append(row(t(lang, "st.reconnects"), str(len(st.get("reconnects") or []))))
        err = capture_error(st)
        if err:
            # длинный текст ffmpeg справа узкой колонкой не читается: подпись и время — строкой, текст — под ней во всю ширину
            when = fmt_clock(st["last_error_at"]) if st.get("last_error_at") else ""
            cam_rows.append((t(lang, "st.last_error"), err.text(lang), "wide", when))
    if checked:
        rows.append(row(t(lang, "st.last_check"), t(lang, "st.ago", ago=fmt_ago(time.time() - checked, lang))))
    for ts, title, text, ok in events[:10]:  # текст проблемы — красным под заголовком, исправленной — зелёным
        rows.append(row(title.text(lang), fmt_clock(ts), sub=text.text(lang), sub_cls="ok" if ok else "bad"))
    # ошибки zorcam.conf — в «Состоянии»: отдельного раздела о файле настроек нет (#3)
    for e in dict.fromkeys(e.text(lang) for e in CFG.errors + capture_errors):
        rows.insert(1, row(t(lang, "cf.error"), e, cls="bad"))
    return rows, cam_rows


def replace_later(url, seconds):
    """Перейти на url через seconds секунд, заменив текущую страницу в истории: иначе «Назад» после сохранения
    вернёт на страницу «Сохранено» (#10) — это делает static/settings.js; meta refresh — запасной вариант без JavaScript."""
    return cat(h("meta", http_equiv="refresh", content=f"{seconds};url={url}"),
               h("span", hidden=True, data_replace=url, data_after=seconds * 1000 - 500))


def tab_bar(lang, role, active, switch=False, user=""):
    """Нижняя панель вкладок iOS: Live, Видео, Timelapse (liveviewer — только Live) и «Настройки». switch=True (главная) —
    вкладки-кнопки переключают панели без перезагрузки; иначе (страница «Настроек») — ссылки на главную.
    На широком экране (от 1024 px) тот же <nav> — боковая панель: название сверху (.brand), кто вошёл — внизу (.who);
    на телефоне эти два блока скрыты."""
    items = [brand_html(lang, "brand")]
    for tab in (["live"] if role == "liveviewer" else TABS):
        cls = "tab active" if tab == active or (tab == "records" and active in RECORD_TABS) else "tab"
        label = cat(trusted(ICONS[tab]), h("span", t(lang, "tab." + tab)))
        items.append(h("button", label, class_=cls, data_tab=tab) if switch
                     else h("a", label, class_=cls, href=f"/?tab={RECORDS_DEFAULT if tab == 'records' else tab}"))
    cls = "tab active" if active == "settings" else "tab"
    items.append(h("a", trusted(ICONS["settings"]), h("span", t(lang, "settings")), class_=cls, href="/settings"))
    if user:
        items.append(h("div", h("span", user[:1], class_="ava"), h("span", user, h("small", t(lang, "role." + role)), class_="nm"),
                       class_="who"))
    return h("nav", items, class_="tabbar")


SETTINGS_SCRIPTS = ("app.js", "settings.js")


def settings_page(lang, heading, back="", badge="", intro="", sections="", tabbar="", extra=""):
    """Страница в оформлении «Настроек»; back — куда ведёт «Назад» (пусто — кнопки нет, как в мастере настройки);
    tabbar — нижняя панель вкладок (только у самих «Настроек»). Страница без «Назад» и панели (мастер, «Нет доступа») —
    body.plain: на широком экране колонка уже, чем у вложенных страниц. extra — файл static/<extra>.css и .js страницы."""
    backlink = h("a", trusted(BACK_ICON), t(lang, "back"), class_="back", href=back) if back else ""
    if tabbar:  # главная «Настроек»: название приложения, как в шапке других вкладок
        backlink = cat(brand_html(lang, "appname"), clock_html())
    head_extra = cat(h("link", rel="stylesheet", href=TEMPLATE_VARS[f"css_{extra}"]), "\n") if extra else ""
    script_extra = cat(h("script", src=TEMPLATE_VARS[f"js_{extra}"]), "\n") if extra else ""
    return render_template("settings", lang, heading=esc(heading), backlink=backlink, badge=badge, intro=intro,
                           sections=sections, tabbar=tabbar, head_extra=head_extra, script_extra=script_extra,
                           data_script=data_script(lang, SETTINGS_SCRIPTS + ((f"{extra}.js",) if extra else ())),
                           bodycls=' class="tabbed"' if tabbar else "" if back else ' class="plain"',
                           logo="" if tabbar or back else logo_html("loginlogo"))  # знак надстройки — над заголовком мастера


def csrf_token(session_token):
    return _token_key((session_token or "") + ":csrf")[:32]


def same_secret(given, expected):
    """Сравнение секретов за постоянное время; compare_digest(str, str) падает на не-ASCII (ответ 500), поэтому — байты."""
    return secrets.compare_digest(str(given or "").encode("utf-8", "surrogatepass"),
                                  str(expected or "").encode("utf-8", "surrogatepass"))


def public_host(host):
    """Имя или адрес из Host, если по нему галерея доступна из интернета (домен DDNS, внешний IP), иначе None."""
    host = (host or "").strip().lower()
    if host.startswith("["):  # IPv6 в квадратных скобках
        host = host[1:host.find("]")] if "]" in host else ""
    elif host.count(":") == 1:
        host = host.split(":")[0]
    if not host or not re.fullmatch(r"([a-z0-9-]+\.)*[a-z0-9-]+|[0-9a-f:]+:[0-9a-f:.]*", host):
        return None
    try:
        return host if ipaddress.ip_address(host).is_global else None
    except ValueError:
        pass
    return host if "." in host and not host.endswith((".local", ".lan", ".home", ".internal", ".localdomain")) else None


def lang_picker(chosen, lang):
    """Выбор языка на этом устройстве: <select>, выбор запоминает static/settings.js в cookie LANG_COOKIE
    (на год; «авто» — удаляет её) и перезагружает страницу. chosen — выбранный язык или None («авто»)."""
    current = chosen or "auto"
    names = {"auto": t(lang, "lang.auto"), **i18n.LANG_NAMES}
    return h("select", (h("option", names[c], value=c, selected=c == current) for c in ("auto", *i18n.LANGS)),
             name="language", data_lang_pick=True, data_cookie=LANG_COOKIE, aria_label=t(lang, "lang.pick"),
             title=t(lang, "lang.pick"))


def recordings_section(lang, csrf, cams):
    """«Записи» — по камере: заголовок с именем (как в «Состоянии камер»), сколько кадров и роликов
    и кнопки удаления с подтверждением (видно и на iPhone). Числа берутся из RECORDINGS_STATS: папки здесь
    не обходятся (кадров сотни тысяч, обход на Pi 3 занимает минуты и страница не открывалась)."""
    body = []
    for cam in cams:
        raw_dir, video_dir = cam_dirs(cam["id"])
        name = cam["name"]

        def button(scope, label, question, cam=cam):
            return post_button("/storage/delete", {"cam": cam["id"], "scope": scope}, t(lang, label), question, csrf)

        def cell(label, dirname):
            stats = RECORDINGS_STATS.get(dirname)
            value = f"{stats[0]} ({fmt_bytes(stats[1], lang)})" if stats else t(lang, "rec.counting")
            return h("div", h("div", label, class_="k"), h("div", value, class_="v"), class_="rc")
        # две колонки: Timelapse слева, Video справа; значения сверху, кнопки удаления под ними (сетка в settings.css)
        body += [h("div", h("div", name, class_="k"), class_="row all"),
                 h("div", cell(t(lang, "tab.all"), raw_dir), cell(t(lang, "tab.videos"), video_dir),
                   button("frames", "rec.delete", t(lang, "rec.confirm_frames", name=name)),
                   button("videos", "rec.delete", t(lang, "rec.confirm_videos", name=name)),
                   # общая строка на обе колонки: и снимки, и ролики
                   button("all", "rec.delete_all", t(lang, "rec.confirm_all", name=name)), class_="reccols")]
    return h("section", h("h2", t(lang, "rec.section")), body) if body else ""


def delete_recordings(cam_id, scope):
    """Удалить все кадры камеры ("frames"), все её ролики ("videos") или и то, и другое ("all").
    Возвращает (кадров, роликов, байт)."""
    if scope == "all":
        return tuple(map(sum, zip(delete_recordings(cam_id, "frames"), delete_recordings(cam_id, "videos"), strict=True)))
    raw_dir, video_dir = cam_dirs(cam_id)
    dirname = raw_dir if scope == "frames" else video_dir
    RECORDINGS_STATS[dirname] = (0, 0, time.time())  # список камер сразу покажет нули, не дожидаясь очистки
    frames = videos = size = 0
    try:
        entries = list(os.scandir(os.path.join(BASE_DIR, dirname)))
    except FileNotFoundError:
        entries = []
    for e in entries:
        try:
            if not e.is_file():
                continue
            st = e.stat()
            os.remove(e.path)
        except OSError:
            continue
        size += st.st_size
        if scope == "frames":
            frames += 1
        elif e.name.endswith(".jpg"):  # ролик — его постер (у несохранённого .mp4 нет)
            videos += 1
    return frames, videos, size


def camera_working(cam_id):
    """Работает ли включённая камера — по проверке мониторинга «кадры» (та же, что в «Состоянии камер»), без запросов
    к go2rtc. None — мониторинг ещё не решил (проверок не было или кадров ещё нет, но срок не вышел)."""
    with HEALTH.lock:
        check = HEALTH.checks.get("frames:" + cam_id)
    if check is None:
        return None
    if not check[0]:
        return False
    return True if (HEALTH.capture_status(cam_id) or {}).get("last_frame") else None


def section_html(title, rows):
    body = []
    for label, value, vcls, *sub in rows:  # (подпись, значение, класс значения[, текст под подписью, его класс])
        if vcls == "head":  # заголовок группы (камера) — как «Все камеры» в «Уведомлениях»
            body.append(h("div", h("div", label, class_="k"), class_="row all"))
            continue
        if vcls == "wide":  # подпись (и время справа) — строкой, значение — под ней во всю ширину
            body.append(h("div", h("div", h("div", label, class_="k"), h("div", sub[0] if sub else "", class_="v"), class_="wide-head"),
                          h("div", str(value), class_="wide-text"), class_="row wide"))
            continue
        note = h("span", sub[0], class_=f"sub {sub[1]}") if sub and sub[0] else ""
        body.append(h("div", h("div", label, note, class_="k"), h("div", str(value), class_=f"v {vcls}"), class_="row"))
    return h("section", h("h2", title), body)


# вкладки «Настроек»: (ключ, с какой роли видна)
SETTINGS_TABS = [("general", "liveviewer"), ("notify", "viewer"), ("cameras", "admin"), ("status", "admin"),
                 ("users", "liveviewer")]


def settings_tabs(role):
    return [key for key, need in SETTINGS_TABS if ROLE_LEVEL[role] >= ROLE_LEVEL[need]]


def notify_section(lang, csrf, user, role):
    """Вкладка «Уведомления»: общий переключатель («Все камеры», выделен) и под ним камеры пользователя одним списком; без кнопки «Сохранить» — переключатель
    уходит на сервер сразу (fetch), при ошибке возвращается назад."""
    all_on, off = zorcam_users.notify_prefs(user)

    def row(label, cam, on, cls="row field"):
        return h("div", h("label", h("span", label), h("input", type="checkbox", class_="switch", data_notify=cam, checked=on),
                          class_="switch-row"), class_=cls)

    # камера с выключенным тумблером в её настройках показана выключенной; включение здесь включает и его (notify_set)
    cams = cat(row(c["name"], c["id"], c["id"] not in off and c["notify_motion"]) for c in user_cameras(user, role))
    if not cams:
        cams = h("div", h("div", t(lang, "notify.none"), class_="k"), class_="row")
    return h("section", h("h2", t(lang, "notify.section")), row(t(lang, "notify.all"), "all", all_on, "row field all"), cams,
             data_csrf=csrf)


def render_settings(role, lang, user, csrf="", general="", tab="general", users_error=None, saved=None, users_raw=None,
                    chosen_lang=None, added=None, ended=None, signed_out=False):
    """«Настройки» по вкладкам: «Общие» (язык; у admin — облако и Яндекс), «Камеры» (список и записи каждой камеры),
    «Статус», «Польз.» (кто вошёл; у admin — пароль и доступ к камерам каждого пользователя; «Выйти»).
    «Камеры» и «Статус» — только admin."""
    admin = ROLE_LEVEL[role] >= ROLE_LEVEL["admin"]
    tabs = settings_tabs(role)
    tab = tab if tab in tabs else tabs[0]
    nav = h("nav", (h("a", t(lang, "settab." + key), class_="active" if key == tab else None, href=settings_url(key))
                    for key in tabs), class_="subtabs")
    parts = []
    if tab == "general":
        parts.append(h("section", h("h2", t(lang, "section.language")), h("div", lang_picker(chosen_lang, lang), class_="row field")))
        if admin:
            if general:
                parts.append(general)
            parts.append(storage_section(lang, csrf))
            parts.append(cloud_section(lang, csrf))
            parts.append(INTEGRATIONS.yandex_link_section(lang))
            parts.append(INTEGRATIONS.mqtt_link_section(lang))
    elif tab == "notify":
        parts.append(notify_section(lang, csrf, user, role))
    elif tab == "cameras":
        parts.append(TEMPLATE_VARS["ptr"])  # потянуть — обновить: статусы камер и счётчики записей
        cam = camera(added) if added else None
        if cam and any(v["role"] != "admin" for v in zorcam_users.load().values()):  # новая камера видна только admin
            parts.append(banner("ok", t(lang, "cams.added_closed", name=cam["name"])))
        parts.append(CAMERA_ADMIN.cameras_section(lang, csrf))
        parts.append(recordings_section(lang, csrf, cameras()))
    elif tab == "status":
        parts.append(TEMPLATE_VARS["ptr"])  # потянуть — обновить (static/app.js)
        rows, cam_rows = status_rows(lang)
        parts.append(section_html(t(lang, "st.section." + zorcam_config.edition()), rows))
        if cam_rows:
            parts.append(section_html(t(lang, "st.cameras"), cam_rows))
    else:
        before, after = t(lang, "account.signed_in", user="\0").split("\0")  # имя — отдельным полужирным элементом
        if signed_out:  # «Выйти на других устройствах» нажато
            parts.append(banner("ok", t(lang, "users.signout_others_done")))
        parts.append(h("section", h("div", h("div", before, h("b", user), after, class_="k"), class_="row"),
                       h("div", h("a", t(lang, "logout"), href="/logout"), class_="signout"),
                       h("div", post_button("/sessions/others", {}, t(lang, "users.signout_others"),
                                            t(lang, "users.signout_others_q"), csrf), class_="signout")))
        if admin:
            parts.append(h("div", t(lang, "users.devices"), class_="grouphead"))
            if saved:
                parts.append(banner("ok", t(lang, "users.saved", name=saved)))
            if ended:
                parts.append(banner("ok", t(lang, "users.sessions_ended", name=ended)))
            parts += USER_PAGES.users_sections(lang, csrf, users_error, users_raw)
    # на широком экране список вкладок — левая колонка, содержимое вкладки (.detail) — правая; на телефоне это не видно
    return settings_page(lang, t(lang, "settings.title"), sections=cat(nav, h("div", parts, class_="detail")),
                         tabbar=tab_bar(lang, role, "settings", user=user))


# PTZ камер: ID -> (до какого момента верно, {"url","token","way"} или None — не умеет или не ответила)
PTZ_CACHE = {}
PTZ_CACHE_LOCK = threading.Lock()
PTZ_TTL, PTZ_TTL_OFF = 600, 120
PTZ_MOVE_SECONDS = 2  # Timeout у ContinuousMove: сама остановится, если Stop потерялся
PTZ_SPEED = 0.5
PTZ_MIN_GAP = 0.2  # с между командами движения одной камеры (кнопка повторяет раз в 0,8 с)
PTZ_LAST = {}
PTZ_DIRS = {"left": (-1, 0, 0), "right": (1, 0, 0), "up": (0, 1, 0), "down": (0, -1, 0), "in": (0, 0, 1), "out": (0, 0, -1)}


def ptz_forget(cam_id):
    with PTZ_CACHE_LOCK:
        PTZ_CACHE.pop(cam_id, None)


def ptz_of(cam):
    """Что нужно для управления камерой (см. onvif.ptz_support) или None; ответ камеры помнится минуты, ошибка — не
    ошибка страницы, а «кнопок нет»."""
    now = time.monotonic()
    with PTZ_CACHE_LOCK:
        until, cap = PTZ_CACHE.get(cam["id"], (0, None))
    if until > now:
        return cap
    url, cap = onvif.camera_url(cam), None
    if url:
        try:
            cap = onvif.ptz_support(url, cam["rtsp_user"], zorcam_config.camera_password(cam["id"]))
        except onvif.OnvifError as e:
            if e.key != "no_ptz":
                log(f"ptz: {cam['id']}: {e}")
    with PTZ_CACHE_LOCK:
        PTZ_CACHE[cam["id"]] = (now + (PTZ_TTL if cap else PTZ_TTL_OFF), cap)
    return cap


STORAGE_ACTIONS = ("use", "connect", "forget")


def storage_section(lang, csrf):
    """«Общие» у admin: где записи — SD-карта или USB-диск; подключить диск (отформатировать или как есть, если он
    уже в ext4), отключить. Делает root-сервис zorcam-nvr-storage по заявке: здесь только заявка и состояние."""
    disk, state = storage_disk(), zorcam_storage.read_json(zorcam_storage.STATE_FILE) or {}
    pending = os.path.exists(zorcam_storage.REQUEST_FILE)
    mounted = os.path.ismount(BASE_DIR)
    try:
        free = fmt_bytes(shutil.disk_usage(BASE_DIR).free, lang)
    except OSError:
        free = "?"
    rows = []
    if disk and mounted:
        rows.append((t(lang, "storage.usb", model=disk["model"], size=fmt_bytes(disk["size"], lang)),
                     t(lang, "storage.free", free=free), ""))
    elif disk:
        rows.append((t(lang, "storage.missing", model=disk["model"]), t(lang, "storage.free", free=free), "bad"))
    else:
        rows.append((t(lang, "storage.sd"), t(lang, "storage.free", free=free), ""))
    phase = state.get("phase")
    busy = pending or phase in ("formatting", "moving")
    if busy:
        rows.append((t(lang, "storage.busy_" + phase) if phase in ("formatting", "moving") else t(lang, "storage.busy"),
                     "", ""))
    body = [h("div", h("div", k, class_="k"), h("div", v, class_=f"v {cls}"), class_="row") for k, v, cls in rows]
    if phase == "error" and not pending:
        body.append(h("div", h("div", t(lang, "storage.error", error=state.get("message", "")), class_="k bad"), class_="row"))
    actions = []
    if not busy:
        if disk:
            actions.append(post_button("/settings/storage", {"action": "forget"}, t(lang, "storage.forget"),
                                       t(lang, "storage.forget_q", model=disk["model"]), csrf))
        own = {disk["uuid"]} if disk else set()
        others = [d for d in usb_disks() if not own & set(d["uuids"])]
        for d in others:  # у каждого диска — свои кнопки под ним
            name = f'{d["model"]}, {fmt_bytes(d["size"], lang)}'
            buttons = [post_button("/settings/storage", {"action": "connect", "disk": d["path"]},
                                   t(lang, "storage.connect", model=d["model"]),
                                   t(lang, "storage.connect_q", model=d["model"]), csrf)] if d["ext4"] else []
            buttons.append(post_button("/settings/storage", {"action": "use", "disk": d["path"]},
                                       t(lang, "storage.format", model=d["model"]),
                                       t(lang, "storage.format_q", model=name), csrf, danger=True))
            body.append(h("div", h("div", name, h("span", d["path"] + (f' · {t(lang, "storage.ext4")}' if d["ext4"] else ""),
                                                  class_="sub"), class_="k"), class_="row"))
            body.append(h("div", buttons, class_="actions disk"))
        if not others and not disk:
            body.append(h("div", t(lang, "storage.none"), class_="tip"))
    # страница обновляет себя (static/settings.js), пока root-сервис работает
    return cat(h("section", h("h2", t(lang, "storage.title")), body, h("div", actions, class_="actions") if actions else "",
                 id="storage"), h("span", hidden=True, data_reload=5000) if busy else "")


def cloud_section(lang, csrf):
    """«Общие» у admin: облако Zorcam — подключить (код для приложения), состояние, отвязать."""
    st, data = zorcam_cloud.state(), zorcam_cloud.load()
    head = h("h2", t(lang, "cloud.title"))
    if st == "paired":
        url = data.get("url") or ""
        owner = data.get("owner_name")
        return h("section", head,
                 h("div", h("div", t(lang, "cloud.paired"), h("span", h("a", url, href=f"{url}/"), class_="sub"), class_="k"),
                   class_="row"),
                 h("div", h("div", t(lang, "cloud.owner"), class_="k"), h("div", owner, class_="v"), class_="row")
                 if isinstance(owner, str) and owner else "",
                 h("div", post_button("/cloud/disconnect", {}, t(lang, "cloud.disconnect"), t(lang, "cloud.disconnect_q"), csrf,
                                      danger=True), class_="actions"))
    if st == "pending":
        link = data.get("pair_url") or ""
        return h("section", head,
                 h("div", h("div", t(lang, "cloud.enter_code"),
                            h("span", h("b", data.get("code", ""), style="font-size:1.4rem;letter-spacing:.1em"), class_="sub"),
                            h("span", h("a", link, href=link, target="_blank", rel="noopener"), class_="sub"), class_="k"),
                   class_="row"),
                 h("div", post_button("/cloud/disconnect", {}, t(lang, "cloud.cancel"), t(lang, "cloud.cancel_q"), csrf),
                   class_="actions"),
                 h("span", hidden=True, data_reload=5000))  # страница ждёт ввода кода и обновляет себя (static/settings.js)
    note = h("div", t(lang, "cloud.expired"), class_="msg") if st == "expired" else ""
    return h("section", head,
             h("form", h("input", type="hidden", name="csrf", value=csrf), h("div", t(lang, "cloud.intro"), class_="tip"),
               h("div", h("div", t(lang, "cloud.server"), class_="k"),
                 h("input", type="text", name="server", value=data.get("server") or CLOUD_DEFAULT, **HOST_INPUT,
                   placeholder="https://cloud.…", required=True), note, class_="row field"),
               h("div", h("button", t(lang, "cloud.connect"), type="submit", data_busy=t(lang, "cloud.connecting")),
                 class_="actions"), method="POST", action="/cloud/connect"))


# облако по умолчанию — того же стенда, что и это устройство; уже сохранённый адрес остаётся как есть
CLOUD_URLS = {"prod": "https://cloud.zorcam.ru", "stage": "https://cloud.stage.zorcam.ru",
              "test": "https://cloud.test.zorcam.ru"}
CLOUD_DEFAULT = os.environ.get("ZORCAM_CLOUD_URL", CLOUD_URLS[ENVIRONMENT])


def lan_ip():
    """Адрес устройства в домашней сети: тот, с которого ушёл бы пакет в интернет (connect для UDP ничего не
    отправляет); нет сети — ""."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("192.0.2.1", 80))  # TEST-NET-1: адрес из документации, пакет не уходит
            ip = sock.getsockname()[0]
    except OSError:
        return ""
    return ip if ip and not ip.startswith("127.") and ip != "0.0.0.0" else ""


def yandex_cloud_url():
    """Адрес этого Pi в облаке Zorcam (https://<id>.devices.<домен облака>), пока оно подключено, иначе "".
    «Умный дом Яндекса» работает только через него: запросы Яндекса приходят через туннель облака."""
    if zorcam_cloud.state() != "paired":
        return ""
    url = (zorcam_cloud.load().get("url") or "").rstrip("/")
    return url if zorcam_cloud.URL_RE.fullmatch(url) else ""


def render_shares_page(lang, csrf, cam, base, new=None, error=None, from_live=False):
    """Ссылки без входа камеры (только admin): созданные, форма новой. new — (ссылка, токен) только что созданной: токен
    на диске не хранится, поэтому полную ссылку с кнопками «Скопировать» и «Поделиться» (их оживляет static/shares.js)
    видно только сразу после создания. base — начало адреса ссылки. from_live — страницу открыли кнопкой в Live: «Назад»
    ведёт в Live этой камеры (а не в форму камеры), и это же помнят формы страницы."""
    back = f"/?tab=live&cam={quote(cam['id'], safe='')}" if from_live else f"/camera/{quote(cam['id'], safe='')}"
    origin = "live" if from_live else ""

    def when(ts):
        return time.strftime("%d.%m.%Y %H:%M", time.localtime(ts))
    parts = [banner("bad", error) if error else ""]
    if new:
        item, token = new
        link = f"{base}/s/{token}"
        parts.append(h("section", h("h2", item["label"] or t(lang, "share.no_label")),
                       h("div", t(lang, "share.new"), class_="tip"),
                       h("div", h("div", h("span", link, class_="sub sharelink"), class_="k"), class_="row"),
                       h("div", h("button", t(lang, "share.copy"), type="button", data_copy=link),
                         h("button", t(lang, "share.share"), type="button", data_share=link, hidden=True), class_="shareacts"),
                       h("div", t(lang, "share.hint"), class_="tip")))
    rows = []
    for it in SHARES.listing(cam["id"]):
        label = it["label"] or t(lang, "share.no_label")
        until = (t(lang, "share.expired", date=when(it["expires"])) if it["expired"]
                 else t(lang, "share.until", date=when(it["expires"])) if it["expires"] else t(lang, "share.forever"))
        opened = t(lang, "share.opened", at=when(it["last_opened"])) if it["last_opened"] else t(lang, "share.never")
        rows.append(h("div", h("div", label, h("span", until, class_="sub"), h("span", opened, class_="sub"), class_="k"),
                      class_="row"))
        rows.append(h("div", post_button("/camera/shares/delete", {"id": cam["id"], "share": it["id"], "from": origin},
                                         t(lang, "share.delete"), t(lang, "share.confirm_delete", label=label), csrf),
                      class_="rec"))
    parts.append(h("section", h("h2", t(lang, "share.list")),
                   rows or h("div", h("div", t(lang, "share.none"), class_="k"), class_="row")))
    options = [h("option", t(lang, "share.days." + d), value=d, selected=d == "never") for d in ("1", "7", "30", "never")]
    parts.append(h("form", h("input", type="hidden", name="csrf", value=csrf),
                   h("input", type="hidden", name="id", value=cam["id"]),
                   h("input", type="hidden", name="from", value=origin),
                   h("section", h("h2", t(lang, "share.create")),
                     h("div", h("div", t(lang, "share.label"), class_="k"),
                       h("input", type="text", name="label", maxlength=shares.LABEL_MAX, autocomplete="off",
                         placeholder=t(lang, "share.label_ph")), class_="row field"),
                     h("div", h("div", t(lang, "share.expiry"), class_="k"), h("select", options, name="expires"),
                       class_="row field"),
                     h("div", h("button", t(lang, "share.submit"), type="submit"), class_="actions")),
                   method="POST", action="/camera/shares/create"))
    return settings_page(lang, t(lang, "share.title", name=cam["name"]), back, "",
                         h("p", t(lang, "share.intro"), class_="intro"), cat(parts), extra="shares")


# ---------------------------------------------------------------- мастер первичной настройки


def safe_name(name):
    return name and "/" not in name and ".." not in name


SHARE_PATH_RE = re.compile(r"/s/[^/?\s]+")


def mask_share(text):
    """Токен ссылки без входа (/s/<токен>) в любой строке журнала — звёздочки."""
    return SHARE_PATH_RE.sub("/s/***", text)


ARCHIVE = Archive(root=lambda: BASE_DIR, camera=lambda cam_id: camera(cam_id), timezone=lambda: pi_timezone())
USER_PAGES = UserPages(cameras=lambda: cameras(), settings_page=settings_page)
CAMERA_ADMIN = CameraAdmin(
    cameras=lambda: cameras(), camera=lambda cam_id: camera(cam_id), camera_working=camera_working, ptz_forget=ptz_forget,
    forget_shares=lambda cam_id: SHARES.forget_camera(cam_id),
    recording_dirs=lambda cam_id: [os.path.join(BASE_DIR, name) for name in cam_dirs(cam_id)],
    settings_page=settings_page, log=lambda message: log(message),
)
CONFIGURATION = Configuration(
    config=CFG, settings_page=settings_page, setup_needed=lambda: setup_needed(), replace_later=replace_later,
    restart_self=lambda reason: restart_self(reason), log=lambda message: log(message),
)
INTEGRATIONS = Integrations(
    skill=YANDEX, broker=MQTT, yandex_cloud_url=lambda: yandex_cloud_url(), cameras=lambda: cameras(),
    is_locked_out=is_locked_out, register_failed=register_failed, settings_page=settings_page,
    log=lambda message: log(message), version=VERSION, debug=lambda: DEBUG,
)


class Handler(BaseHTTPRequestHandler):
    # сек ожидания клиента на сокете: телефон, пропавший из сети посреди запроса, не держит поток вечно (и простаивающее
    # keep-alive соединение закрывается через столько же)
    timeout = 60
    # keep-alive: таймлапс берёт сотни превью подряд, а через облако каждое новое подключение — новый рабочий канал
    # туннеля. Ответ без длины тела и ответ на POST (тело запроса не всегда прочитано) закрывают соединение —
    # см. end_headers; send_error Python закрывает сам. Без Nagle: заголовки и тело уходят двумя записями.
    protocol_version = "HTTP/1.1"
    server_version = "zorcam"  # без версии Python в заголовке Server
    sys_version = ""
    disable_nagle_algorithm = True
    status_code = 0
    sized = False  # в ответе есть Content-Length
    share = False  # запрос под /s/<токен> (ссылка без входа): ответу ставятся no-store и noindex, см. end_headers
    sent = frozenset()  # заголовки текущего ответа (в нижнем регистре)

    def version_string(self):
        return self.server_version

    def log_message(self, fmt, *args):
        pass

    def log_request(self, code="-", size="-"):
        self.status_code = code

    def handle_one_request(self):
        try:
            self._handle_tracked_request()
        except access_store.Unavailable:
            # Capture and the basic HTTP liveness check continue without the access database.
            if not self.status_code:
                self.send_error(503, "Local access store unavailable")
        finally:
            self.server.activity.finish()

    def _handle_tracked_request(self):
        if not DEBUG:
            return super().handle_one_request()
        # requestline остаётся от прошлого запроса: без сброса закрытие keep-alive попадало в журнал повтором с кодом None
        start, self.status_code, self.requestline = time.monotonic(), None, ""
        super().handle_one_request()
        # Avoid thousands of routine loopback probe lines per day in the persistent debug journal.
        if (self.status_code in (200, 303) and self.client_address[0] == "127.0.0.1"
                and not self.server.tunnel and self.path in ("/healthz", "/login")
                and self.headers.get("User-Agent") == gallery_watch.PROBE_AGENT):
            return
        if getattr(self, "requestline", ""):  # app/debug.sh on: каждый запрос с кодом и временем ответа
            path = mask_share(self.requestline.rsplit(" ", 1)[0])  # токен ссылки в журнал не попадает
            log(f"debug: {path} -> {self.status_code} in {time.monotonic() - start:.3f} s "
                f"({threading.active_count()} threads)")

    def parse_request(self):
        self._identity = None  # вход через облако считается заново для каждого запроса
        self.share = False
        self.status_code = 0
        ok = super().parse_request()
        if ok:
            # Do not count idle keep-alive or receipt of headers as processing time.
            self.server.activity.begin()
        REQUEST.cloud = ok and self.via_cloud()
        return ok

    def get_session_token(self):
        if not self.on_tunnel:
            return self.cookie(SESSION_COOKIE)
        if self._identity is None:
            self._identity = self.cloud_session() or ""
        return self._identity

    @property
    def on_tunnel(self):
        """Соединение принял туннельный порт (TUNNEL_PORT, только 127.0.0.1), куда frpc подключается за облако. Решает
        порт, а не адрес клиента: обратный прокси на самом Pi тоже приходит с 127.0.0.1 на порт 80."""
        return bool(getattr(self.server, "tunnel", False))

    def via_cloud(self):
        """Запрос пришёл через туннель облака: облако добавляет к каждому запросу X-Zorcam-Identity. На порту 80 заголовок
        игнорируется."""
        return self.on_tunnel and bool(self.headers.get("X-Zorcam-Identity"))

    def cloud_session(self):
        """Require a current signed identity on every tunneled request."""
        if not self.via_cloud():
            return None
        reference = zorcam_cloud.verify_identity(self.headers["X-Zorcam-Identity"],
                                                 access_generation=zorcam_users.generation())
        if not reference:
            return None
        record = zorcam_users.cloud_user(reference)
        if record is None:
            return None
        name, uid = record["name"], record["id"]
        cookie = self.cookie(SESSION_COOKIE)
        session = session_details(cookie, "cloud")
        if session and session["id"] == uid:
            if session["refreshed"]:
                self.refresh_cookie = session_cookie(cookie, secure=True)
            return cookie
        with _cloud_sessions_lock:
            token = _cloud_sessions.get(name)
            session = session_details(token, "cloud")
            if not session or session["id"] != uid:
                token = create_session(name, user_id=uid, origin="cloud")
                if not token:
                    return None
                _cloud_sessions[name] = token
                log(f"login: {name} through the cloud")
        self.refresh_cookie = session_cookie(token, secure=True)
        return token

    def send_response_only(self, code, message=None):
        self.sized = False
        self.sent = set()
        super().send_response_only(code, message)

    def send_header(self, keyword, value):
        if keyword.lower() == "content-length":
            self.sized = True
        self.sent = self.sent | {keyword.lower()}
        super().send_header(keyword, value)

    def frame_ancestors(self):
        """Кому можно встраивать страницу в рамку: ей самой; через туннель и для встроенного Live — ещё приложению облака
        (его адрес облако присылает при привязке), иначе облако не покажет Live в своей странице."""
        sources = ["'self'"]
        if self.on_tunnel or self.is_embed():
            origin = urlparse(zorcam_cloud.load().get("app_url") or "")
            if (origin.scheme in ("https", "http") and origin.netloc
                    and re.fullmatch(r"[A-Za-z0-9.-]+(:\d{1,5})?", origin.netloc)):
                sources.append(f"{origin.scheme}://{origin.netloc}")
        return " ".join(sources)

    def is_embed(self):
        parsed = urlparse(getattr(self, "path", ""))  # path нет, если разбор строки запроса не удался (ответ 400)
        return parsed.path == "/" and parse_qs(parsed.query).get("embed") == ["1"]

    def end_headers(self):
        cookie = getattr(self, "refresh_cookie", None)
        if cookie:
            self.send_header("Set-Cookie", cookie)
            self.refresh_cookie = None
        # script-src не ограничиваем: в страницах есть встроенные скрипты (window.T, window.PAGE) и обработчики oninput
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        if self.share:  # страница и запросы плеера по секретной ссылке: ни в кеше, ни в поиске
            self.send_header("X-Robots-Tag", "noindex")
            if "cache-control" not in self.sent:
                self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy",
                         f"frame-ancestors {self.frame_ancestors()}; object-src 'none'; base-uri 'none'")
        # HTTP/1.1: клиент отличает конец ответа по Content-Length. Перенаправление и 416 без тела получают нулевую
        # длину; ответ с телом неизвестной длины — закрытие соединения; POST — тоже (обработчик мог не прочитать тело
        # запроса, остаток стал бы «следующим запросом»)
        code = self.status_code or 0
        # Under pressure let existing responses finish, without keeping the slot idle afterwards.
        close = self.command == "POST" or self.server.activity.busy()
        if not self.sized and self.command != "HEAD":
            if code in (301, 302, 303, 307, 308, 416):
                self.send_header("Content-Length", "0")
            elif code >= 200 and code not in (204, 304):
                close = True
        if close and not self.close_connection:  # send_header("Connection", "close") сам закрывает соединение после ответа
            self.send_header("Connection", "close")
        super().end_headers()

    def current_session(self):
        return session_details(self.get_session_token(), "cloud" if self.on_tunnel else "lan")

    def require_auth(self):
        token = self.get_session_token()
        session = self.current_session()
        if session is not None:
            self.user, self.role, self.user_id = session["name"], session["role"], session["id"]
            if session["refreshed"]:
                self.refresh_cookie = session_cookie(token, secure=self.https_front())  # продлеваем cookie вместе с сессией
            return True
        self.send_response(302)
        self.send_header("Location", "/login")
        self.end_headers()
        return False

    @property
    def lang(self):
        """Язык страницы: выбранный на этом устройстве, иначе [language] language, при auto — язык браузера."""
        return self.chosen_lang or i18n.resolve(LANG_SETTING, self.headers.get("Accept-Language"))

    @property
    def chosen_lang(self):
        """Язык, выбранный в «Настройках» на этом устройстве (cookie), или None — «авто»."""
        return i18n.normalize(self.cookie(LANG_COOKIE))

    def require_role(self, role):
        """После require_auth: хватает ли прав; иначе страница 403."""
        if ROLE_LEVEL[self.role] >= ROLE_LEVEL[role]:
            return True
        lang = self.lang
        self.send_html(settings_page(lang, t(lang, "denied.title"), LIVE_URL, sections=(
            f'<section><h2>{t(lang, "denied.title")}</h2><div class="row"><div class="k">'
            f'{t(lang, "denied.text")}</div></div></section>')), status=403)
        return False

    def redirect(self, location, cookie=None):
        self.send_response(303)
        self.send_header("Location", location)
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()

    def read_form(self, limit=65536):
        """Поля формы (application/x-www-form-urlencoded) или None, если тело пустое или слишком большое."""
        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            return None
        if length <= 0 or length > limit:
            return None
        return parse_qs(self.rfile.read(length).decode("utf-8", errors="replace"), keep_blank_values=True)

    def cookie(self, name):
        """Значение cookie или None. Заголовок разбирается сам: SimpleCookie отвергает его целиком из-за одной
        cookie с «недопустимым» именем (например, a@b от другой программы на этом же адресе) — и вход пропадал."""
        for part in (self.headers.get("Cookie") or "").split(";"):
            key, sep, value = part.partition("=")
            if sep and key.strip() == name:
                return value.strip().strip('"')
        return None

    def https_front(self):
        """Браузер пришёл по HTTPS (обратный прокси говорит об этом в X-Forwarded-Proto; облако — только HTTPS): cookie
        сессии тогда с Secure."""
        return self.on_tunnel or (self.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower() == "https"

    def request_host(self):
        """Адрес, который набрал пользователь: за обратным прокси (HTTPS) — X-Forwarded-Host."""
        return (self.headers.get("X-Forwarded-Host") or self.headers.get("Host") or "").split(",")[0]

    def setup_allowed(self):
        """Шаги 1–2 мастера: пока нет пользователей и только из домашней сети; иначе — страница «Нет доступа»."""
        # туннель облака — это интернет, а не домашняя сеть: мастер через него недоступен
        if not self.on_tunnel and is_local_client(self.client_address[0], self.headers.get("X-Forwarded-For")):
            return True
        lang = self.lang
        self.send_html(settings_page(lang, t(lang, "denied.title"), sections=(
            f'<section><h2>{t(lang, "denied.title")}</h2><div class="row"><div class="k">'
            f'{t(lang, "setup.local_only")}</div></div></section>')), status=403)
        return False

    def setup_csrf(self):
        """CSRF мастера до входа: случайное значение в cookie и то же — в скрытом поле формы."""
        token = self.cookie(SETUP_COOKIE)
        if not token or not re.fullmatch(r"[0-9a-f]{32}", token):
            token = secrets.token_hex(16)
            self.refresh_cookie = f"{SETUP_COOKIE}={token}; Path=/setup; HttpOnly; SameSite=Strict"
        return token

    def setup_form(self):
        """Форма шага 1–2 с проверкой CSRF мастера; None — ответ уже отправлен."""
        form = self.read_form()
        token = self.cookie(SETUP_COOKIE) or ""
        if form is None or not token or not same_secret(form.get("csrf", [""])[0], token):
            self.send_error(403)
            return None
        return form

    def send_html(self, body_str, status=200, cookies=()):
        body = body_str.encode("utf-8")
        self.send_response(status)
        for cookie in cookies:
            self.send_header("Set-Cookie", cookie)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_file(self, path, ctype, cache="no-cache", filename=None):
        size = os.path.getsize(path)
        rng = self.headers.get("Range")
        start, end = 0, size - 1
        partial = False
        if rng and rng.startswith("bytes="):
            try:
                s, e = rng[len("bytes="):].split("-", 1)
                if s:
                    start = int(s)
                    end = int(e) if e else size - 1
                else:
                    start = max(0, size - int(e))
                end = min(end, size - 1)
                partial = start <= end
            except ValueError:
                start, end = 0, size - 1
        if rng and not partial:
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{size}")
            self.end_headers()
            return
        length = end - start + 1
        self.send_response(206 if partial else 200)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", cache)
        if filename:
            fallback = re.sub(r"[^A-Za-z0-9._-]", "_", filename)
            self.send_header("Content-Disposition",
                             f'attachment; filename="{fallback}"; filename*=UTF-8\'\'{quote(filename, safe="")}')
        if partial:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        with open(path, "rb") as f:
            f.seek(start)
            remaining = length
            while remaining > 0:
                chunk = f.read(min(65536, remaining))
                if not chunk:
                    self.close_connection = True  # файл стал короче, чем обещала длина: оборвать, а не ждать недостающее
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path

        if path in STATIC_FILES:
            try:
                self.send_file(ICON_FILES[path], "image/png")
            except FileNotFoundError:
                self.send_error(404)
            return

        if path.startswith("/static/"):  # CSS и JS страниц: без входа (нужны странице входа и мастеру), секретов в них нет
            name = path[len("/static/"):]
            asset = ASSETS.get(name)
            if asset is None and name.startswith("brand/"):  # theme.css и знак надстройки (brand/): то же, но из своей папки
                asset = BRAND.assets.get(name[len("brand/"):])
            if asset is None:
                self.send_error(404)
                return
            body, ctype, _ = asset
            # адрес с ?v=<хеш>: новое содержимое — новый адрес, поэтому старый можно хранить вечно
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "public, max-age=31536000, immutable")
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/sw.js":
            self.send_response(200)
            self.send_header("Content-Type", "application/javascript; charset=utf-8")
            self.send_header("Content-Length", str(len(SW_JS)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(SW_JS)
            return

        if path == "/manifest.webmanifest":
            self.send_response(200)
            self.send_header("Content-Type", "application/manifest+json")
            self.send_header("Content-Length", str(len(MANIFEST)))
            self.end_headers()
            self.wfile.write(MANIFEST)
            return

        if path == "/healthz":  # cheap public liveness check, no session access
            body = b"ok"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(body)
            return

        if path != "/yandex" and is_yandex_path(path):  # адреса для «Умного дома Яндекса»: свой вход и токены
            INTEGRATIONS.yandex_get(self, path, parsed.query)
            return

        if path.startswith("/s/"):  # ссылка без входа: свой доступ по токену, дальше require_auth не доходит
            self.share_get(path)
            return

        needs_setup = setup_needed()
        if needs_setup and path not in ("/setup", "/setup/users"):
            self.redirect("/setup")
            return
        if path in ("/setup", "/setup/users"):
            if not needs_setup:
                self.redirect("/setup/cameras" if self.current_session() is not None else "/login")
            elif self.setup_allowed():
                csrf = self.setup_csrf()
                self.send_html(CONFIGURATION.render_setup_general(self.lang, csrf) if path == "/setup"
                               else USER_PAGES.render_setup_users(self.lang, csrf))
            return

        if path == "/login":
            if self.current_session() is not None:
                self.send_response(302)  # уже вошли — сразу в Live
                self.send_header("Location", "/?tab=live")
                self.end_headers()
                return
            self.send_html(login_page(self.lang))
            return

        if path == "/logout":
            token = self.get_session_token()
            if token:
                drop_session(token)
            self.send_response(302)
            self.send_header("Location", "/login")
            self.send_header("Set-Cookie", f"{SESSION_COOKIE}=; Path=/; Max-Age=0")
            self.end_headers()
            return

        if not self.require_auth():
            return

        if path == "/":
            qs = parse_qs(parsed.query)
            # пароль admin задал установщик: сначала «Смените пароль» (и после входа формой, и после входа через облако);
            # встроенный Live в рамке облака это не касается
            if self.role == "admin" and zorcam_users.is_initial(self.user) and qs.get("embed", [""])[0] != "1":
                self.redirect(PASSWORD_URL)
                return
            tab = qs.get("tab", [DEFAULT_TAB])[0]
            if tab not in TABS and tab not in RECORD_TABS:
                tab = DEFAULT_TAB
            if tab == "records":
                tab = RECORDS_DEFAULT
            try:
                vpage = int(qs.get("vpage", ["1"])[0])
            except ValueError:
                vpage = 1
            ice = cloud_ice(self.headers.get("X-Zorcam-Ice")) if self.via_cloud() else []
            stun.note_cloud_ice(ice)
            if tab == "live" and qs.get("embed", [""])[0] == "1":
                self.send_html(render_embed(self.role, self.user, self.lang, qs.get("cam", [""])[0], ice=ice))
                return
            self.send_html(render(tab, self.role, self.user, vpage, self.lang, qs.get("cam", [None])[0], ice=ice,
                                  csrf=csrf_token(self.get_session_token()), at=qs.get("at", [None])[0]))
            return

        if re.fullmatch(r"/ptz/[^/]+", path):
            self.ptz_status()
            return

        live = re.fullmatch(r"/live/([^/]+)/(stream\.m3u8|seg_\d{5}\.ts)", path)
        if path.startswith("/live/") and (not live or not can_see(self.user, self.role, live.group(1))):
            self.send_error(404)
            return

        if live:
            self.send_live(live.group(1), live.group(2))
            return

        if path == "/config":
            if self.require_role("admin"):
                self.send_html(CONFIGURATION.render_config_page(self.form_csrf(), self.lang))
            return

        if path == PASSWORD_URL:
            if self.require_role("admin"):
                self.send_html(USER_PAGES.render_password_change(self.lang, csrf_token(self.get_session_token())))
            return

        if path == "/cloud/v1/users":
            if not self.via_cloud():
                self.send_error(404)
            elif self.require_role("admin"):
                self.send_json({"users": zorcam_users.cloud_members()})
            return

        if path == "/cloud/v1/cameras":  # облачное приложение: камеры, которые видит этот пользователь
            self.send_json({"cameras": [{"id": c["id"], "name": c["name"]} for c in user_cameras(self.user, self.role)
                                        if c.get("enabled", True)],
                            "can_view_events": ROLE_LEVEL[self.role] >= ROLE_LEVEL["viewer"]})
            return

        if path == "/cloud/v1/health":  # админка облака по запросу: тот же отчёт о самочувствии, что раз в час
            if self.require_role("admin"):
                self.send_json(zorcam_cloud.health_report(installed_build()))
            return

        if path.startswith("/cloud/v1/poster/"):  # последний кадр камеры — плитка в облачном приложении
            if not self.require_role("viewer"):  # снимки liveviewer закрыты, как и в галерее
                return
            cam_id = unquote(path[len("/cloud/v1/poster/"):])
            frames = ARCHIVE.list_files(cam_id, ".jpg") if can_see(self.user, self.role, cam_id) else []
            if not frames:
                self.send_error(404)
                return
            try:
                self.send_file(thumb_path(cam_id, frames[0]), "image/jpeg", cache="private, max-age=30")
            except FileNotFoundError:
                self.send_error(404)
            return

        if path.startswith("/camera-frame/"):  # недавний кадр в форме камеры и в списке «Камеры»
            if not self.require_role("admin"):
                return
            cam_id = unquote(path[len("/camera-frame/"):])
            frames = ARCHIVE.list_files(cam_id, ".jpg") if camera(cam_id) else []
            if not frames:
                self.send_error(404)
                return
            try:
                self.send_file(thumb_path(cam_id, frames[0]), "image/jpeg", cache="private, max-age=30")
            except FileNotFoundError:
                self.send_error(404)
            return

        if path.startswith("/timelapse/"):  # кадры для таймлапса во вкладке Timelapse
            if not self.require_role("viewer"):  # снимки liveviewer закрыты, как и в галерее
                return
            cam_id = unquote(path[len("/timelapse/"):])
            if not can_see(self.user, self.role, cam_id):
                self.send_error(404)
                return
            query = parse_qs(parsed.query)
            gzipped = accepts_gzip(self.headers.get("Accept-Encoding"))
            if query.get("days"):  # календарь под плеером
                self.send_json_bytes(ARCHIVE.timelapse_reply(cam_id, "days", gzipped), gzipped)
                return
            if query.get("day"):  # один календарный день вместо периода
                day = parse_timelapse_day(query["day"][0])
                if day is None:
                    self.send_error(400, "day: YYYY-MM-DD")
                    return
                self.send_json_bytes(ARCHIVE.timelapse_reply(cam_id, None, gzipped, day=day), gzipped)
                return
            period = query.get("period", [""])[0]
            if period not in TIMELAPSE_PERIODS:
                self.send_error(400, "period: " + ", ".join(TIMELAPSE_PERIODS))
                return
            self.send_json_bytes(ARCHIVE.timelapse_reply(cam_id, period, gzipped), gzipped)
            return

        if INTEGRATIONS.handle_get(self, path, parsed.query):
            return

        if path.startswith("/camera/") and path.endswith("/shares"):
            if not self.require_role("admin"):
                return
            cam = camera(unquote(path[len("/camera/"):-len("/shares")]))
            if cam is None:
                self.send_error(404)
                return
            self.send_html(render_shares_page(self.lang, csrf_token(self.get_session_token()), cam, self.share_base(),
                                              from_live=parse_qs(parsed.query).get("from") == ["live"]))
            return

        if CAMERA_ADMIN.handle_get(self, path, parsed.query):
            return

        if path == "/settings":  # у каждой роли: «Общие» и «Пользователи»; у admin — и «Камеры», «Состояние»
            if self.require_role("liveviewer"):
                qs = parse_qs(parsed.query)
                saved = qs.get("saved", [""])[0]
                ended = qs.get("ended", [""])[0]  # сеансы этого пользователя завершены (admin)
                self.send_html(render_settings(self.role, self.lang, self.user, csrf_token(self.get_session_token()),
                                               tab=qs.get("tab", ["general"])[0], chosen_lang=self.chosen_lang,
                                               saved=saved if saved in zorcam_users.load() else None,
                                               added=qs.get("added", [""])[0] or None,
                                               ended=ended if ended in zorcam_users.load() else None,
                                               signed_out=qs.get("signed_out", [""])[0] == "1"))
            return

        if path == "/push/key":
            self.send_json({"key": PUSH.public_key if PUSH else None})
            return

        if self.role == "liveviewer" and path.startswith(("/watch/", "/vid/", "/thumb/", "/img/")):
            self.require_role("viewer")  # записи недоступны: страница «Нет доступа»
            return

        # записи: /watch/<камера>/<ролик>, /vid/<камера>/<ролик>.mp4
        rec = re.fullmatch(r"/(watch|vid)/([^/]+)/([^/]+)", unquote(path))
        if rec:
            kind, cam_id, name = rec.groups()
            video_dir = cam_dirs(cam_id)[1]
            fpath = os.path.join(BASE_DIR, video_dir,
                                 name + ".mp4" if kind == "watch" else name)
            if (not can_see(self.user, self.role, cam_id) or not safe_name(name) or not os.path.isfile(fpath)
                    or (kind == "vid" and not name.endswith(".mp4"))):
                self.send_error(404)
                return
            if kind == "vid":
                # ?dl=1 — «Скачать» в окне ролика над Timelapse: файлом, а не в плеере браузера
                dl = parse_qs(parsed.query).get("dl") == ["1"]
                filename = None
                if dl:
                    title = (camera(cam_id) or {}).get("name") or t(self.lang, "cam.section")
                    filename = re.sub(r"[^\w. -]", "_", f"{title}_{name}")
                self.send_file(fpath, "video/mp4", filename=filename)
                return
            media = watch_media(cam_id, video_dir, name, ARCHIVE.video_meta(video_dir, name), self.lang)
            if parse_qs(parsed.query).get("frag") == ["1"]:  # окно ролика над Timelapse: только плеер, без страницы
                self.send_html(str(media))
                return
            newer, older = ARCHIVE.watch_neighbours(cam_id, name)
            caption = f'{camera(cam_id)["name"]} · {format_caption(name)}'
            self.send_html(render_template("watch", self.lang, caption=esc(caption), media=media, newer=esc(newer),
                                           older=esc(older)))
            return

        if path.startswith("/thumb/"):
            parts = unquote(path[len("/thumb/"):]).split("/")
            if len(parts) != 2 or parts[0] not in known_dirs(user_cameras(self.user, self.role)) or not safe_name(parts[1]):
                self.send_error(404)
                return
            if not os.path.isfile(os.path.join(BASE_DIR, parts[0], parts[1])):
                self.send_error(404)
                return
            try:
                # имена кадров уникальны (время съёмки), содержимое не меняется — браузер может кэшировать
                self.send_file(thumb_path(parts[0], parts[1]), "image/jpeg", cache="private, max-age=86400")
            except FileNotFoundError:
                self.send_error(404)
            return

        if path.startswith("/img/"):
            parts = unquote(path[len("/img/"):]).split("/")
            if len(parts) != 2 or parts[0] not in known_dirs(user_cameras(self.user, self.role)) or not safe_name(parts[1]):
                self.send_error(404)
                return
            fpath = os.path.join(BASE_DIR, parts[0], parts[1])
            if not os.path.isfile(fpath):
                self.send_error(404)
                return
            self.send_file(fpath, "image/jpeg")
            return

        self.send_error(404)

    # ---- ссылки без входа (/s/<токен>): Live одной камеры; токен — в адресе, а не в cookie: у «Домой»-приложения iPhone
    # своя банка cookie, а адрес запуска (start_url манифеста) — тот же. Адреса запросов плеера (static/main.js, PAGE.liveBase):
    # /s/<токен>, /s/<токен>/{manifest.webmanifest,webrtc,webrtc-log,ping,stream.m3u8,seg_NNNNN.ts}; камера всегда та,
    # что у ссылки, — в адресе её нет, поэтому через ссылку нельзя ни другая камера, ни что-либо ещё в галерее.

    def share_open(self, path):
        """(ссылка, камера, что, токен) для /s/<токен>[/<что>] или None: ответ «Камера недоступна» уже отправлен. Нет такой
        ссылки, она истекла или удалена, камера выключена или удалена — один и тот же ответ."""
        self.share = True
        m = re.fullmatch(r"/s/([^/]*)(?:/([^/]*))?", path)
        item = SHARES.find(m.group(1)) if m else None
        cam = camera(item["camera"]) if item else None
        if cam is None or not cam.get("enabled", True):
            self.send_html(share_unavailable(self.lang), status=404)
            return None
        return item, cam, m.group(2) or "", m.group(1)

    def share_admit(self, item, page=False):
        """Зритель по ссылке считается (лимит [gallery] share_viewers_max); False — ответ 429 уже отправлен (page — на
        саму страницу: с текстом, на запросы плеера: без)."""
        client = f"{self.client_ip()}|{(self.headers.get('User-Agent') or '')[:100]}"
        if SHARES.admit(item["id"], client):
            return True
        if page:
            self.send_html(share_unavailable(self.lang, "share.too_many"), status=429)
        else:
            self.send_error(429, "Too many viewers")
        return False

    def share_get(self, path):
        got = self.share_open(path)
        if got is None:
            return
        item, cam, what, token = got
        seg = re.fullmatch(r"seg_\d{5}\.ts", what)
        if what not in ("", "manifest.webmanifest", "ping", "stream.m3u8") and not seg:
            self.send_error(404)
            return
        if what == "manifest.webmanifest":
            body = share_manifest(token, cam)
            self.send_response(200)
            self.send_header("Content-Type", "application/manifest+json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if not self.share_admit(item, page=what == ""):
            return
        if what == "":
            if SHARES.opened(item["id"]):
                log(f"shares: link {item['id']} {json.dumps(item['label'], ensure_ascii=False)} to {cam['id']} opened "
                    f"from {self.client_desc()}")
            ice = cloud_ice(self.headers.get("X-Zorcam-Ice")) if self.on_tunnel else []
            stun.note_cloud_ice(ice)
            self.send_html(render_share(self.lang, token, cam, ice))
        elif what == "ping":  # WebRTC после соединения запросов не шлёт: страница сама напоминает, что зритель на месте
            self.send_response(204)
            self.end_headers()
        else:
            self.send_live(cam["id"], what)

    def share_post(self, path):
        got = self.share_open(path)
        if got is None:
            return
        item, cam, what, _ = got
        if what not in ("webrtc", "webrtc-log"):
            self.send_error(404)
        elif self.share_admit(item):  # и отчёт об ошибке — запрос зрителя: считается и ограничен, как остальные
            if what == "webrtc-log":
                self.webrtc_report()
            else:
                self.webrtc_exchange(cam["id"], ("share", self.on_tunnel, item["id"]))

    def share_base(self):
        """Начало адреса ссылки для копирования — домашний адрес устройства (решение владельца: ссылка локальная):
        адрес, по которому открыта эта страница; открыта через облако — http://<адрес устройства в домашней сети>;
        не вышло — пусто (страница делает адрес полным по своему)."""
        if self.on_tunnel:
            ip = lan_ip()
            return f"http://{ip}" if ip else ""
        host = self.request_host()
        return f"{'https' if self.https_front() else 'http'}://{host}" if host else ""

    def share_create(self):
        form = self.admin_form(4096)
        if form is None:
            return
        cam = camera(form.get("id", [""])[0])
        days = form.get("expires", ["never"])[0]
        if cam is None:
            self.send_error(404)
            return
        if days not in ("never", *map(str, shares.EXPIRY_DAYS)):
            self.send_error(400)
            return
        csrf = csrf_token(self.get_session_token())
        from_live = form.get("from") == ["live"]  # только известное значение: назад ведёт в Live, а не по чужому адресу
        try:
            item, token = SHARES.create(cam["id"], form.get("label", [""])[0],
                                        int(days) if days != "never" else None, creator=self.user_id)
        except ValueError:
            self.send_html(render_shares_page(self.lang, csrf, cam, self.share_base(), error=t(self.lang, "share.too_many_links"),
                                              from_live=from_live), status=400)
            return
        log(f"shares: link {item['id']} {json.dumps(item['label'], ensure_ascii=False)} to {cam['id']} created by {self.user}")
        # токен виден только здесь: на диске остался его хеш
        self.send_html(render_shares_page(self.lang, csrf, cam, self.share_base(), new=(item, token), from_live=from_live))

    def share_delete(self):
        form = self.admin_form(4096)
        if form is None:
            return
        cam_id = form.get("id", [""])[0]
        if camera(cam_id) is None or not SHARES.delete(form.get("share", [""])[0], cam_id):
            self.send_error(404)
            return
        log(f"shares: link {form['share'][0]} to {cam_id} deleted by {self.user}")
        self.redirect(f"/camera/{quote(cam_id, safe='')}/shares" + ("?from=live" if form.get("from") == ["live"] else ""))

    def send_live(self, cam_id, name):
        """HLS камеры: плейлист (stream.m3u8) или сегмент (seg_NNNNN.ts); доступ камеры проверил вызывающий."""
        stream = live_stream(cam_id)
        stream.touch()
        if name == "stream.m3u8":
            playlist = stream.wait_playlist()
            if playlist is None:
                self.send_error(503, "Live stream is not ready")
                return
            body = playlist.encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.apple.mpegurl")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-cache, no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        try:
            self.send_file(os.path.join(stream.dir, name), "video/mp2t")
        except FileNotFoundError:
            self.send_error(404)

    def tunnel_client_ip(self):
        """Адрес клиента, которого облако ставит в X-Zorcam-Client-IP запросам Яндекса через туннель (там
        client_address всегда 127.0.0.1). Верим только запросу на туннельном порту и только настоящему IP; иначе None."""
        if not self.on_tunnel:
            return None
        try:
            ip = ipaddress.ip_address((self.headers.get("X-Zorcam-Client-IP") or "").strip())
        except ValueError:
            return None
        return None if ip.is_loopback else str(ip)  # не делить счётчик с местными запросами

    def client_ip(self):
        """Адрес клиента для счётчиков неудачных входов. Через туннель — X-Zorcam-Client-IP от облака; от доверенного
        обратного прокси ([gallery] trusted_proxies) — последний элемент X-Forwarded-For (его дописал сам прокси);
        иначе адрес соединения: заголовок от кого попало ничего не значит."""
        peer = self.client_address[0]
        if self.on_tunnel:
            return self.tunnel_client_ip() or peer
        if peer in TRUSTED_PROXIES:
            last = (self.headers.get("X-Forwarded-For") or "").split(",")[-1].strip()
            try:
                return str(ipaddress.ip_address(last))
            except ValueError:
                pass
        return peer

    def client_desc(self):
        fwd = self.headers.get("X-Forwarded-For")
        tunnel = self.tunnel_client_ip()
        return (self.client_address[0] + (f" (X-Forwarded-For {fwd})" if fwd else "")
                + (f" (client {tunnel})" if tunnel else ""))

    def webrtc_log(self):
        """Причина, по которой браузер не смог подключиться по WebRTC (для journalctl)."""
        if self.current_session() is None:
            self.send_error(401)
            return
        self.webrtc_report()

    def webrtc_report(self):
        try:
            length = min(int(self.headers.get("Content-Length", 0)), 2000)
        except ValueError:
            length = 0
        text = self.rfile.read(length).decode("utf-8", errors="replace") if length > 0 else ""
        text = "".join(ch if ch.isprintable() else " " for ch in text)
        log(f"webrtc FAIL from {self.client_desc()}: {text}")
        self.send_response(204)
        self.end_headers()

    def proxy_webrtc(self):
        """Сигнализация WebRTC: SDP offer браузера -> go2rtc, SDP answer обратно. Медиа идёт напрямую на порт 8555."""
        session = self.current_session()
        if session is None:
            self.send_error(401)
            return
        cam_id = parse_qs(urlparse(self.path).query).get("cam", [""])[0]
        grant = zorcam_users.live_grant(session["id"], cam_id)
        cam = camera(cam_id)
        if not grant or not cam or not cam.get("enabled", True):
            self.send_error(404)
            return
        if self.on_tunnel:
            signed = zorcam_cloud.verify_identity(self.headers.get("X-Zorcam-Identity"),
                                                   access_generation=zorcam_users.generation(), include_session=True)
            if not signed:
                self.send_error(403)
                return
            binding = ("cloud", session["id"], signed, _token_key(self.get_session_token()), grant)
        else:
            binding = ("lan", session["id"], _token_key(self.get_session_token()), grant)
        self.webrtc_exchange(cam_id, binding)

    def webrtc_exchange(self, cam_id, binding):
        scope = (cam_id, binding)
        ticket = self.headers.get("X-Zorcam-Playback")
        action = self.headers.get("X-Zorcam-Action")
        if ticket is not None or action is not None:
            if self.headers.get("Content-Length", "0") != "0":
                self.send_error(400)
                return
            status = live_leases.update(GO2RTC_WEBRTC_URL, scope, ticket, action)
            if status != 204:
                self.send_error(status)
                return
            self.send_response(204)
            self.end_headers()
            return
        offer = self.read_offer()
        if offer is not None:
            self.webrtc_answer(cam_id, offer, self.on_tunnel, scope)

    def read_offer(self):
        """Тело запроса — SDP offer браузера; None — ответ 400 уже отправлен."""
        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            length = 0
        if length <= 0 or length > MAX_SDP_SIZE:
            self.send_error(400)
            return None
        return self.rfile.read(length)

    def webrtc_answer(self, cam_id, offer, cloud, scope):
        try:
            answer, lease = live_leases.offer(GO2RTC_WEBRTC_URL, cam_id, offer, MAX_SDP_SIZE)
            ticket = live_leases.register(scope, lease)
        except (OSError, ValueError, http.client.HTTPException):
            self.send_error(502, "Managed WebRTC unavailable")
            return
        text = answer.decode("utf-8", errors="replace")
        # кандидаты, по которым браузер из интернета дойдёт до проброшенного порта: внешний IP, найденный по STUN
        # (работает и через облако: устройство само за NAT с пробросом, TURN облака остаётся запасным путём), и адрес,
        # по которому открыта галерея (домен DDNS) — но не адрес облака: <id>.devices.<домен облака> ведёт на его сервер, а там
        # порта 8555 нет; домен, который у нас резолвится в частный адрес (KeenDNS из дома), тоже не годится
        if cloud:
            stun.note_cloud_ice(cloud_ice(self.headers.get("X-Zorcam-Ice")))
        host = public_host(self.request_host()) if not cloud else None
        page_ip = host_ip(host) if host else None
        ips = []
        for ip in (stun.external()[0], page_ip if page_ip and stun.usable(page_ip) else None):
            if ip and ip not in ips:
                ips.append(ip)
                text = add_candidates(text, ip)
        if ips:
            answer = text.encode()
        log(f"webrtc offer from {self.client_desc()}: candidates: {sdp_candidates(text)}")
        self.send_response(201)
        self.send_header("Content-Type", "application/sdp")
        self.send_header("X-Zorcam-Playback", ticket)
        self.send_header("Content-Length", str(len(answer)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(answer)

    def send_json(self, obj, status=200):
        self.send_json_bytes(json.dumps(obj).encode(), status=status)

    def send_json_bytes(self, body, gzipped=False, status=200):
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        if gzipped:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def read_json(self, limit=8192):
        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            return None
        if length <= 0 or length > limit:
            return None
        try:
            data = json.loads(self.rfile.read(length))
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    def push_subscribe(self, subscribe):
        session = self.current_session()
        if session is None:
            self.send_error(401)
            return
        user, role, uid = session["name"], session["role"], session["id"]
        if role == "liveviewer":
            self.send_error(403)
            return
        data = self.read_json()
        if PUSH is None or data is None:
            self.send_error(400)
            return
        if not same_secret(data.get("csrf", ""), csrf_token(self.get_session_token())):
            self.send_error(403)
            return
        if not subscribe:
            # чужую подписку не снять (её endpoint — секрет её владельца, но не повод доверять); admin снимает любую
            endpoint = str(data.get("endpoint", ""))
            PUSH.remove(endpoint, user_id=None if role == "admin" else uid)
            self.send_json({"ok": True})
            return
        sub = data.get("subscription")
        known = isinstance(sub, dict) and sub.get("endpoint") in PUSH.subscriptions
        device_lang = i18n.from_accept_language(self.headers.get("Accept-Language"))
        # приложение переподписывается при каждом открытии (quiet): выбор языка на устройстве доходит до push
        if not PUSH.add(sub, self.headers.get("User-Agent", ""), user, device_lang, self.chosen_lang, user_id=uid):
            self.send_error(400)
            return
        if not known and not data.get("quiet"):
            log(f"push: new subscription from {self.client_desc()}, total {PUSH.count()}")
            threading.Thread(target=PUSH.send_all, args=(lambda s: {
                "title": "Zorcam", "body": t(push_lang(s), "push.enabled"), "tag": "zorcam-test",
                "url": "/?tab=live",
            }, log, sub["endpoint"]), daemon=True).start()
        self.send_json({"ok": True})

    def form_csrf(self):
        return csrf_token(self.get_session_token())

    def admin_form(self, limit=65536):
        """Форма администратора с CSRF-токеном сессии; None — ответ уже отправлен."""
        token = self.get_session_token()
        if not self.require_auth() or not self.require_role("admin"):
            return None
        form = self.read_form(limit)
        if form is None:
            self.send_error(400)
            return None
        if not same_secret(form.get("csrf", [""])[0], csrf_token(token)):
            self.send_error(403)
            return None
        return form

    def notify_set(self):
        """Переключатель на вкладке «Уведомления»: свой выбор с сохранением в локальной БД. Роль — от viewer, CSRF — токеном
        сессии, как у остальных форм; камера — из доступных этому пользователю. Включение камеры с выключенным тумблером
        «Уведомления о движении» включает и его (cameras.json; как любое изменение файла, перезапускает детектор и go2rtc)."""
        token = self.get_session_token()
        if not self.require_auth() or not self.require_role("viewer"):
            return
        data = self.read_json(4096)
        if data is None or not same_secret(data.get("csrf", ""), csrf_token(token)):
            self.send_error(403)
            return
        cam, on = data.get("camera"), data.get("on")
        allowed = {c["id"] for c in user_cameras(self.user, self.role)}
        if not isinstance(on, bool) or not (cam == "all" or cam in allowed):
            self.send_error(400)
            return
        if on and cam != "all":
            cams = cameras()
            target = next((c for c in cams if c["id"] == cam), None)
            if target is not None and not target["notify_motion"]:  # включили здесь — включаем и в настройках камеры
                target["notify_motion"] = True
                zorcam_config.save_cameras(cams)
                log(f"cameras: {cam} motion notifications switched on by {self.user} from the Alerts tab")
        if not zorcam_users.set_notify(self.user, None if cam == "all" else cam, on, expected_id=self.user_id):
            self.send_error(409)
            return
        log(f"notifications: {self.user} switched {cam} {'on' if on else 'off'}")
        self.send_json({"ok": True})

    def ptz_camera(self):
        """(камера или None, ID) из /ptz/<ID> для viewer и выше; камера — включённая и доступная пользователю;
        None вместо пары — ответ уже отправлен."""
        if not self.require_auth() or not self.require_role("viewer"):
            return None
        cam_id = unquote(urlparse(self.path).path.rsplit("/", 1)[-1])
        cam = next((c for c in user_cameras(self.user, self.role) if c["id"] == cam_id and c.get("enabled", True)), None)
        return cam, cam_id

    def ptz_status(self):
        """GET /ptz/<ID>: {"ptz": true, "pan", "zoom"}, если камера умеет поворачиваться или зумить (для показа кнопок
        в Live: стрелки — pan, «−» «+» — zoom)."""
        got = self.ptz_camera()
        if got is None:
            return
        if got[0] is None:
            self.send_error(404)
            return
        if not got[0].get("onvif_url"):
            self.send_json({"ptz": False, "reason": "no_onvif_url"})  # к камере не ходим
            return
        cap = ptz_of(got[0])
        self.send_json({"ptz": True, "pan": cap.get("pan", True), "zoom": cap.get("zoom", True)} if cap else {"ptz": False})

    def ptz_command(self):
        """POST /ptz/<ID> {csrf, action: move|stop, dir}: непрерывное движение камеры (с остановкой по таймеру камеры) или
        остановка. Роль — от viewer, CSRF — токеном сессии (как у notify_set), камера — из доступных пользователю."""
        token = self.get_session_token()
        got = self.ptz_camera()
        if got is None:
            return
        data = self.read_json(1024)
        if data is None or not same_secret(data.get("csrf", ""), csrf_token(token)):
            self.send_error(403)
            return
        cam, action, direction = got[0], data.get("action"), data.get("dir")
        if cam is None:
            self.send_error(404)
            return
        if action not in ("move", "stop") or (action == "move" and direction not in PTZ_DIRS):
            self.send_error(400)
            return
        if not cam.get("onvif_url"):
            self.send_json({"ok": False, "error": "no_onvif_url"}, status=409)
            return
        cap = ptz_of(cam)
        # направление, которого камера не умеет (стрелки у камеры с одним зумом и наоборот), — как камера без PTZ
        if cap is None or (action == "move" and not cap.get("zoom" if direction in ("in", "out") else "pan", True)):
            self.send_json({"ok": False, "error": "unsupported"}, status=409)
            return
        if action == "move":
            now = time.monotonic()
            if now - PTZ_LAST.get(cam["id"], 0) < PTZ_MIN_GAP:
                self.send_json({"ok": False, "error": "rate"}, status=429)
                return
            PTZ_LAST[cam["id"]] = now
        user, password = cam["rtsp_user"], zorcam_config.camera_password(cam["id"])
        try:
            if action == "stop":
                onvif.ptz_stop(cap, user, password)
            else:
                x, y, z = (v * PTZ_SPEED for v in PTZ_DIRS[direction])
                onvif.ptz_move(cap, user, password, x, y, z, PTZ_MOVE_SECONDS)
        except onvif.OnvifError as e:
            log(f"ptz: {cam['id']}: {action}: {e}")
            ptz_forget(cam["id"])
            self.send_json({"ok": False, "error": e.key}, status=502)
            return
        self.send_json({"ok": True})

    def storage_delete(self):
        """Кнопки удаления записей камеры на странице «Настройки» (только admin, с CSRF-токеном, как /config)."""
        form = self.admin_form(4096)
        if form is None:
            return
        scope, cam_id = form.get("scope", [""])[0], form.get("cam", [""])[0]
        if scope not in ("frames", "videos", "all") or not camera(cam_id):
            self.send_error(400)
            return
        frames, videos, size = delete_recordings(cam_id, scope)
        log(f"storage: {self.user} deleted {scope} of {cam_id}: {frames} frames, {videos} videos, {size} bytes")
        self.redirect(settings_url("cameras"))  # без страницы «Удалено»: список камер сам покажет нули

    def users_save(self):
        """Вкладка «Польз.»: пароль (пусто — не менять), права и доступ к камерам пользователя; или новый
        пользователь (new=1: имя, права, пароль, камеры). Смена пароля завершает сессии этого пользователя
        на других устройствах."""
        form = self.admin_form(8192)
        if form is None:
            return
        users = zorcam_users.load()
        get = lambda k: form.get(k, [""])[0]  # noqa: E731
        p1, p2, role, cams = get("password"), get("repeat"), get("role"), set(form.get("cam", []))
        new = get("new") == "1"
        if new:
            name, key = get("name").strip(), "new"
            if not zorcam_users.name_ok(name) or name.lower() == zorcam_users.ADMIN:
                err = Msg("users.bad_name", n=zorcam_users.MAX_NAME)
            elif zorcam_users.find(name):  # вход без учёта регистра: Slava и slava — одно имя
                err = Msg("users.name_taken")
            else:
                err = password_error(p1, p2, required=True)
        else:
            name = key = get("user")
            if name not in users:
                self.send_error(404)
                return
            err = password_error(p1, p2, required=False)
        is_admin = name == zorcam_users.ADMIN and not new
        if not is_admin and role not in USER_ROLES:
            self.send_error(400)
            return
        if err:
            raw = {"name": name, "role": role, "cam": sorted(cams)} if new else None
            self.send_html(render_settings(self.role, self.lang, self.user, csrf_token(self.get_session_token()),
                                           tab="users", users_error=(key, err), users_raw=raw,
                                           chosen_lang=self.chosen_lang), status=400)
            return
        allowed = {c["id"] for c in cameras()} & cams
        if p1:
            try:
                changed = zorcam_users.set_user(name, "admin" if is_admin else role, p1, create_only=new,
                                                expected_id=None if new else users[name]["id"],
                                                keep=_token_key(self.get_session_token()),
                                                cameras=allowed)
            except ValueError:
                changed = None
        elif not is_admin:
            changed = zorcam_users.set_role(name, role, expected_id=users[name]["id"], cameras=allowed)
        else:
            changed = True
        if not changed:
            self.send_error(409, "User changed while this form was open")
            return
        log(f"users: {'created' if new else 'updated'} {name} by {self.user} from {self.client_desc()}")
        self.redirect(settings_url("users") + "&saved=" + quote(name))

    def users_delete(self):
        """Удалить пользователя (кроме admin); его сессии сразу перестают действовать."""
        form = self.admin_form(4096)
        if form is None:
            return
        name = form.get("user", [""])[0]
        users = zorcam_users.load()
        if name not in users or users[name]["role"] == "admin":
            self.send_error(400)
            return
        if not zorcam_users.delete_user(name, expected_id=users[name]["id"]):
            self.send_error(409, "User changed while this form was open")
            return
        with _cloud_sessions_lock:
            _cloud_sessions.pop(name, None)
        log(f"users: {name} deleted by {self.user} from {self.client_desc()}")
        self.redirect(settings_url("users"))

    def sessions_others(self):
        """«Выйти на других устройствах»: все сессии этого пользователя, кроме текущей. Любая роль."""
        token = self.get_session_token()
        if not self.require_auth() or not self.require_role("liveviewer"):
            return
        form = self.read_form(4096)
        if form is None:
            self.send_error(400)
            return
        if not same_secret(form.get("csrf", [""])[0], csrf_token(token)):
            self.send_error(403)
            return
        count = end_sessions(self.user, keep=token)
        log(f"sessions: {self.user} signed out {count} other session(s) from {self.client_desc()}")
        self.redirect(settings_url("users") + "&signed_out=1")

    def users_sessions(self):
        """admin завершает все сессии другого пользователя (себе — «Выйти на других устройствах»)."""
        form = self.admin_form(4096)
        if form is None:
            return
        name = form.get("user", [""])[0]
        if name not in zorcam_users.load() or name == self.user:
            self.send_error(400)
            return
        count = end_sessions(name)
        log(f"sessions: {name} signed out everywhere ({count} session(s)) by {self.user} from {self.client_desc()}")
        self.redirect(settings_url("users") + "&ended=" + quote(name))

    def motion_event(self):
        """Сигнал от детектора движения (zorcam-nvr-capture) — только с самого Pi, на порту 80 и с общим секретом
        (X-Zorcam-Internal): иначе его мог бы слать любой локальный процесс или запрос из интернета через прокси."""
        if (self.on_tunnel or self.client_address[0] != "127.0.0.1" or self.headers.get("X-Forwarded-For")
                or not INTERNAL_TOKEN or not same_secret(self.headers.get("X-Zorcam-Internal"), INTERNAL_TOKEN)):
            self.send_error(403)
            return
        data = self.read_json() or {}
        self.send_json({"ok": True})
        cam_id = str(data.get("camera", ""))
        cam = camera(cam_id)
        if cam is not None and YANDEX is not None:  # датчик движения в «Доме с Алисой» — независимо от push
            YANDEX.motion(cam_id)
        if cam is not None and MQTT is not None and cam.get("enabled", True):  # MQTT: все включённые камеры, независимо от push
            MQTT.motion(cam_id)
        binding = zorcam_cloud.load() if cam is not None else {}
        if binding.get("paired") and zorcam_cloud.current_installation(binding):
            viewers = sorted(zorcam_users.ADMIN if row["role"] == "admin" else row["id"]
                             for row in zorcam_users.camera_recipients(cam_id))
            try:
                _cloud_events.put_nowait((cam_id, cam["name"], str(data.get("name", "")), viewers, binding["device_id"]))
            except queue.Full:
                log(f"cloud: motion event {cam_id} dropped (the cloud does not answer)")
        # каждое решение — в журнал: «не пришло уведомление» разбирается по одной строке
        skip = None
        if cam is None:
            skip = "unknown camera"
        elif not cam["notify_motion"]:  # тумблер «Уведомления о движении» камеры
            skip = "motion notifications are off for the camera"
        elif PUSH is None:
            skip = "push is not available"
        elif not PUSH.count():
            skip = "no push subscriptions"
        else:
            now = time.time()
            with _push_lock:  # не чаще раза в motion_cooldown для каждой камеры
                left = PUSH_COOLDOWN - (now - _last_push.get(cam_id, 0.0))
                if left > 0:
                    skip = f"motion_cooldown, {left:.0f} s left"
                else:
                    _last_push[cam_id] = now
        if skip:
            log(f"motion push {cam_id}: skipped ({skip})")
            return
        ts = parse_ts(str(data.get("name", "")))
        body = f"{cam['name']}, {ts.strftime('%H:%M:%S')}" if ts else cam["name"]
        threading.Thread(target=motion_push, args=(cam_id, body, ts.strftime("%Y%m%d_%H%M%S") if ts else None),
                         daemon=True).start()


    # ---- мастер первичной настройки


    def setup_users_save(self):
        """Шаг 2: пароль admin; затем вход под admin."""
        if not setup_needed():
            self.redirect("/login")
            return
        if not self.setup_allowed():
            return
        form = self.setup_form()
        if form is None:
            return
        p1, p2 = form.get("password", [""])[0], form.get("repeat", [""])[0]
        err = password_error(p1, p2, required=True)
        if err:
            self.send_html(USER_PAGES.render_setup_users(self.lang, form["csrf"][0], err), status=400)
            return
        uid = zorcam_users.create_admin(p1)
        if uid is None:
            self.redirect("/login")
            return
        log(f"setup: user {zorcam_users.ADMIN} (admin) created from {self.client_desc()}")
        self.redirect("/setup/cameras", session_cookie(create_session(zorcam_users.ADMIN, user_id=uid),
                                                       secure=self.https_front()))

    def after_password(self):
        """Куда ведёт «Смените пароль» после «Сохранить» и «Пропустить»: камер ещё нет — к их добавлению (шаг 3 мастера),
        иначе на главную."""
        return "/" if cameras() else "/setup/cameras"

    def password_save(self):
        """«Смените пароль» → «Сохранить»: свой пароль admin вместо выданного установщиком (метка initial снимается, как
        при любой установке пароля); остальные сессии admin завершаются, как при смене пароля в «Польз.»."""
        form = self.admin_form(8192)
        if form is None:
            return
        p1, p2 = form.get("password", [""])[0], form.get("repeat", [""])[0]
        err = password_error(p1, p2, required=True)
        if err:
            self.send_html(USER_PAGES.render_password_change(self.lang, csrf_token(self.get_session_token()), err), status=400)
            return
        zorcam_users.set_user(self.user, "admin", p1, expected_id=self.user_id,
                              keep=_token_key(self.get_session_token()))
        log(f"users: {self.user} replaced the password set by the installer, from {self.client_desc()}")
        self.redirect(self.after_password())

    def password_skip(self):
        """«Смените пароль» → «Пропустить»: пароль от установщика остаётся, метка initial снимается — больше не спрашивать."""
        form = self.admin_form(4096)
        if form is None:
            return
        zorcam_users.clear_initial(self.user)
        log(f"users: {self.user} kept the password set by the installer, from {self.client_desc()}")
        self.redirect(self.after_password())


    # ---- облако Zorcam

    def storage_request(self):
        """Заявка root-сервису zorcam-nvr-storage (path-юнит запускает его сразу): отформатировать и использовать
        USB-диск, подключить его как есть (ext4) или отключить. Диск сервис проверит по lsblk заново."""
        form = self.admin_form(4096)
        if form is None:
            return
        action, disk = form.get("action", [""])[0], form.get("disk", [""])[0]
        if action not in STORAGE_ACTIONS or (action != "forget" and disk not in {d["path"] for d in usb_disks()}):
            self.send_error(400)
            return
        os.makedirs(zorcam_storage.STORAGE_DIR, exist_ok=True)
        zorcam_storage.write_json(zorcam_storage.REQUEST_FILE, {"action": action, "disk": disk, "user": self.user,
                                                                 "time": time.time()}, 0o600)
        log(f"storage: {action} {disk} asked by {self.user} from {self.client_desc()}")
        self.redirect(settings_url("general") + "#storage")

    def cloud_connect(self):
        form = self.admin_form(4096)
        if form is None:
            return
        server = form.get("server", [""])[0]
        ok, why = zorcam_cloud.start_pairing(server, socket.gethostname() or "Zorcam", VERSION,
                                             access_generation=zorcam_users.generation())
        log(f"cloud: pairing with {server} started by {self.user}" if ok else f"cloud: cannot start pairing: {why[0]} {why[1:] or ''}")
        if not ok:
            lang = self.lang
            csrf = csrf_token(self.get_session_token())
            self.send_html(render_settings(self.role, lang, self.user, csrf, chosen_lang=self.chosen_lang,
                                           general=banner("bad", t(lang, "cloud.failed", why=Msg(why[0], **(why[1] if len(why) > 1 else {}))))),
                           status=502)
            return
        self.redirect("/settings")

    def cloud_disconnect(self):
        form = self.admin_form(4096)
        if form is None:
            return
        zorcam_cloud.unlink()
        log(f"cloud: disconnected by {self.user}")
        self.redirect("/settings")


    def do_HEAD(self):
        """Яндекс проверяет адрес навыка запросом HEAD /yandex/v1.0; iOS при добавлении на экран «Домой»
        может проверять значок запросом HEAD — без ответа 200 рисует вместо него букву."""
        path = urlparse(self.path).path
        if path in STATIC_FILES:
            try:
                size = os.path.getsize(ICON_FILES[path])
            except OSError:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(size))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
        elif path.rstrip("/") != "/yandex/v1.0":
            self.send_error(404)
        elif INTEGRATIONS.yandex_open(self):
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()


    def foreign_post(self):
        """Запрос, который браузер послал со страницы другого источника. Через облако устройства живут на
        <id>.devices.<домен облака> — для браузера один «сайт», и cookie облака уходят и со страницы чужого устройства.
        Sec-Fetch-Site (все современные браузеры) — только same-origin и none; иначе Origin должен быть адресом
        самого устройства; нет ни того, ни другого (curl, старые клиенты) — пропускаем: формы защищены токенами."""
        site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if site:
            return site not in ("same-origin", "none")
        origin = self.headers.get("Origin")
        if origin is None:
            return False
        host = urlparse(origin).netloc.lower()
        ours = {(self.headers.get("Host") or "").strip().lower(),
                (self.headers.get("X-Forwarded-Host") or "").split(",")[0].strip().lower()} - {""}
        return host not in ours

    def do_POST(self):
        path = urlparse(self.path).path
        # машинные адреса (детектор, Яндекс) браузер не вызывает; остальное — только со страниц самого устройства
        if (path != "/internal/motion" and path != "/yandex/token" and not path.startswith("/yandex/v1.0/")
                and self.foreign_post()):
            log(f"post: {mask_share(path)} refused, cross-site request from {self.client_desc()} "
                f"(Sec-Fetch-Site {self.headers.get('Sec-Fetch-Site')}, Origin {self.headers.get('Origin')})")
            self.send_error(403)
            return
        if path.startswith("/s/"):  # ссылка без входа
            self.share_post(path)
            return
        for component in (CONFIGURATION, CAMERA_ADMIN, INTEGRATIONS):
            if component.handle_post(self, path):
                return
        routes = {
            "/internal/motion": self.motion_event,
            "/push/subscribe": lambda: self.push_subscribe(True),
            "/push/unsubscribe": lambda: self.push_subscribe(False),
            "/storage/delete": self.storage_delete,
            "/users/save": self.users_save,
            "/users/delete": self.users_delete,
            "/users/sessions": self.users_sessions,
            "/sessions/others": self.sessions_others,
            "/live/webrtc": self.proxy_webrtc,
            "/live/webrtc-log": self.webrtc_log,
            "/setup/users": self.setup_users_save,
            PASSWORD_URL: self.password_save,
            PASSWORD_URL + "/skip": self.password_skip,
            "/camera/shares/create": self.share_create,
            "/camera/shares/delete": self.share_delete,
            "/cloud/connect": self.cloud_connect,
            "/settings/storage": self.storage_request,
            "/settings/notify": self.notify_set,
            "/cloud/disconnect": self.cloud_disconnect,
        }
        if path in routes:
            routes[path]()
            return
        if re.fullmatch(r"/ptz/[^/]+", path):
            self.ptz_command()
            return
        if path != "/login":
            self.send_error(404)
            return
        form = self.read_form(8192) or {}
        username = form.get("username", [""])[0]
        password = form.get("password", [""])[0]
        client_ip = self.client_ip()

        if is_locked_out(client_ip) or user_locked_out(username):
            self.send_html(login_page(self.lang, "login.locked"), status=429)
            return

        if self.on_tunnel:
            self.send_error(403)
            return
        user = zorcam_users.authenticate(username.strip(), password)
        token = (create_session(user["name"], user_id=user["id"], password_hash=user["hash"]) if user else None)
        if token:
            clear_user_failed(username)
            log(f"login: {user['name']} ({user['role']}) from {self.client_desc()}")
            self.send_response(302)
            self.send_header("Location", "/?tab=live")
            self.send_header("Set-Cookie", session_cookie(token, secure=self.https_front()))
            self.end_headers()
            return

        register_failed(client_ip)
        pause = register_user_failed(username)
        if pause:
            # набранное имя — в журнал, только если такой пользователь есть: в поле имени могли набрать пароль
            who = (json.dumps(zorcam_users.find(username.strip()), ensure_ascii=False)
                   if zorcam_users.find(username.strip()) else "an unknown name")
            log(f"login: sign-in as {who} is closed for {pause} s after repeated failures "
                f"(last from {self.client_desc()})")
        self.send_html(login_page(self.lang, "login.wrong"), status=401)


class Server(ThreadingHTTPServer):
    request_queue_size = 64  # сетка превью открывает подключения пачкой; по умолчанию очередь — 5
    max_connections = MAX_CONNECTIONS

    def __init__(self, address, handler, tunnel=False):
        self.tunnel = tunnel  # туннельный порт: см. Handler.on_tunnel
        self.slots = threading.BoundedSemaphore(self.max_connections)
        self.activity = gallery_watch.Activity("tunnel" if tunnel else "lan", self.max_connections)
        super().__init__(address, handler)

    def exempt(self, client_address):
        """Сам Pi на порту 80 (проверка /login для watchdog systemd, детектор) мимо лимита: иначе соединения из
        сети, занявшие все места, остановили бы WATCHDOG=1 и systemd перезапустил бы галерею. Туннельный порт
        целиком приходит с 127.0.0.1 (frpc), там лимит действует для всех."""
        if self.tunnel:
            return False
        try:
            ip = ipaddress.ip_address(client_address[0])
        except ValueError:
            return False
        return (getattr(ip, "ipv4_mapped", None) or ip).is_loopback

    def process_request(self, request, client_address):
        """Поток на соединение, но не больше max_connections одновременно: остальные закрываются сразу, а не копят
        потоки (память Pi 3), пока их кто-то держит открытыми."""
        if self.exempt(client_address):
            return super().process_request(request, client_address)
        if not self.slots.acquire(blocking=False):
            self.activity.reject()
            self.shutdown_request(request)
            return
        self.activity.connection(1)
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.activity.connection(-1)
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            if not self.exempt(client_address):
                self.activity.connection(-1)
                self.slots.release()

    def handle_error(self, request, client_address):
        """Телефон оборвал загрузку (перемотка или закрытие ролика) — обычное дело, не ошибка: без трассировки
        в журнале. Остальные ошибки — как раньше, с трассировкой."""
        if isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError)):
            return
        super().handle_error(request, client_address)


if __name__ == "__main__":
    for e in CFG.errors:
        log(f"config: {e}")
    threading.Thread(target=prune_thumbs, daemon=True).start()
    threading.Thread(target=HEALTH.loop, daemon=True).start()
    threading.Thread(target=config_watch_loop, daemon=True).start()
    if YANDEX is not None:
        threading.Thread(target=YANDEX.loop, daemon=True).start()
    if MQTT is not None:
        threading.Thread(target=MQTT.loop, daemon=True).start()
    threading.Thread(target=cloud_event_loop, daemon=True).start()
    threading.Thread(target=stun.loop, args=(log,), daemon=True).start()
    # туннель облака — отдельный порт только на localhost; заголовкам облака и адресам Яндекса галерея верит только там
    server = Server(("0.0.0.0", PORT), Handler)
    activity = [server.activity]
    try:
        tunnel_server = Server(("127.0.0.1", TUNNEL_PORT), Handler, tunnel=True)
        activity.append(tunnel_server.activity)
        threading.Thread(target=tunnel_server.serve_forever, daemon=True).start()
    except OSError as e:  # порт занят: без облака можно жить, без галереи дома — нет
        log(f"tunnel port {TUNNEL_PORT} is not available, the cloud cannot reach the gallery: {e}")
    threading.Thread(target=watchdog_loop, args=(activity,), daemon=True).start()
    server.serve_forever()
