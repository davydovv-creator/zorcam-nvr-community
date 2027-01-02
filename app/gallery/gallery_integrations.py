"""Yandex Smart Home and MQTT settings, plus the tunnel-only skill routes."""

import posixpath
import threading
import time
from urllib.parse import parse_qs, unquote, urlencode

import mqtt
import yandex
import zorcam_users
from gallery_forms import HOST_INPUT, banner, post_button, settings_url, switch_row, th
from zorcam_html import cat, h
from zorcam_i18n import t

YANDEX_TOKEN_URL = "https://oauth.yandex.ru/authorize?response_type=token&client_id=c473ca268cd749d3a8371351a8f2bcbd"

YANDEX_MAX_FAILURES = 20
YANDEX_FAILURE_WINDOW = 3600


def is_yandex_path(path):
    """Keep paths resembling /yandex in the skill routes, including decoded and normalized paths."""
    plain = unquote(path).lower()
    return any(p.lstrip("/").startswith("yandex") for p in (path.lower(), plain, posixpath.normpath(plain)))


def yandex_need_cloud(lang):
    return h("div", t(lang, "ya.need_cloud"), class_="tip")


class Integrations:
    POST_ROUTES = {
        "/yandex/save": "yandex_save",
        "/mqtt/save": "mqtt_save",
        "/yandex/unlink": "yandex_admin_unlink",
        "/yandex/auth": "yandex_auth",
        "/yandex/token": "yandex_token",
    }
    YANDEX_POST_ACTIONS = {
        "/yandex/v1.0/user/devices/query": "query",
        "/yandex/v1.0/user/devices/action": "action",
        "/yandex/v1.0/user/unlink": "unlink",
    }

    def __init__(
        self, *, skill, broker, yandex_cloud_url, cameras, is_locked_out, register_failed, settings_page, log, version, debug
    ):
        self.skill = skill
        self.broker = broker
        self.yandex_cloud_url = yandex_cloud_url
        self.cameras = cameras
        self.is_locked_out = is_locked_out
        self.register_failed = register_failed
        self.settings_page = settings_page
        self.log = log
        self.version = version
        self.debug = debug
        self.yandex_failures = []
        self._failed_lock = threading.Lock()

    def _expire_failed(self, now):
        self.yandex_failures[:] = [failed for failed in self.yandex_failures if now - failed < YANDEX_FAILURE_WINDOW]

    def yandex_locked_out(self):
        with self._failed_lock:
            self._expire_failed(time.time())
            return len(self.yandex_failures) >= YANDEX_MAX_FAILURES

    def yandex_register_failed(self):
        with self._failed_lock:
            now = time.time()
            self._expire_failed(now)
            self.yandex_failures.append(now)
            return len(self.yandex_failures) == YANDEX_MAX_FAILURES

    def handle_get(self, request, path, query):
        if path not in ("/yandex", "/mqtt"):
            return False
        if not request.require_role("admin"):
            return True
        skill = path == "/yandex"
        if (self.skill if skill else self.broker) is None:
            request.send_error(503)
            return True
        render = self.render_yandex_page if skill else self.render_mqtt_page
        request.send_html(render(request.lang, request.form_csrf(), saved=parse_qs(query).get("saved") == ["1"]))
        return True

    def handle_post(self, request, path):
        if path in self.YANDEX_POST_ACTIONS:
            self.yandex_api(request, self.YANDEX_POST_ACTIONS[path])
            return True
        method = self.POST_ROUTES.get(path)
        if method is None:
            return False
        getattr(self, method)(request)
        return True

    def yandex_link_section(self, lang):
        """Show the integration status and the link to setup for the administrator."""
        if not self.yandex_cloud_url():
            return h("section", h("h2", t(lang, "ya.title")), yandex_need_cloud(lang))
        state = t(lang, "ya.linked" if self.skill and self.skill.status()["linked"] else "ya.not_linked")
        return h(
            "section",
            h("h2", t(lang, "ya.title")),
            h("div", h("div", t(lang, "ya.short"), h("span", state, class_="sub"), class_="k"), class_="row"),
            h("div", h("a", t(lang, "ya.open"), href="/yandex"), class_="actions"),
        )

    def render_yandex_page(self, lang, csrf, saved=False):
        """Render skill setup using the paired device URL. Never return saved credentials."""
        base = self.yandex_cloud_url()
        if not base:
            return self.settings_page(
                lang,
                t(lang, "ya.title"),
                settings_url("general"),
                sections=h(
                    "section",
                    h("h2", t(lang, "ya.title")),
                    yandex_need_cloud(lang),
                    h("div", h("a", t(lang, "ya.back"), href=settings_url("general")), class_="actions"),
                ),
            )
        st = self.skill.status()
        last = ""
        if st["last_result"]:
            key, result = st["last_result"]
            name = next((cam["name"] for cam in self.cameras() if cam["id"] == key), t(lang, "cam.section"))
            last = h("span", t(lang, "ya.last", result=f"{name} · {result}"), class_="sub")
        rows = [
            (t(lang, "ya.endpoint"), f"{base}/yandex"),
            (t(lang, "ya.client_id"), yandex.CLIENT_ID),
            (t(lang, "ya.auth_url"), f"{base}/yandex/auth"),
            (t(lang, "ya.token_url"), f"{base}/yandex/token"),
            (t(lang, "ya.refresh_url"), f"{base}/yandex/token"),
        ]
        values = cat(h("div", h("div", k, h("span", v, class_="sub"), class_="k"), class_="row") for k, v in rows)
        if st["linked"]:
            since = time.strftime("%d.%m.%Y %H:%M", time.localtime(st["linked_since"])) if st["linked_since"] else ""
            state = t(lang, "ya.linked_since", since=since) if since else t(lang, "ya.linked")
        else:
            state = t(lang, "ya.not_linked")
        status = h(
            "div",
            h(
                "div",
                state,
                last,
                class_="k",
            ),
            class_="row",
        )
        unlink = (
            h(
                "div",
                post_button("/yandex/unlink", {}, t(lang, "ya.unlink"), t(lang, "ya.unlink_q"), csrf, danger=True),
                class_="actions",
            )
            if st["linked"]
            else ""
        )
        keep = t(lang, "ya.keep")
        form = h(
            "form",
            h("input", type="hidden", name="csrf", value=csrf),
            h(
                "div",
                h("div", t(lang, "ya.secret"), h("span", t(lang, "ya.secret_hint"), class_="sub"), class_="k"),
                h(
                    "input",
                    type="password",
                    name="client_secret",
                    value="",
                    autocomplete="new-password",
                    placeholder=keep if st["has_secret"] else None,
                ),
                class_="row field",
            ),
            h(
                "div",
                h("div", t(lang, "ya.skill_id"), h("span", t(lang, "ya.skill_id_hint"), class_="sub"), class_="k"),
                h("input", type="text", name="skill_id", value=st["skill_id"], **HOST_INPUT),
                class_="row field",
            ),
            h(
                "div",
                h(
                    "div",
                    t(lang, "ya.skill_token"),
                    h("span", th(lang, "ya.skill_token_hint", url=YANDEX_TOKEN_URL), class_="sub"),
                    class_="k",
                ),
                h(
                    "input",
                    type="password",
                    name="skill_token",
                    value="",
                    autocomplete="new-password",
                    placeholder=keep if st["has_token"] else None,
                ),
                class_="row field",
            ),
            h("div", h("button", t(lang, "cfgpage.save"), type="submit"), class_="actions"),
            method="POST",
            action="/yandex/save",
        )

        def text_row(key):
            return h("div", h("div", t(lang, key), class_="k"), class_="row")

        sections = cat(
            banner("ok", t(lang, "ya.saved")) if saved else "",
            h("section", h("h2", t(lang, "ya.title")), text_row("ya.intro"), status, unlink),
            h("section", h("h2", t(lang, "ya.skill_section")), text_row("ya.skill_intro"), values),
            h("section", h("h2", t(lang, "ya.keys_section")), form),
            h("section", h("h2", t(lang, "ya.next_section")), text_row("ya.next")),
        )
        return self.settings_page(lang, t(lang, "ya.title"), settings_url("general"), sections=sections)

    def mqtt_link_section(self, lang):
        """Show the broker status and a link to settings."""
        cfg = self.broker.settings() if self.broker is not None else None
        state = t(lang, "mqtt.on", host=cfg["host"], port=cfg["port"]) if cfg and cfg["enabled"] else t(lang, "mqtt.off")
        return h(
            "section",
            h("h2", t(lang, "mqtt.title")),
            h("div", h("div", t(lang, "mqtt.short"), h("span", state, class_="sub"), class_="k"), class_="row"),
            h("div", h("a", t(lang, "mqtt.open"), href="/mqtt"), class_="actions"),
        )

    def render_mqtt_page(self, lang, csrf, saved=False, values=None, errors=None):
        """Render the broker settings and any submitted values except the password."""
        cfg = self.broker.form_values()
        if values:
            cfg.update(values)
        errors = errors or {}

        def field(name, label, control, hint=None):
            err = errors.get(name)
            return h(
                "div",
                h("div", label, h("span", hint, class_="sub") if hint else "", class_="k"),
                control,
                h("div", err.text(lang), class_="msg") if err else "",
                class_="row field err" if err else "row field",
            )

        def text(name, value, **kw):
            return h("input", type="text", name=name, value=value, **{**HOST_INPUT, **kw})

        form = h(
            "form",
            h("input", type="hidden", name="csrf", value=csrf),
            switch_row(t(lang, "mqtt.enabled"), "enabled", "yes", cfg["enabled"]),
            field("host", t(lang, "mqtt.host"), text("host", cfg["host"], maxlength=253), t(lang, "mqtt.host_hint")),
            field(
                "port",
                t(lang, "mqtt.port"),
                text("port", cfg["port"], inputmode="numeric", maxlength=5),
                t(lang, "mqtt.port_hint"),
            ),
            switch_row(t(lang, "mqtt.tls"), "tls", "yes", cfg["tls"]),
            h("div", t(lang, "mqtt.tls_hint"), class_="tip"),
            field(
                "username",
                t(lang, "mqtt.username"),
                text("username", cfg["username"], maxlength=mqtt.MAX_LOGIN),
                t(lang, "mqtt.username_hint"),
            ),
            field(
                "password",
                t(lang, "mqtt.password"),
                h(
                    "input",
                    type="password",
                    name="password",
                    value="",
                    autocomplete="new-password",
                    maxlength=mqtt.MAX_LOGIN,
                    placeholder=t(lang, "mqtt.keep") if cfg["has_password"] else None,
                ),
            ),
            field(
                "prefix",
                t(lang, "mqtt.prefix"),
                text("prefix", cfg["prefix"], maxlength=mqtt.MAX_PREFIX),
                t(lang, "mqtt.prefix_hint"),
            ),
            field("device", t(lang, "mqtt.device"), text("device", cfg["device"], maxlength=32), t(lang, "mqtt.device_hint")),
            switch_row(t(lang, "mqtt.discovery"), "discovery", "yes", cfg["discovery"]),
            h("div", t(lang, "mqtt.discovery_hint"), class_="tip"),
            h("div", h("button", t(lang, "cfgpage.save"), type="submit"), class_="actions"),
            method="POST",
            action="/mqtt/save",
        )
        sections = cat(
            banner("ok", t(lang, "mqtt.saved")) if saved else "",
            banner("bad", t(lang, "mqtt.invalid")) if errors else "",
            h("section", h("h2", t(lang, "mqtt.title")), h("div", t(lang, "mqtt.intro"), class_="tip"), form),
        )
        return self.settings_page(lang, t(lang, "mqtt.title"), settings_url("general"), sections=sections)

    def render_yandex_auth(self, lang, params, error=""):
        """Render the account linking form for the local administrator."""
        hidden = cat(
            h("input", type="hidden", name=k, value=params.get(k, ""))
            for k in ("client_id", "redirect_uri", "state", "response_type")
        )
        sections = cat(
            banner("bad", error) if error else "",
            h(
                "section",
                h("h2", t(lang, "ya.auth_title")),
                h(
                    "form",
                    hidden,
                    h("div", h("div", t(lang, "ya.auth_text"), class_="k"), class_="row"),
                    h(
                        "div",
                        h("div", t(lang, "login.user"), class_="k"),
                        h("input", type="text", name="username", value="admin", autocomplete="username", autocapitalize="off"),
                        class_="row field",
                    ),
                    h(
                        "div",
                        h("div", t(lang, "login.password"), class_="k"),
                        h("input", type="password", name="password", value="", autocomplete="current-password"),
                        class_="row field",
                    ),
                    h("div", h("button", t(lang, "ya.allow"), type="submit"), class_="actions"),
                    method="POST",
                    action="/yandex/auth",
                ),
            ),
        )
        return self.settings_page(lang, t(lang, "ya.auth_title"), sections=sections)

    def yandex_open(self, request):
        """Require a configured Yandex skill and a request on the paired cloud tunnel."""
        if self.skill is not None and request.on_tunnel and self.yandex_cloud_url() and self.skill.configured():
            return True
        request.send_error(404)
        return False

    def yandex_get(self, request, path, query):
        if path == "/yandex/v1.0/user/devices":
            self.yandex_api(request, "devices")
            return
        if not self.yandex_open(request):
            return
        if path.rstrip("/") == "/yandex/v1.0":
            request.send_response(200)
            request.send_header("Content-Length", "0")
            request.end_headers()
        elif path == "/yandex/auth":
            params = {k: v[0] for k, v in parse_qs(query).items()}
            if params.get("client_id") != yandex.CLIENT_ID or not self.skill.valid_redirect(params.get("redirect_uri")):
                request.send_error(400)
                return
            request.send_html(self.render_yandex_auth(request.lang, params))
        else:
            request.send_error(404)

    def yandex_failed(self, request):
        if self.yandex_register_failed():
            self.log(
                f"yandex: {YANDEX_MAX_FAILURES} failed sign-ins in {YANDEX_FAILURE_WINDOW // 60} min, "
                f"the skill addresses answer 429 until the window passes (last from {request.client_desc()})"
            )

    def yandex_auth(self, request):
        """Authenticate the local administrator before returning an authorization code to Yandex."""
        if not self.yandex_open(request):
            return
        form = {k: v[0] for k, v in (request.read_form(8192) or {}).items()}
        if form.get("client_id") != yandex.CLIENT_ID or not self.skill.valid_redirect(form.get("redirect_uri")):
            request.send_error(400)
            return
        lang, ip = request.lang, request.client_ip()
        if self.is_locked_out(ip) or self.yandex_locked_out():
            request.send_html(self.render_yandex_auth(lang, form, t(lang, "login.locked")), status=429)
            return
        user = zorcam_users.authenticate(form.get("username", "").strip(), form.get("password", ""))
        if not user or user["role"] != "admin":
            self.register_failed(ip)
            self.yandex_failed(request)
            request.send_html(self.render_yandex_auth(lang, form, t(lang, "ya.auth_wrong")), status=401)
            return
        name = user["name"]
        code = self.skill.issue_code(form["redirect_uri"], name)
        self.log(f"yandex: account linking allowed by {name} from {request.client_desc()}")
        uri = form["redirect_uri"]
        request.redirect(uri + ("&" if "?" in uri else "?") + urlencode({"code": code, "state": form.get("state", "")}))

    def yandex_token(self, request):
        if not self.yandex_open(request):
            return
        ip = request.client_ip()  # The tunnel supplies the client IP.
        if self.is_locked_out(ip) or self.yandex_locked_out():  # Throttle guessing the client secret.
            request.send_json({"error": "slow_down"}, 429)
            return
        status, body = self.skill.token(request.read_form(8192) or {}, request.headers.get("Authorization", ""))
        if status == 401:
            self.register_failed(ip)
            self.yandex_failed(request)
        if status != 200:
            self.log(f"yandex: token request refused ({body['error']}) from {request.client_desc()}")
        request.send_json(body, status)

    def yandex_api(self, request, action):
        """Require an access token issued to the skill before handling device requests."""
        if not self.yandex_open(request):
            return
        if not self.skill.check_access(request.headers.get("Authorization", "")):
            request.send_error(401)
            return
        reply = {"request_id": request.headers.get("X-Request-Id", "")}
        if self.debug():
            self.log(f"yandex: {action} (request {reply['request_id']})")
        cams = self.cameras()
        if action == "devices":
            reply["payload"] = self.skill.devices(cams, self.version)
        elif action == "query":
            ids = [str(d.get("id", "")) for d in (request.read_json(65536) or {}).get("devices", []) if isinstance(d, dict)]
            reply["payload"] = self.skill.query(cams, ids)
        elif action == "action":  # The motion sensor accepts no actions.
            devices = (request.read_json(65536) or {}).get("payload", {}).get("devices", [])
            reply["payload"] = {
                "devices": [
                    {"id": str(d.get("id", "")), "action_result": {"status": "ERROR", "error_code": "INVALID_ACTION"}}
                    for d in devices
                    if isinstance(d, dict)
                ]
            }
        else:
            self.skill.unlink()
            self.log("yandex: unlinked in Yandex")
        request.send_json(reply)

    def yandex_save(self, request):
        form = request.admin_form(8192)
        if form is None:
            return
        if self.skill is None:
            request.send_error(503)
            return
        if not self.yandex_cloud_url():  # The skill requires a paired device URL.
            request.redirect("/yandex")
            return
        field = {k: v[0] for k, v in form.items()}
        self.skill.save_settings(field.get("skill_id", ""), field.get("client_secret", ""), field.get("skill_token", ""))
        self.log(f"yandex: settings saved by {request.user} from {request.client_desc()}")
        request.redirect("/yandex?saved=1")

    def mqtt_save(self, request):
        form = request.admin_form(8192)
        if form is None:
            return
        if self.broker is None:
            request.send_error(503)
            return
        fields = {k: v[0] for k, v in form.items()}
        with self.broker.lock:
            current = dict(self.broker.cfg)
        cfg, errors = mqtt.validate(fields, current)
        if errors:  # Keep the non-secret fields for correction.
            values = {k: fields.get(k, "") for k in ("host", "port", "username", "prefix", "device")}
            values.update(enabled="enabled" in fields, tls="tls" in fields, discovery="discovery" in fields)
            request.send_html(self.render_mqtt_page(request.lang, request.form_csrf(), values=values, errors=errors), status=400)
            return
        self.broker.save(cfg)
        self.log(
            f"mqtt: settings saved by {request.user} from {request.client_desc()} "
            f"({'on, ' + cfg['host'] + ':' + str(cfg['port']) if cfg['enabled'] else 'off'})"
        )
        request.redirect("/mqtt?saved=1")

    def yandex_admin_unlink(self, request):
        form = request.admin_form(4096)
        if form is None:
            return
        if self.skill is not None:
            self.skill.unlink()
            self.log(f"yandex: unlinked by {request.user} from {request.client_desc()}")
        request.redirect("/yandex")
