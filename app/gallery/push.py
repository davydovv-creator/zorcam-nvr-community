"""Web Push (RFC 8030/8291/8292) без внешних библиотек, кроме python3-cryptography.

Ключи VAPID и подписки браузеров хранятся в /var/lib/zorcam-nvr/config (права 600).
"""
import base64
import json
import os
import re
import struct
import time
import urllib.error
import urllib.request
from urllib.parse import urlparse

import zorcam_users

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

CONFIG_DIR = os.path.join(os.environ.get("ZORCAM_STATE_DIR", "/var/lib/zorcam-nvr"), "config")
VAPID_KEY_FILE = os.path.join(CONFIG_DIR, "vapid_private.pem")
# контакт владельца для push-сервисов (Apple требует mailto: или https:)
VAPID_SUBJECT = os.environ.get("ZORCAM_PUSH_SUBJECT", "mailto:zorcamnvr@yandex.ru")
GONE_REASONS = {"VapidPkHashMismatch", "BadDeviceToken", "Unregistered", "ExpiredSubscription"}
TTL = 600  # сек: сколько push-сервис хранит уведомление, если телефон не в сети
RECORD_SIZE = 4096
# push-сервисы браузеров: адрес подписки приходит от клиента, и устройство само шлёт на него запрос — любой другой
# хост был бы запросом из домашней сети по выбору пользователя (SSRF)
PUSH_HOSTS = ("fcm.googleapis.com",)  # Chrome, Edge, Android
PUSH_SUFFIXES = (".push.apple.com", ".push.services.mozilla.com", ".notify.windows.com")  # Safari, Firefox, Edge


def allowed_endpoint(endpoint):
    """https, без логина в адресе, хост — известный push-сервис."""
    try:
        u = urlparse(endpoint)
        host = (u.hostname or "").lower()
        port = u.port
    except (ValueError, AttributeError):
        return False
    return (u.scheme == "https" and not u.username and not u.password and port in (None, 443)
            and (host in PUSH_HOSTS or host.endswith(PUSH_SUFFIXES)))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Без перенаправлений: push-сервис не должен отправить запрос устройства на другой адрес."""

    def redirect_request(self, *args, **kwargs):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def b64url(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def b64url_decode(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _write_private(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


def _raw_public(key):
    return key.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )


def _hkdf(salt, ikm, info, length):
    return HKDF(algorithm=hashes.SHA256(), length=length, salt=salt, info=info).derive(ikm)


def encrypt(payload, p256dh, auth):
    """Тело запроса aes128gcm (RFC 8291) для подписки с ключами p256dh/auth (base64url)."""
    ua_public = b64url_decode(p256dh)
    auth_secret = b64url_decode(auth)
    as_key = ec.generate_private_key(ec.SECP256R1())
    as_public = _raw_public(as_key)
    ua_key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_public)
    ecdh_secret = as_key.exchange(ec.ECDH(), ua_key)
    ikm = _hkdf(auth_secret, ecdh_secret, b"WebPush: info\x00" + ua_public + as_public, 32)
    salt = os.urandom(16)
    cek = _hkdf(salt, ikm, b"Content-Encoding: aes128gcm\x00", 16)
    nonce = _hkdf(salt, ikm, b"Content-Encoding: nonce\x00", 12)
    ciphertext = AESGCM(cek).encrypt(nonce, payload + b"\x02", None)
    header = salt + struct.pack(">IB", RECORD_SIZE, len(as_public)) + as_public
    return header + ciphertext


class PushService:
    def __init__(self):
        self.key = self._load_or_create_key()
        self.public_key = b64url(_raw_public(self.key))

    # ---------------------------------------------------------------- хранение
    def _load_or_create_key(self):
        try:
            with open(VAPID_KEY_FILE, "rb") as f:
                return serialization.load_pem_private_key(f.read(), password=None)
        except FileNotFoundError:
            key = ec.generate_private_key(ec.SECP256R1())
            pem = key.private_bytes(
                serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
            )
            _write_private(VAPID_KEY_FILE, pem)
            return key

    @staticmethod
    def _subscription(row):
        return {"user": row["name"], "user_id": row["user_id"], "label": row["label"],
                "lang": row["lang"], "pick": row["pick"], "keys": {"p256dh": row["p256dh"], "auth": row["auth"]}}

    @property
    def subscriptions(self):
        with zorcam_users.database() as db:
            return {row["endpoint"]: self._subscription(row) for row in db.execute(
                "SELECT s.*,u.name FROM push_subscriptions s JOIN users u ON u.id=s.user_id")}

    def add(self, sub, label="", user="", lang="", pick=None, *, user_id=None):
        """Validate and attach the subscriptions of a signed-in browser."""
        try:
            endpoint = sub["endpoint"]
            p256dh, auth = sub["keys"]["p256dh"], sub["keys"]["auth"]
            if not allowed_endpoint(endpoint) or len(b64url_decode(p256dh)) != 65 or len(b64url_decode(auth)) != 16:
                return False
        except (KeyError, TypeError, ValueError, AttributeError):
            return False
        with zorcam_users.database(write=True) as db:
            owner = db.execute("SELECT id FROM users WHERE name=? AND role IN ('admin','viewer') "
                               "AND (? IS NULL OR id=?)", (user, user_id, user_id)).fetchone()
            if owner is None:
                return False
            owner_id = owner["id"]
            prior = db.execute("SELECT user_id,p256dh,auth FROM push_subscriptions WHERE endpoint=?",
                               (endpoint,)).fetchone()
            if prior and prior["user_id"] != owner_id and (prior["p256dh"], prior["auth"]) != (p256dh, auth):
                return False
            # Repeated subscription from the same browser with the same language does not write.
            db.execute("INSERT INTO push_subscriptions VALUES (?,?,?,?,?,?,?) ON CONFLICT(endpoint) DO UPDATE SET "
                       "user_id=excluded.user_id,p256dh=excluded.p256dh,auth=excluded.auth,label=excluded.label,"
                       "lang=excluded.lang,pick=excluded.pick WHERE user_id!=excluded.user_id OR p256dh!=excluded.p256dh "
                       "OR auth!=excluded.auth OR label!=excluded.label OR lang!=excluded.lang OR pick IS NOT excluded.pick",
                       (endpoint, owner_id, p256dh, auth, label[:200], lang, pick))
        return True

    def remove(self, endpoint, *, user_id=None, previous=None):
        with zorcam_users.database(write=True) as db:
            if previous is not None:
                db.execute("DELETE FROM push_subscriptions WHERE endpoint=? AND user_id=? AND p256dh=? AND auth=?",
                           (endpoint, previous["user_id"], previous["keys"]["p256dh"], previous["keys"]["auth"]))
            else:
                db.execute("DELETE FROM push_subscriptions WHERE endpoint=? AND (? IS NULL OR user_id=?)",
                           (endpoint, user_id, user_id))

    def count(self):
        with zorcam_users.database() as db:
            return db.execute("SELECT COUNT(*) FROM push_subscriptions").fetchone()[0]

    def _current(self, endpoint, sub):
        with zorcam_users.database() as db:
            return bool(db.execute("SELECT 1 FROM push_subscriptions s JOIN users u ON u.id=s.user_id "
                                   "WHERE s.endpoint=? AND u.id=? AND s.p256dh=? AND s.auth=? AND u.role!='liveviewer'",
                                   (endpoint, sub["user_id"], sub["keys"]["p256dh"], sub["keys"]["auth"])).fetchone())

    # ---------------------------------------------------------------- отправка
    def _vapid_header(self, endpoint):
        u = urlparse(endpoint)
        header = b64url(json.dumps({"typ": "JWT", "alg": "ES256"}).encode())
        claims = b64url(json.dumps({
            "aud": f"{u.scheme}://{u.netloc}",
            "exp": int(time.time()) + 12 * 3600,
            "sub": VAPID_SUBJECT,
        }).encode())
        signing_input = f"{header}.{claims}".encode()
        r, s = decode_dss_signature(self.key.sign(signing_input, ec.ECDSA(hashes.SHA256())))
        signature = b64url(r.to_bytes(32, "big") + s.to_bytes(32, "big"))
        return f"vapid t={header}.{claims}.{signature}, k={self.public_key}"

    def send_one(self, endpoint, keys, message):
        """Отправляет уведомление. Возвращает (HTTP-статус push-сервиса, причина отказа или "");
        статус 0 — сеть недоступна."""
        body = encrypt(json.dumps(message, ensure_ascii=False).encode(), keys["p256dh"], keys["auth"])
        req = urllib.request.Request(endpoint, data=body, method="POST", headers={
            "Content-Encoding": "aes128gcm",
            "Content-Type": "application/octet-stream",
            "TTL": str(TTL),
            "Urgency": "high",
            "Authorization": self._vapid_header(endpoint),
        })
        try:
            with _OPENER.open(req, timeout=15) as resp:
                return resp.status, ""
        except urllib.error.HTTPError as e:
            try:  # Apple объясняет отказ: {"reason": "VapidPkHashMismatch"}
                reason = str(json.loads(e.read(4096) or b"{}").get("reason") or "")
            except (OSError, ValueError, AttributeError):
                reason = ""
            return e.code, re.sub(r"[^A-Za-z0-9_.-]", "", reason)[:64]
        except (urllib.error.URLError, OSError):
            return 0, ""

    def send_all(self, message, log=print, only=None, user_ids=None):
        """Рассылает всем подпискам; only — только подписке с этим endpoint;
        user_ids — только подпискам с этими идентификаторами владельцев.
        message — dict или функция подписки (dict подписки -> dict), чтобы каждый получил текст на своём языке.
        Возвращает (сколько принял push-сервис, скольким подпискам отправляли)."""
        targets = [(e, s) for e, s in self.subscriptions.items()
                   if (only is None or e == only) and (user_ids is None or s["user_id"] in user_ids)]
        delivered = 0
        for endpoint, sub in targets:
            if not self._current(endpoint, sub):
                continue
            if not allowed_endpoint(endpoint):  # подписка из файла, куда её положили в обход add()
                self.remove(endpoint, previous=sub)
                log(f"push: subscription for {urlparse(endpoint).hostname} removed: not a known push service")
                continue
            body = message(sub) if callable(message) else message
            status, reason = self.send_one(endpoint, sub["keys"], body)
            # 404/410 — подписка отозвана браузером; VapidPkHashMismatch — сделана с ключом другой установки
            # (новая SD-карта): Apple отказывает ей всегда, iPhone подписку уже снял — повторять незачем
            if status in (404, 410) or reason in GONE_REASONS:
                self.remove(endpoint, previous=sub)
                log(f"push: subscription gone ({status}{' ' + reason if reason else ''}), removed: {sub.get('label', '')}")
            elif not 200 <= status < 300:
                log(f"push: HTTP {status}{' ' + reason if reason else ''} from {urlparse(endpoint).netloc} "
                    f"({sub.get('label', '')})")
            else:
                delivered += 1
        return delivered, len(targets)
