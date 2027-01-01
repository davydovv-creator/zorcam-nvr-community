"""Configuration editing and the first step of the initial setup wizard."""

import zorcam_config
import zorcam_i18n as i18n
from gallery_forms import banner, th
from zorcam_html import cat, h
from zorcam_i18n import t

SETUP_MAIN = {("language", "language")}


def choice_label(lang, section, key, value):
    """Use the display name for language choices."""
    if (section, key) == ("language", "language"):
        return t(lang, "cfgpage.lang.auto") if value == "auto" else i18n.LANG_NAMES.get(value, value)
    return str(value)


class Configuration:
    def __init__(self, *, config, settings_page, setup_needed, replace_later, restart_self, log):
        self.config = config
        self.settings_page = settings_page
        self.setup_needed = setup_needed
        self.replace_later = replace_later
        self.restart_self = restart_self
        self.log = log

    def handle_post(self, request, path):
        if path == "/config":
            self.config_save(request)
        elif path == "/setup":
            self.setup_general_save(request)
        else:
            return False
        return True

    def config_fields(self, lang, keys, raw=None, errors=None):
        """Render only the selected settings, grouped in configuration order."""
        errors = errors or {}
        out = {}
        for sec, key, _default, typ, desc, _who in zorcam_config.PARAMS:
            if (sec, key) not in keys:
                continue
            value = raw[(sec, key)] if raw else zorcam_config.format_value(self.config.get(sec, key))
            name = f"{sec}.{key}"
            choices = zorcam_config.CHOICES.get((sec, key))
            if choices:
                control = h(
                    "select",
                    (h("option", choice_label(lang, sec, key, c), value=c, selected=str(c) == value) for c in choices),
                    name=name,
                )
            elif typ is bool:
                yes = value.lower() in ("yes", "true", "on", "1")
                control = h(
                    "select",
                    h("option", t(lang, "yes"), value="yes", selected=yes),
                    h("option", t(lang, "no"), value="no", selected=not yes),
                    name=name,
                )
            else:
                control = h(
                    "input",
                    type="text",
                    name=name,
                    value=value,
                    inputmode="decimal" if typ in (int, float) else None,
                    autocomplete="off",
                )
            err = errors.get((sec, key))
            out[sec] = cat(
                out.get(sec, ""),
                h(
                    "div",
                    h("div", i18n.param_desc(lang, sec, key, desc), class_="k"),
                    control,
                    h("div", err.text(lang), class_="msg") if err else "",
                    class_="row field err" if err else "row field",
                ),
            )
        return out

    def read_config_form(self, form):
        """Validate submitted settings and preserve values for omitted fields."""
        values, errors, raw = {}, {}, {}
        for sec, key, *_ in zorcam_config.PARAMS:
            if f"{sec}.{key}" not in form:  # This form does not edit every setting.
                values[(sec, key)] = self.config.get(sec, key)
                raw[(sec, key)] = zorcam_config.format_value(values[(sec, key)])
                continue
            text = form.get(f"{sec}.{key}", [""])[0].strip()
            raw[(sec, key)] = text
            value, err = zorcam_config.validate(sec, key, text)
            if err:
                errors[(sec, key)] = err
            else:
                values[(sec, key)] = value
        return values, errors, raw

    def render_config_page(self, csrf, lang, raw=None, errors=None, message=None):
        """Render the administrator configuration form and its validation errors."""
        errors = errors or {}
        parts = []
        if message:
            parts.append(banner(*message))
        if errors:
            parts.append(banner("bad", t(lang, "cfgpage.errors", n=len(errors))))
        fields = self.config_fields(lang, {(s, k) for s, k, *_ in zorcam_config.PARAMS}, raw, errors)
        parts.append(
            h(
                "form",
                h("input", type="hidden", name="csrf", value=csrf),
                (h("section", h("h2", t(lang, "section." + sec)), body) for sec, body in fields.items()),
                h(
                    "div",
                    h("a", t(lang, "cfgpage.cancel"), href="/settings"),
                    h("button", t(lang, "cfgpage.save"), type="submit"),
                    class_="actions",
                ),
                method="POST",
                action="/config",
            )
        )
        intro = h("p", th(lang, "cfgpage.intro"), class_="intro")
        return self.settings_page(lang, t(lang, "cfgpage.title"), "/settings", h("span", "admin", class_="ro"), intro, cat(parts))

    def render_setup_general(self, lang, csrf, raw=None, errors=None):
        """Show the language selection with other setup settings in a collapsible section."""
        errors = errors or {}
        parts = [h("p", t(lang, "setup.step", n=1), class_="steps"), h("p", t(lang, "setup.intro"), class_="intro")]
        if errors:
            parts.append(banner("bad", t(lang, "cfgpage.errors", n=len(errors))))
        current = raw[("language", "language")] if raw else zorcam_config.format_value(self.config.get("language", "language"))
        main = h(
            "div",
            h("div", t(lang, "setup.lang_label"), class_="k"),
            h(
                "select",
                (
                    h("option", choice_label(lang, "language", "language", c), value=c, selected=c == current)
                    for c in zorcam_config.CHOICES[("language", "language")]
                ),
                name="language.language",
            ),
            class_="row field",
        )
        rest = self.config_fields(lang, {(s, k) for s, k, *_ in zorcam_config.PARAMS} - SETUP_MAIN, raw, errors)
        other = cat(h("section", h("h2", t(lang, "section." + sec)), body) for sec, body in rest.items())
        parts.append(
            h(
                "form",
                h("input", type="hidden", name="csrf", value=csrf),
                h("section", h("h2", t(lang, "setup.general")), main),
                h("details", h("summary", t(lang, "setup.other")), other, open=any(key not in SETUP_MAIN for key in errors)),
                h("div", h("button", t(lang, "setup.next"), type="submit"), class_="actions"),
                method="POST",
                action="/setup",
            )
        )
        return self.settings_page(lang, t(lang, "setup.title"), sections=cat(parts))

    def config_save(self, request):
        form = request.admin_form()
        if form is None:
            return
        values, errors, raw = self.read_config_form(form)
        if errors:
            request.send_html(self.render_config_page(request.form_csrf(), request.lang, raw, errors), status=400)
            return
        if values == self.config.values:
            request.send_html(
                self.render_config_page(request.form_csrf(), request.lang, message=("ok", t(request.lang, "cfgpage.no_changes")))
            )
            return
        zorcam_config.save_config(values)
        self.log(f"config: saved by {request.user} from {request.client_desc()}")
        lang = request.lang
        request.send_html(
            self.settings_page(
                lang,
                t(lang, "cfgpage.saved_title"),
                "/settings",
                intro=self.replace_later("/settings", 8),
                sections=banner("ok", t(lang, "cfgpage.saved")),
            )
        )
        self.restart_self("settings saved on /config")

    def setup_general_save(self, request):
        """Save the first setup step and restart the gallery only when settings change."""
        if not self.setup_needed():
            request.redirect("/login")
            return
        if not request.setup_allowed():
            return
        form = request.setup_form()
        if form is None:
            return
        values, errors, raw = self.read_config_form(form)
        if errors:
            request.send_html(self.render_setup_general(request.lang, form["csrf"][0], raw, errors), status=400)
            return
        if values == self.config.values:
            request.redirect("/setup/users")
            return
        zorcam_config.save_config(values)
        self.log(f"setup: general settings saved from {request.client_desc()}")
        lang = request.lang
        request.send_html(
            self.settings_page(
                lang,
                t(lang, "setup.title"),
                intro=self.replace_later("/setup/users", 6),
                sections=banner("ok", t(lang, "setup.saved")),
            )
        )
        self.restart_self("settings saved in the setup wizard")
