"""Camera setup, settings pages and ONVIF discovery for authenticated administrators."""

import re
import secrets
import shutil
import threading
import time
from urllib.parse import parse_qs, quote, unquote, urlparse

import onvif
import zorcam_config
import zorcam_i18n as i18n
import zorcam_users
from gallery_forms import HOST_INPUT, LIVE_URL, banner, post_button, settings_url, th
from zorcam_html import cat, h, trusted
from zorcam_i18n import Msg, t

CAMERA_FORM_KEYS = [k for k, *_ in zorcam_config.CAMERA_FIELDS]
CAMERA_SWITCHES = [k for k, _d, typ, _desc in zorcam_config.CAMERA_FIELDS if typ is bool]
CAMERA_DEFAULTS = {k: d for k, d, *_ in zorcam_config.CAMERA_FIELDS}
# Dependent inputs are active only when their switch is on.
CAMERA_NEEDS = {
    "clip_seconds": "save_videos",
    "videos_days": "save_videos",
    "frames_interval": "save_frames",
    "frames_days": "save_frames",
}

ONVIF_PASSWORD_TTL = 1800
ONVIF_SCAN_SECONDS = 3
ONVIF_SUBNET_COOKIE = "zorcam_onvif_subnet"
ONVIF_SUBNET_EXAMPLE = "192.168.1.0"


def camera_address_hosts(cam):
    """Return normalized hosts from the camera stream and ONVIF addresses."""
    hosts = set()
    for key in ("rtsp_url", "rtsp_sub_url", "onvif_url"):
        if cam.get(key):
            try:
                hosts.add((urlparse(cam[key]).hostname or "").lower())
            except ValueError:
                hosts.add(cam[key])  # An invalid address must differ from a valid one.
    return hosts


def camera_host(cam):
    """Show only the RTSP host in the camera list."""
    return urlparse(cam["rtsp_url"]).hostname or cam["rtsp_url"]


def camera_frame_html(lang, cam_id, small=False):
    """Render the recent frame if present. The browser hides a broken image."""
    return h(
        "div",
        h("span", t(lang, "cams.no_frame"), class_="camframe-none"),
        h("img", src=f"/camera-frame/{quote(cam_id, safe='')}", alt="", loading="lazy", class_="camframe-img"),
        class_="camframe small" if small else "camframe",
    )


class CameraAdmin:
    POST_ROUTES = {
        "/camera/save": "camera_save",
        "/camera/enable": "camera_enable",
        "/camera/zones": "camera_zones",
        "/camera/delete": "camera_delete",
        "/onvif": "onvif_camera",
    }

    def __init__(self, *, cameras, camera, camera_working, ptz_forget, forget_shares, recording_dirs, settings_page, log):
        self.cameras = cameras
        self.camera = camera
        self.camera_working = camera_working
        self.ptz_forget = ptz_forget
        self.forget_shares = forget_shares
        self.recording_dirs = recording_dirs
        self.settings_page = settings_page
        self.log = log
        self._onvif_passwords = {}
        self._onvif_lock = threading.Lock()

    def handle_get(self, request, path, query):
        # The main handler authenticates the request before dispatching these admin pages.
        if path not in ("/onvif", "/setup/cameras") and not path.startswith("/camera/"):
            return False
        if not request.require_role("admin"):
            return True

        if path == "/setup/cameras":
            request.send_html(self.render_setup_cameras(request.lang))
        elif path == "/onvif":
            self.discover(request, query)
        elif path.endswith("/zones"):
            camera = self.camera(unquote(path[len("/camera/") : -len("/zones")]))
            if camera is None:
                request.send_error(404)
            else:
                request.send_html(self.render_zones_page(request.lang, request.form_csrf(), camera))
        else:
            cam_id = unquote(path[len("/camera/") :])
            if cam_id == "new":
                setup = parse_qs(query).get("setup") == ["1"]
                request.send_html(self.render_camera_form(request.lang, request.form_csrf(), setup=setup))
            elif (camera := self.camera(cam_id)) is not None:
                request.send_html(self.render_camera_form(request.lang, request.form_csrf(), camera))
            else:
                request.send_error(404)
        return True

    def handle_post(self, request, path):
        method = self.POST_ROUTES.get(path)
        if method is None:
            return False
        getattr(self, method)(request)
        return True

    def discover(self, request, query):
        fields = parse_qs(query, keep_blank_values=True)
        setup = fields.get("setup") == ["1"]
        # An empty subnet keeps the scan on the local network.
        subnet = (
            fields["subnet"][0].strip().replace(",", ".") if "subnet" in fields else request.cookie(ONVIF_SUBNET_COOKIE) or ""
        )
        cookies = []
        if "subnet" in fields:
            cookies.append(f"{ONVIF_SUBNET_COOKIE}={quote(subnet)}; Path=/onvif; SameSite=Lax; Max-Age=31536000")
        error = None
        try:
            devices = onvif.discover(ONVIF_SCAN_SECONDS, subnet)
        except ValueError:
            error, devices = t(request.lang, "onvif.subnet_bad", subnet=subnet), onvif.discover(ONVIF_SCAN_SECONDS)
        request.send_html(
            self.render_onvif_page(request.lang, request.form_csrf(), devices, setup, subnet=subnet, error=error), cookies=cookies
        )

    def onvif_keep_password(self, password):
        """Keep the supplied password on the Pi until the camera form is submitted."""
        now = time.time()
        token = secrets.token_urlsafe(18)
        with self._onvif_lock:
            self._onvif_passwords = {key: pair for key, pair in self._onvif_passwords.items() if pair[1] >= now}
            self._onvif_passwords[token] = (password, now + ONVIF_PASSWORD_TTL)
        return token

    def onvif_password(self, token):
        with self._onvif_lock:
            password, until = self._onvif_passwords.get(token, ("", 0))
            return password if until >= time.time() else ""

    def cameras_section(self, lang, csrf=""):
        """Render the camera list, enable switch and edit links."""
        rows = []
        for cam in self.cameras():
            on = cam.get("enabled", True)
            off = "" if on else cat(" · ", h("span", t(lang, "cams.off"), class_="off"))
            state = self.camera_working(cam["id"]) if on else None
            if state is not None:
                off = cat(
                    " · ", h("span", t(lang, "cams.working" if state else "cams.broken"), class_="working" if state else "broken")
                )
            label = f"{t(lang, 'cam.label.enabled')}: {cam['name']}"
            switch = h(
                "form",
                h("input", type="hidden", name="csrf", value=csrf),
                h("input", type="hidden", name="id", value=cam["id"]),
                h("input", type="hidden", name="enabled", value="no"),
                h(
                    "input",
                    type="checkbox",
                    class_="switch",
                    name="enabled",
                    value="yes",
                    checked=on,
                    aria_label=label,
                    title=label,
                    onchange="this.form.submit()",
                ),
                method="POST",
                action="/camera/enable",
            )
            rows.append(
                h(
                    "div",
                    camera_frame_html(lang, cam["id"], small=True),
                    h(
                        "a",
                        cam["name"],
                        h("span", camera_host(cam), off, class_="sub"),
                        class_="k" if on else "k dim",
                        href=f"/camera/{cam['id']}",
                        title=t(lang, "cams.edit"),
                    ),
                    h(
                        "div",
                        switch,
                        h("a", trusted("&#8250;"), class_="chev", href=f"/camera/{cam['id']}", aria_hidden="true", tabindex="-1"),
                        class_="v cam-actions",
                    ),
                    class_="row",
                )
            )
        if not rows:
            rows = h("div", h("div", t(lang, "cams.none"), class_="k"), class_="row")
        return h(
            "section",
            h("h2", t(lang, "cams.section")),
            rows,
            h("a", t(lang, "cams.add"), class_="row action", href="/camera/new"),
        )

    def camera_hosts(
        self,
    ):
        """Return hosts of main and supplemental streams of configured cameras."""
        return {urlparse(c.get(k) or "").hostname for c in self.cameras() for k in ("rtsp_url", "rtsp_sub_url")} - {None}

    def suggest_camera_id(self, host):
        """Suggest an unused camera ID based on its address."""
        taken = {c["id"] for c in self.cameras()}
        base = "cam" + re.sub(r"[^0-9A-Za-z]", "", host.rsplit(".", 1)[-1] or host)[:20]
        return next(i for i in [base] + [f"{base}-{n}" for n in range(2, 100)] if i not in taken)

    def render_onvif_page(self, lang, csrf, devices, setup=False, subnet="", error=None):
        """Show discovered cameras, configured hosts and the additional subnet form."""
        hosts = self.camera_hosts()
        sections = []
        for dev in devices:
            title = dev["name"] or dev["hardware"] or dev["host"]
            detail = " · ".join(x for x in (dev["host"], dev["hardware"] if dev["hardware"] != title else "") if x)
            added = dev["host"] in hosts
            tag = h("span", t(lang, "onvif.added"), class_="tag") if added else ""
            add_label = t(lang, "onvif.add_again" if added else "onvif.add")
            sections.append(
                h(
                    "section",
                    h("h2", title, tag),
                    h(
                        "form",
                        h("input", type="hidden", name="csrf", value=csrf),
                        h("input", type="hidden", name="xaddr", value=dev["xaddr"]),
                        h("input", type="hidden", name="name", value=dev["name"]),
                        h("input", type="hidden", name="setup", value="1" if setup else ""),
                        h("div", h("div", detail, class_="k"), class_="row field"),
                        h(
                            "div",
                            h("div", t(lang, "cam.label.rtsp_user"), class_="k"),
                            h("input", type="text", name="rtsp_user", value="admin", autocomplete="off", autocapitalize="off"),
                            class_="row field",
                        ),
                        h(
                            "div",
                            h("div", t(lang, "cam.password"), class_="k"),
                            h("input", type="password", name="password", value="", autocomplete="new-password"),
                            class_="row field",
                        ),
                        h("div", h("button", add_label, type="submit", data_busy=t(lang, "onvif.reading")), class_="actions"),
                        method="POST",
                        action="/onvif",
                    ),
                    class_="added" if added else None,
                )
            )
        intro = cat(
            banner("bad", error) if error else "",
            banner("ok" if devices else "bad", t(lang, "onvif.intro" if devices else "onvif.none")),
        )
        q = "?setup=1" if setup else ""
        # The operator can also scan a subnet routed from the Pi.
        actions = cat(
            h(
                "form",
                h(
                    "section",
                    h("h2", t(lang, "onvif.subnet")),
                    h("input", type="hidden", name="setup", value="1" if setup else ""),
                    h(
                        "div",
                        h(
                            "div",
                            t(lang, "onvif.subnet_label"),
                            h("span", t(lang, "onvif.subnet_hint"), class_="sub"),
                            class_="k",
                        ),
                        # the decimal keypad of an iPhone in Russian has a comma instead of a dot: the URL keypad has the dot
                        h(
                            "input",
                            type="text",
                            name="subnet",
                            value=subnet,
                            placeholder=ONVIF_SUBNET_EXAMPLE,
                            **HOST_INPUT,
                            oninput="this.value = this.value.replace(/,/g, '.')",
                        ),
                        class_="row field",
                    ),
                    h(
                        "div",
                        h("button", t(lang, "onvif.again"), type="submit", data_busy=t(lang, "onvif.searching")),
                        class_="actions",
                    ),
                ),
                method="GET",
                action="/onvif",
            ),
            h("div", h("a", t(lang, "onvif.manual"), href=f"/camera/new{q}"), class_="choice"),
        )
        back = "/setup/cameras" if setup else "/camera/new"
        return self.settings_page(lang, t(lang, "onvif.title"), back, "", "", cat(intro, sections, actions))

    def render_camera_form(
        self, lang, csrf, cam=None, form=None, errors=None, problem=None, setup=False, notices=(), onvif_token=""
    ):
        """Render camera settings, preserving validation details without returning passwords."""
        errors = errors or {}
        values = form or (
            {k: zorcam_config.format_value(cam[k]) for k in CAMERA_FORM_KEYS}
            if cam
            else {k: zorcam_config.format_value(d) for k, d, *_ in zorcam_config.CAMERA_FIELDS}
        )
        parts = []
        if errors:
            parts.append(banner("bad", t(lang, "cfgpage.errors", n=len(errors))))
        if problem:
            parts.append(banner("bad", t(lang, "cam.probe_failed", error=problem)))
        parts.extend(banner(cls, text) for cls, text in notices)
        if cam and not setup:
            parts.append(camera_frame_html(lang, cam["id"]))
        # Start with help and discovery, then offer the collapsed manual form.
        blank = not cam and not onvif_token and not form
        parts.append(
            h("details", h("summary", t(lang, "cam.tips_title")), h("div", th(lang, "cam.tips"), class_="tip"), class_="tips")
        )
        if blank:
            parts.append(
                h(
                    "div",
                    h(
                        "a",
                        t(lang, "onvif.find"),
                        href="/onvif?setup=1" if setup else "/onvif",
                        data_busy=t(lang, "onvif.searching"),
                    ),
                    class_="choice",
                )
            )
        fields = []
        for key, _default, typ, _desc in zorcam_config.CAMERA_FIELDS:
            value = values.get(key, "")
            hint = h("span", t(lang, "cam.hint." + key), class_="sub") if "cam.hint." + key in i18n.STRINGS else ""
            if typ is bool:
                on = value.lower() in ("yes", "true", "on", "1")
                # A hidden "no" distinguishes an unchecked switch from a missing field.
                hidden = h("input", type="hidden", name=key, value="no") if key == "enabled" else ""
                fields.append(
                    h(
                        "div",
                        h(
                            "label",
                            h("span", t(lang, "cam.label." + key), hint),
                            hidden,
                            h("input", type="checkbox", class_="switch", name=key, value="yes", checked=on),
                            class_="switch-row",
                        ),
                        class_="row field",
                    )
                )
                continue
            if key == "id" and cam:  # The recording directories keep the original ID.
                fields.append(
                    h("div", h("div", t(lang, "cam.label.id"), hint, class_="k"), h("div", cam["id"], class_="v"), class_="row")
                )
                continue
            err = errors.get(key)
            needs = CAMERA_NEEDS.get(key)
            off = bool(needs) and values.get(needs, "").lower() not in ("yes", "true", "on", "1")
            placeholder = {
                "rtsp_url": "rtsp://192.168.1.50:554/live/0/MAIN",
                "rtsp_sub_url": "rtsp://192.168.1.50:554/live/0/SUB",
            }.get(key)
            fields.append(
                h(
                    "div",
                    h("div", t(lang, "cam.label." + key), hint, class_="k"),
                    h(
                        "input",
                        type="text",
                        name=key,
                        value=value,
                        placeholder=placeholder,
                        inputmode="decimal" if typ is float else "numeric" if typ is int else None,
                        data_needs=needs,
                        disabled=off,
                        autocomplete="off",
                    ),
                    h("div", err.text(lang), class_="msg") if err else "",
                    class_="row field" + (" err" if err else "") + (" off" if off else ""),
                )
            )
            if key == "rtsp_user":
                has = bool(cam and zorcam_config.camera_password(cam["id"]))
                placeholder = t(
                    lang, "onvif.password_kept" if onvif_token else "cfgpage.password_placeholder" if has else "cam.password_none"
                )
                err = errors.get("password")
                fields.append(
                    h(
                        "div",
                        h("div", t(lang, "cam.password"), class_="k"),
                        h(
                            "input",
                            type="password",
                            name="password",
                            value="",
                            placeholder=placeholder,
                            autocomplete="new-password",
                        ),
                        h("div", err.text(lang), class_="msg") if err else "",
                        class_="row field" + (" err" if err else ""),
                    )
                )
        if problem:
            fields.append(
                h(
                    "div",
                    h("label", h("input", type="checkbox", name="force", value="1"), t(lang, "cam.force"), class_="check"),
                    class_="row field",
                )
            )
        form_html = h(
            "form",
            h("input", type="hidden", name="csrf", value=csrf),
            h("input", type="hidden", name="edit", value=cam["id"] if cam else ""),
            h("input", type="hidden", name="setup", value="1" if setup else ""),
            h("input", type="hidden", name="onvif", value=onvif_token),
            h("section", h("h2", t(lang, "cam.section")), fields),
            h(
                "div",
                h("a", t(lang, "cfgpage.cancel"), href="/setup/cameras" if setup else settings_url("cameras")),
                h("button", t(lang, "cfgpage.save"), type="submit"),
                class_="actions",
            ),
            method="POST",
            action="/camera/save",
        )
        parts.append(h("details", h("summary", t(lang, "cam.manual")), form_html, class_="manual") if blank else form_html)
        if cam and not setup:
            parts.append(
                h(
                    "section",
                    h("a", t(lang, "zones.link"), class_="row action", href=f"/camera/{quote(cam['id'], safe='')}/zones"),
                    h("a", t(lang, "share.link"), class_="row action", href=f"/camera/{quote(cam['id'], safe='')}/shares"),
                )
            )
            parts.append(
                h(
                    "section",
                    h("h2", t(lang, "cam.delete_section")),
                    h("div", t(lang, "cam.delete_note"), class_="tip"),
                    h(
                        "div",
                        post_button(
                            "/camera/delete",
                            {"id": cam["id"], "recordings": ""},
                            t(lang, "cam.delete"),
                            t(lang, "cam.confirm_delete", name=cam["name"]),
                            csrf,
                        ),
                        post_button(
                            "/camera/delete",
                            {"id": cam["id"], "recordings": "1"},
                            t(lang, "cam.delete_all"),
                            t(lang, "cam.confirm_delete_all", name=cam["name"]),
                            csrf,
                        ),
                        class_="rec",
                    ),
                )
            )
        heading = t(lang, "cam.edit_title", name=cam["name"]) if cam else t(lang, "cam.new_title")
        steps = h("p", t(lang, "setup.step", n=3), class_="steps") if setup else ""
        return self.settings_page(lang, heading, "/setup/cameras" if setup else settings_url("cameras"), "", steps, cat(parts))

    def render_zones_page(self, lang, csrf, cam):
        """Render the editable motion zone grid over the recent camera frame."""
        zone = zorcam_config.load_zones().get(cam["id"]) or {
            "mode": "exclude",
            "cells": "0" * (zorcam_config.ZONE_COLS * zorcam_config.ZONE_ROWS),
        }
        modes = [h("option", t(lang, "zones.mode." + m), value=m, selected=m == zone["mode"]) for m in zorcam_config.ZONE_MODES]
        sections = h(
            "form",
            h("input", type="hidden", name="csrf", value=csrf),
            h("input", type="hidden", name="id", value=cam["id"]),
            h("input", type="hidden", name="cells", value=zone["cells"]),
            h(
                "div",
                camera_frame_html(lang, cam["id"]),
                h(
                    "div",
                    class_="zonegrid",
                    data_cols=zorcam_config.ZONE_COLS,
                    data_rows=zorcam_config.ZONE_ROWS,
                    role="group",
                    aria_label=t(lang, "zones.grid"),
                ),
                class_="zones",
            ),
            h("div", t(lang, "zones.all_painted"), class_="banner bad", id="zones-warn", hidden=True),
            h(
                "section",
                h("div", h("div", t(lang, "zones.mode"), class_="k"), h("select", modes, name="mode"), class_="row field"),
                h("div", t(lang, "zones.note"), class_="tip"),
            ),
            h(
                "div",
                h("a", t(lang, "cfgpage.cancel"), href=f"/camera/{quote(cam['id'], safe='')}"),
                h("button", t(lang, "zones.clear"), type="button", class_="secondary", id="zones-clear"),
                h("button", t(lang, "cfgpage.save"), type="submit"),
                class_="actions",
            ),
            method="POST",
            action="/camera/zones",
        )
        return self.settings_page(
            lang,
            t(lang, "zones.title", name=cam["name"]),
            f"/camera/{quote(cam['id'], safe='')}",
            "",
            h("p", t(lang, "zones.intro"), class_="intro"),
            sections,
            extra="zones",
        )

    def render_setup_cameras(self, lang):
        """Render the last step of the initial setup wizard."""
        cams = self.cameras()
        parts = [h("p", t(lang, "setup.step", n=3), class_="steps")]
        if cams:
            rows = cat(
                h(
                    "div",
                    h("div", c["name"], h("span", camera_host(c), class_="sub"), class_="k"),
                    h("div", t(lang, "setup.added"), class_="v ok"),
                    class_="row",
                )
                for c in cams
            )
            parts += [
                h("section", h("h2", t(lang, "cams.section")), rows),
                h("p", t(lang, "setup.more"), class_="intro"),
                h(
                    "div",
                    h("a", t(lang, "setup.add_more"), href="/camera/new?setup=1"),
                    h("a", t(lang, "setup.finish"), class_="primary", href=LIVE_URL),
                    class_="choice",
                ),
            ]
        else:
            parts += [
                h("p", t(lang, "setup.ready"), class_="intro"),
                h(
                    "div",
                    h("a", t(lang, "setup.add_yes"), class_="primary", href="/camera/new?setup=1"),
                    h("a", t(lang, "setup.add_later"), href=LIVE_URL),
                    class_="choice",
                ),
            ]
        return self.settings_page(lang, t(lang, "setup.title"), sections=cat(parts))

    def camera_save(self, request):
        """Validate and probe the camera before saving settings and credentials."""
        form = request.admin_form()
        if form is None:
            return
        lang, csrf = request.lang, form["csrf"][0]
        edit, setup = form.get("edit", [""])[0], form.get("setup", [""])[0] == "1"
        cams = [dict(c) for c in self.cameras()]
        old = next((c for c in cams if c["id"] == edit), None) if edit else None
        if edit and old is None:
            request.send_error(404)
            return
        # Keep existing values for fields that are omitted or disabled in the form.
        raw = {
            k: form[k][0].strip() if k in form else zorcam_config.format_value(old[k] if old else CAMERA_DEFAULTS[k])
            for k in CAMERA_FORM_KEYS
        }
        for key in CAMERA_SWITCHES:  # An unchecked switch is not submitted.
            if key == "enabled" and key not in form:  # The setup form can omit the enabled switch.
                continue
            raw[key] = "yes" if "yes" in form.get(key, []) else "no"
        if old:
            raw["id"] = old["id"]  # Existing recordings refer to the ID.
        token = form.get("onvif", [""])[0]
        cam, errors = zorcam_config.validate_camera(raw, [c["id"] for c in cams if c is not old])
        if errors:
            request.send_html(self.render_camera_form(lang, csrf, old, raw, errors, setup=setup, onvif_token=token), status=400)
            return
        password = form.get("password", [""])[0] or (self.onvif_password(token) if token and not old else "")
        if old and not password:
            password = zorcam_config.camera_password(old["id"])  # An empty field preserves the existing password.
            # Require fresh credentials before using them on a new host.
            if password and cam["rtsp_user"] and not camera_address_hosts(cam) <= camera_address_hosts(old):
                self.log(
                    f"cameras: {old['id']} address changed without a new password, refused for {request.user} "
                    f"from {request.client_desc()}"
                )
                errors = {"password": Msg("cam.password_again")}
                request.send_html(
                    self.render_camera_form(lang, csrf, old, raw, errors, setup=setup, onvif_token=token), status=400
                )
                return
        if not cam["rtsp_user"]:
            password = ""
        # Probe new connections without passing the password to a child process.
        # Skip the probe when a camera is being disabled.
        # An existing camera only needs a probe when connection settings change.
        connection_changed = (
            old is None
            or any(cam[k] != old[k] for k in ("rtsp_url", "rtsp_sub_url", "rtsp_user"))
            or bool(form.get("password", [""])[0])
            or (cam["enabled"] and not old["enabled"])
        )
        skip_probe = form.get("force") == ["1"] or not cam["enabled"] or not connection_changed
        problem = None if skip_probe else zorcam_config.probe_camera(zorcam_config.rtsp_url(cam, password), 5)
        if not problem and cam["rtsp_sub_url"] and not skip_probe:
            sub_problem = zorcam_config.probe_camera(zorcam_config.rtsp_url(cam, password, sub=True), 5)
            problem = t(lang, "cam.probe_sub", error=sub_problem) if sub_problem else None
        if problem:
            request.send_html(
                self.render_camera_form(lang, csrf, old, raw, problem=problem, setup=setup, onvif_token=token), status=400
            )
            return
        with self._onvif_lock:
            self._onvif_passwords.pop(token, None)
        if old:
            cams[cams.index(old)] = cam
        else:
            cams.append(cam)
        zorcam_config.save_cameras(cams)
        zorcam_config.set_camera_password(cam["id"], password)
        self.ptz_forget(cam["id"])
        self.log(f"cameras: {cam['id']} {'changed' if old else 'added'} by {request.user} from {request.client_desc()}")
        request.redirect("/setup/cameras" if setup else settings_url("cameras") + ("" if old else "&added=" + quote(cam["id"])))

    def onvif_camera(self, request):
        """Read stream addresses using ONVIF and prefill the camera form."""
        form = request.admin_form(8192)
        if form is None:
            return
        lang, csrf = request.lang, form["csrf"][0]
        get = lambda key: form.get(key, [""])[0].strip()  # noqa: E731
        xaddr, user, name, setup = get("xaddr"), get("rtsp_user"), get("name"), get("setup") == "1"
        password = form.get("password", [""])[0]
        host = urlparse(xaddr).hostname or ""
        if urlparse(xaddr).scheme not in ("http", "https") or not onvif.local_host(host):
            request.send_error(400)
            return
        values = {k: zorcam_config.format_value(d) for k, d, *_ in zorcam_config.CAMERA_FIELDS}
        values.update(id=self.suggest_camera_id(host), rtsp_user=user, name=name[:40])
        try:
            found = onvif.camera_streams(xaddr, user, password)
        except onvif.OnvifError as e:
            self.log(f"onvif: {host}: {e}")
            values["rtsp_url"] = f"rtsp://{host}:554/"
            request.send_html(
                self.render_camera_form(
                    lang,
                    csrf,
                    form=values,
                    setup=setup,
                    notices=[("bad", t(lang, "onvif.failed", error=t(lang, "onvif.err." + e.key, detail=e.detail)))],
                )
            )
            return
        model = " ".join(x for x in (found["manufacturer"], found["model"]) if x)
        values.update(name=(name or model or host)[:40], rtsp_url=found["main"], rtsp_sub_url=found["sub"])
        values["onvif_url"] = xaddr  # Reuse the discovered address for PTZ.
        size = lambda s: f"{s[0]}×{s[1]}" if s and s[0] else "?"  # noqa: E731
        text = (
            t(lang, "onvif.found", main=size(found["main_size"]), sub=size(found["sub_size"]))
            if found["sub"]
            else t(lang, "onvif.found_one", main=size(found["main_size"]))
        )
        self.log(
            f"onvif: {host} ({model or 'unknown model'}): {2 if found['sub'] else 1} stream(s), "
            f"sign-in {found['auth']}, by {request.user}"
        )
        request.send_html(
            self.render_camera_form(
                lang,
                csrf,
                form=values,
                setup=setup,
                notices=[("ok", text)],
                onvif_token=self.onvif_keep_password(password) if password else "",
            )
        )

    def camera_enable(self, request):
        """Change only the enabled flag. The detector reconnects after saving."""
        form = request.admin_form(4096)
        if form is None:
            return
        cam_id = form.get("id", [""])[0]
        cams = self.cameras()
        cam = next((c for c in cams if c["id"] == cam_id), None)
        if cam is None:
            request.send_error(404)
            return
        on = form.get("enabled", ["no"])[-1] == "yes"  # The final value is "yes" when checked.
        if cam.get("enabled", True) != on:
            cam["enabled"] = on
            zorcam_config.save_cameras(cams)
            self.log(f"cameras: {cam_id} switched {'on' if on else 'off'} by {request.user} from {request.client_desc()}")
        request.redirect(settings_url("cameras"))

    def camera_zones(self, request):
        """Save motion zones independently of the camera settings that restart capture."""
        form = request.admin_form(4096)
        if form is None:
            return
        cam_id, mode, cells = (form.get(k, [""])[0] for k in ("id", "mode", "cells"))
        if self.camera(cam_id) is None:
            request.send_error(404)
            return
        if not zorcam_config.valid_zone(mode, cells):
            request.send_error(400)
            return
        zorcam_config.save_zone(cam_id, mode, cells)
        self.log(
            f"cameras: {cam_id} motion zones "
            + (f"set ({mode}, {cells.count('1')} cells)" if "1" in cells else "cleared")
            + f" by {request.user}"
        )
        request.redirect(f"/camera/{quote(cam_id, safe='')}")

    def camera_delete(self, request):
        """Remove a camera and related permissions, optionally deleting its recordings."""
        form = request.admin_form(4096)
        if form is None:
            return
        cam_id = form.get("id", [""])[0]
        cams = self.cameras()
        if not any(cam["id"] == cam_id for cam in cams):
            request.send_error(404)
            return
        zorcam_config.save_cameras([c for c in cams if c["id"] != cam_id])
        self.ptz_forget(cam_id)
        zorcam_config.set_camera_password(cam_id, "")
        with_recordings = form.get("recordings") == ["1"]
        if with_recordings:
            for path in self.recording_dirs(cam_id):
                shutil.rmtree(path, ignore_errors=True)
        zorcam_users.forget_camera(cam_id)
        self.forget_shares(cam_id)
        zorcam_config.save_zone(cam_id, "exclude", None)
        self.log(f"cameras: {cam_id} deleted by {request.user}" + (" with its recordings" if with_recordings else ""))
        request.redirect(settings_url("cameras"))
