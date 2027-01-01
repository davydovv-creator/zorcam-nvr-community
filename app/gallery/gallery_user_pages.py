"""Render the gallery's local user forms. The HTTP handler owns access checks and writes."""

import zorcam_users
from gallery_forms import banner, post_button, switch_row
from zorcam_html import cat, h
from zorcam_i18n import Msg, t

PASSWORD_URL = "/setup/password"
USER_ROLES = ("viewer", "liveviewer")


def role_select(lang, role):
    return h(
        "div",
        h("div", t(lang, "users.rights"), class_="k"),
        h("select", (h("option", t(lang, "role." + r), value=r, selected=r == role) for r in USER_ROLES), name="role"),
        class_="row field",
    )


def password_rows(lang, placeholder, error=None):
    return h(
        "div",
        h("div", t(lang, "login.password"), class_="k"),
        h("input", type="password", name="password", placeholder=placeholder, autocomplete="new-password"),
        h("input", type="password", name="repeat", placeholder=t(lang, "setup.repeat"), autocomplete="new-password"),
        h("div", error.text(lang), class_="msg") if error else "",
        class_="row field err" if error else "row field",
    )


def password_error(p1, p2, required):
    """Validate the password and confirmation, allowing omission when optional."""
    if not required and not p1 and not p2:
        return None
    if p1 != p2:
        return Msg("setup.mismatch")
    return Msg("setup.short") if len(p1) < 6 else None


class UserPages:
    def __init__(self, *, cameras, settings_page):
        self.cameras = cameras
        self.settings_page = settings_page

    def camera_switches(self, lang, allowed):
        cams = self.cameras()
        if not cams:
            return ""
        return cat(
            h("div", h("div", t(lang, "users.cameras"), class_="k"), class_="row"),
            (switch_row(c["name"], "cam", c["id"], c["id"] in allowed) for c in cams),
        )

    def user_section(self, lang, csrf, name, role, error=None):
        """Render an existing user and offer camera and role controls when editable."""
        who = cat(
            h("input", type="hidden", name="user", value=name),
            h("div", h("div", t(lang, "login.user"), class_="k"), h("div", name, class_="v"), class_="row"),
        )
        password = password_rows(lang, t(lang, "cfgpage.password_placeholder"), error)
        if role == "admin":
            title, rights = (
                t(lang, "setup.user_title.admin"),
                h(
                    "div",
                    h("div", t(lang, "users.rights"), class_="k"),
                    h("div", t(lang, "role.admin"), class_="v"),
                    class_="row",
                ),
            )
            access = delete = ""
        else:
            title, rights = name, role_select(lang, role)
            access = self.camera_switches(lang, zorcam_users.cameras_of(name))
            # Only deletion receives the destructive treatment.
            delete = cat(
                h(
                    "div",
                    post_button(
                        "/users/sessions",
                        {"user": name},
                        t(lang, "users.end_sessions"),
                        t(lang, "users.end_sessions_q", name=name),
                        csrf,
                    ),
                    class_="actions",
                ),
                h(
                    "div",
                    post_button(
                        "/users/delete", {"user": name}, t(lang, "users.delete"), t(lang, "users.confirm_delete", name=name), csrf
                    ),
                    class_="rec",
                ),
            )
        return h(
            "section",
            h("h2", title),
            h(
                "form",
                h("input", type="hidden", name="csrf", value=csrf),
                who,
                rights,
                password,
                access,
                h("div", h("button", t(lang, "cfgpage.save"), type="submit"), class_="actions"),
                method="POST",
                action="/users/save",
            ),
            delete,
        )

    def new_user_section(self, lang, csrf, error=None, raw=None):
        """Render a new viewer form, preserving non-secret fields after validation."""
        raw = raw or {}
        name_err = error if error and error.key in ("users.bad_name", "users.name_taken") else None
        pass_err = error if error and not name_err else None
        # Offer all cameras for a new viewer, preserving the selection after a validation error.
        allowed = set(raw["cam"]) if "cam" in raw else {c["id"] for c in self.cameras()}
        return h(
            "section",
            h("h2", t(lang, "users.new_title")),
            h("div", t(lang, "users.new_tip"), class_="tip"),
            h(
                "form",
                h("input", type="hidden", name="csrf", value=csrf),
                h("input", type="hidden", name="new", value="1"),
                h(
                    "div",
                    h("div", t(lang, "login.user"), class_="k"),
                    h(
                        "input",
                        type="text",
                        name="name",
                        value=raw.get("name", ""),
                        maxlength=zorcam_users.MAX_NAME,
                        autocomplete="off",
                        autocapitalize="none",
                        spellcheck="false",
                    ),
                    h("div", name_err.text(lang), class_="msg") if name_err else "",
                    class_="row field err" if name_err else "row field",
                ),
                role_select(lang, raw.get("role", "viewer")),
                password_rows(lang, "", pass_err),
                self.camera_switches(lang, allowed),
                h("div", h("button", t(lang, "users.add"), type="submit"), class_="actions"),
                method="POST",
                action="/users/save",
            ),
        )

    def users_sections(self, lang, csrf, error=None, raw=None):
        """Render the administrator first, followed by viewers and the create form."""
        key, msg = error or (None, None)
        users = zorcam_users.load()
        names = sorted(users, key=lambda n: (n != zorcam_users.ADMIN, n.lower()))
        parts = [self.user_section(lang, csrf, n, users[n]["role"], msg if key == n else None) for n in names]
        parts.append(self.new_user_section(lang, csrf, msg if key == "new" else None, raw if key == "new" else None))
        if msg and key != "new" and key not in users:  # Attach a stale-user error to the page when its row no longer exists.
            parts.insert(0, banner("bad", msg.text(lang)))
        return parts

    def render_setup_users(self, lang, csrf, error=None):
        """Render initial administrator setup."""
        form = h(
            "form",
            h("input", type="hidden", name="csrf", value=csrf),
            h(
                "section",
                h("h2", t(lang, "setup.user_title.admin")),
                h("div", t(lang, "setup.user_note.admin"), class_="tip"),
                h("div", h("div", t(lang, "login.user"), class_="k"), h("div", zorcam_users.ADMIN, class_="v"), class_="row"),
                password_rows(lang, "", error),
            ),
            h("div", h("button", t(lang, "setup.next"), type="submit"), class_="actions"),
            method="POST",
            action="/setup/users",
        )
        return self.settings_page(
            lang,
            t(lang, "setup.title"),
            sections=cat(
                h("p", t(lang, "setup.step", n=2), class_="steps"), h("p", t(lang, "setup.users_intro"), class_="intro"), form
            ),
        )

    def render_password_change(self, lang, csrf, error=None):
        """Render the installed administrator's initial password change."""
        form = h(
            "form",
            h("input", type="hidden", name="csrf", value=csrf),
            h(
                "section",
                h("h2", t(lang, "setup.user_title.admin")),
                h("div", h("div", t(lang, "login.user"), class_="k"), h("div", zorcam_users.ADMIN, class_="v"), class_="row"),
                password_rows(lang, "", error),
            ),
            h("div", h("button", t(lang, "cfgpage.save"), type="submit"), class_="actions"),
            method="POST",
            action=PASSWORD_URL,
        )
        skip = h(
            "form",
            h("input", type="hidden", name="csrf", value=csrf),
            h("button", t(lang, "pw.skip"), type="submit"),
            method="POST",
            action=PASSWORD_URL + "/skip",
            class_="skip",
        )
        return self.settings_page(
            lang, t(lang, "pw.title"), sections=cat(h("p", t(lang, "pw.intro"), class_="intro"), form, skip)
        )
