"""Shared HTML controls for the gallery's administration pages."""

import json

import zorcam_i18n as i18n
from zorcam_i18n import t
from zorcam_html import esc, h, trusted

# Use a keyboard with a dot on phones and suspend automatic text correction for addresses.
LIVE_URL = "/?tab=live"
HOST_INPUT = {"inputmode": "url", "autocapitalize": "off", "autocorrect": "off", "spellcheck": "false", "autocomplete": "off"}


def banner(cls, text):
    return h("div", text, class_=f"banner {cls}")


def th(lang, key, **kw):
    """Render trusted translated markup with escaped values."""
    return trusted(t(lang, key, **{k: esc(i18n.render(v, lang)) for k, v in kw.items()}))


def post_button(action, fields, label, question, csrf, danger=False):
    """Render a POST form with a confirmation and an optional destructive style."""
    return h(
        "form",
        h("input", type="hidden", name="csrf", value=csrf),
        (h("input", type="hidden", name=k, value=v) for k, v in fields.items()),
        h("button", label, type="submit", class_="danger" if danger else None),
        method="POST",
        action=action,
        onsubmit=f"return confirm({json.dumps(question, ensure_ascii=False)})",
    )


def switch_row(label, name, value, on):
    return h(
        "div",
        h(
            "label",
            h("span", label),
            h("input", type="checkbox", class_="switch", name=name, value=value, checked=on),
            class_="switch-row",
        ),
        class_="row field",
    )


def settings_url(tab):
    return f"/settings?tab={tab}"
