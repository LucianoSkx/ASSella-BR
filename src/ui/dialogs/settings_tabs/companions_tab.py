"""Settings -> Companions: Uran (Decky plugin) and Epsilon (browser companion), one tab each.

Both companions work on their own and with ASSella, and keep their own
settings; this page only reads and writes their files (utils/companions.py).
When one is not installed its tab explains what it is and how to get it.

Opens instantly: everything is drawn from local files. systemctl, the
journal and Epsilon's /status run on a QThread and fill in when they answer.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace

from PyQt6 import sip
from PyQt6.QtCore import Qt, QThread, QUrl, pyqtSignal
from PyQt6.QtGui import QDesktopServices
from PyQt6.QtWidgets import (
    QApplication,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from ui.dialogs.themed_message_box import ThemedMessageBox
from ui.sizes import size_control
from ui.widgets.modern_dropdown import ModernComboBox
from utils import companions as comp
from utils.helpers import create_checkbox_setting
from utils.i18n import tr

logger = logging.getLogger(__name__)

MUTED = "color: rgba(255,255,255,0.6); font-size: 8.5pt; border: none; background: transparent;"
OK = "#81C784"
WARN = "#FFB74D"
BAD = "#E57373"
OFF = "rgba(255,255,255,0.45)"


# ---------------------------------------------------------------- helpers

class _Job(QThread):
    """Runs one function off the GUI thread and hands back its result."""

    done = pyqtSignal(object)

    def __init__(self, fn, parent=None):
        super().__init__(parent)
        self._fn = fn

    def run(self):
        try:
            self.done.emit(self._fn())
        except Exception as e:  # never leave the page waiting
            logger.debug(tr('[Companions] background job failed: {0}').format(e))
            self.done.emit(e)


def _start(dialog, fn, on_done) -> None:
    job = _Job(fn, dialog)
    job.done.connect(on_done)
    job.finished.connect(job.deleteLater)
    dialog._companions_jobs = [j for j in getattr(dialog, "_companions_jobs", []) if not sip.isdeleted(j)] + [job]
    job.start()


def _label(text: str = "", style: str = MUTED, wrap: bool = True) -> QLabel:
    lbl = QLabel(text)
    lbl.setWordWrap(wrap)
    lbl.setStyleSheet(style)
    return lbl


def _colored(lbl: QLabel, text: str, color: str, bold: bool = True) -> None:
    lbl.setText(text)
    lbl.setStyleSheet(f"color: {color}; font-size: 9pt; {'font-weight: 600;' if bold else ''}"
                      " border: none; background: transparent;")


def _button(text: str, primary: bool = False, accent: str = "#a1c9fd") -> QPushButton:
    b = QPushButton(text)
    b.setCursor(Qt.CursorShape.PointingHandCursor)
    size_control(b, None)
    if primary:
        b.setStyleSheet(f"QPushButton {{ background: {accent}; color: #000; font-weight: 600; border: none;"
                        " border-radius: 6px; padding: 0 16px; }")
    return b


def _toggle(dialog, text: str, desc: str, checked: bool, on_change) -> QWidget:
    # Not an ASSella setting: a holder without .settings keeps CheckboxSetting
    # from reading or writing QSettings.
    holder = SimpleNamespace(accent_color=dialog.accent_color)
    w = create_checkbox_setting(text, "_companion_unused", checked, holder, desc)
    w.setChecked(bool(checked))
    w.toggled.connect(on_change)
    return w


def _combo(options, current: str, on_change) -> ModernComboBox:
    c = ModernComboBox()
    for value, label in options:
        c.addItem(label, value)
    idx = c.findData(current)
    c.setCurrentIndex(idx if idx >= 0 else 0)
    c.currentIndexChanged.connect(lambda _i: on_change(c.currentData()))
    size_control(c, "lg")
    return c


def _row(label: str, widget: QWidget, desc: str = "") -> QWidget:
    row = QWidget()
    lay = QHBoxLayout(row)
    lay.setContentsMargins(2, 4, 2, 4)
    text = QVBoxLayout()
    text.setSpacing(2)
    text.addWidget(_label(label, tr("color: #FFFFFF; font-size: 9.5pt; font-weight: 500; border: none; background: transparent;")))
    if desc:
        text.addWidget(_label(desc))
    lay.addLayout(text, 1)
    lay.addWidget(widget)
    return row


class _StatGrid(QWidget):
    """Small two-column grid of "name  value" stats."""

    def __init__(self, names):
        super().__init__()
        grid = QGridLayout(self)
        grid.setContentsMargins(2, 2, 2, 2)
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(6)
        self._values = {}
        for i, name in enumerate(names):
            r, c = divmod(i, 2)
            grid.addWidget(_label(name, MUTED, wrap=False), r, c * 2)
            v = _label("…", tr("color: #FFFFFF; font-size: 9pt; border: none; background: transparent;"), wrap=False)
            grid.addWidget(v, r, c * 2 + 1)
            self._values[name] = v
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)

    def set(self, name: str, text: str, color: str = "#FFFFFF") -> None:
        v = self._values.get(name)
        if v is not None:
            _colored(v, text, color, bold=False)


def _key_row(dialog, lay, companion_key: str, write_key) -> None:
    """Only shown when the companion's Hubcap key differs from ASSella's.

    Normally the key is shared automatically (newest wins, through
    katamari.conf.lua), so a matching key needs no row at all.
    """
    assella_key = comp.assella_hubcap_key(dialog.settings)
    if comp.key_state(companion_key, assella_key) != "own" or not assella_key:
        return
    lbl = _label()
    _colored(lbl, tr("Hubcap key differs from ASSella's (turn on AT0-M Sync to share the newest one)"), WARN)
    btn = _button(tr("Use ASSella's key"))

    def _use():
        try:
            ts = int(str(dialog.settings.value("morrenus_api_key_timestamp", 0)) or 0)
        except (TypeError, ValueError):
            ts = 0
        if write_key(assella_key, ts):
            _colored(lbl, tr("Hubcap key: now the same as ASSella's"), OK)
            btn.hide()

    btn.clicked.connect(_use)
    row = QHBoxLayout()
    row.addWidget(lbl, 1)
    row.addWidget(btn)
    lay.addLayout(row)


def _show_output(dialog, title: str, ok: bool, text: str) -> None:
    if ok:
        ThemedMessageBox.information(dialog, title, text[-1200:] if text else tr("Done."))
    else:
        ThemedMessageBox.warning(dialog, title, text[-1200:] if text else tr("It did not finish."))


# ---------------------------------------------------------------- Uran

def _uran_page(dialog) -> QWidget:
    page = QWidget()
    lay = QVBoxLayout(page)
    lay.setContentsMargins(4, 8, 4, 4)
    lay.setSpacing(10)
    info = comp.uran_info()

    if not info["installed"]:
        card, cl = dialog._create_card_frame(tr('Install Uran'))
        cl.addWidget(_label(
            tr("Uran is the Decky Loader companion for ASSella's AT0-M mode: search and add games, manage "
            "your AT0-M library, DLCs and per-game fixes, and share your Hubcap key - all from Steam's "
            "Gaming Mode, no keyboard needed.")))
        if not info["decky"]:
            note = _label()
            _colored(note, tr("Decky Loader was not found. Uran runs inside Decky, so install Decky first."), WARN)
            cl.addWidget(note)
        row = QHBoxLayout()
        install = _button(tr("Install Uran ↗"), primary=True, accent=dialog.accent_color)
        install.setToolTip(tr("Opens Uran's page with the installation steps."))
        install.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(comp.URAN_REPO_URL)))
        row.addWidget(install)
        if not info["decky"]:
            decky = _button(tr("Get Decky Loader ↗"))
            decky.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(comp.DECKY_URL)))
            row.addWidget(decky)
        row.addStretch(1)
        cl.addLayout(row)
        lay.addWidget(card)
        lay.addStretch(1)
        return page

    # Status
    card, cl = dialog._create_card_frame(tr('Uran'))
    stats = _StatGrid([tr("Status"), tr("Version")])
    stats.set(tr("Status"), tr("Installed"), OK)
    stats.set(tr("Version"), info["version"] or "unknown")
    cl.addWidget(stats)
    row = QHBoxLayout()
    check_btn = _button(tr("Check for updates"))
    guide_btn = _button(tr("Guide ↗"))
    guide_btn.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(comp.URAN_GUIDE_URL)))
    get_btn = _button(tr("Get update ↗"), primary=True, accent=dialog.accent_color)
    get_btn.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(comp.URAN_RELEASES_URL)))
    get_btn.hide()
    row.addWidget(check_btn)
    row.addWidget(guide_btn)
    row.addStretch(1)
    row.addWidget(get_btn)
    cl.addLayout(row)
    update_lbl = _label()
    update_lbl.hide()
    cl.addWidget(update_lbl)

    def _check():
        check_btn.setEnabled(False)
        check_btn.setText(tr("Checking…"))

        def _done(res):
            if sip.isdeleted(check_btn):
                return
            check_btn.setEnabled(True)
            check_btn.setText(tr("Check for updates"))
            update_lbl.show()
            if isinstance(res, Exception) or res.get("error"):
                _colored(update_lbl, tr('Could not reach GitHub. Try again later.'), WARN)
            elif res["newer"]:
                _colored(update_lbl, tr('Uran {0} is available. Update it from Decky Loader or install the new Uran.zip.').format(res['latest']), OK)
                get_btn.show()
            else:
                _colored(update_lbl, tr('Up to date ({0}).').format(res['latest']), OK, bold=False)

        _start(dialog, lambda: comp.uran_update_state(info["version"]), _done)

    check_btn.clicked.connect(_check)
    lay.addWidget(card)

    # Settings
    card, cl = dialog._create_card_frame(tr('Uran settings'))
    s = info["settings"]

    def save(key):
        def _apply(value):
            if not comp.set_uran_setting(key, value):
                ThemedMessageBox.warning(dialog, tr("Uran"), tr('Could not write {0}.').format(info['settings_path'],))
        return _apply

    cl.addWidget(_toggle(dialog, tr("Fetch DLCs when adding"), tr("Register the game's DLCs together with it."),
                         s.get("fetch_dlcs_on_inject", True), save("fetch_dlcs_on_inject")))
    cl.addWidget(_toggle(dialog, tr("Add delisted DLCs"), tr("Include delisted and bonus DLC manifests."),
                         s.get("add_delisted_dlcs", True), save("add_delisted_dlcs")))
    cl.addWidget(_toggle(dialog, "Steam Store button", tr("An \"Add to Uran\" button on Steam Store pages."),
                         s.get("steam_store_enabled", True), save("steam_store_enabled")))
    cl.addWidget(_row(tr("Notifications"), _combo(comp.NOTIFICATION_OPTIONS, s.get("notification_mode", "auto"),
                                              save("notification_mode"))))
    cl.addWidget(_row(tr("Hubcap route"), _combo(comp.GATEWAY_OPTIONS, s.get("hubcap_gateway", "auto"),
                                             save("hubcap_gateway")), tr("How Uran reaches the Hubcap API.")))
    _key_row(dialog, cl, s.get("manifest_api_key", ""),
             lambda k, ts: comp.update_json(comp.uran_settings_path(),
                                            {"manifest_api_key": k, "manifest_api_key_timestamp": ts}))
    cl.addWidget(_label(tr("Saved to Uran's own settings file; Uran picks changes up the next time it reads them.")))
    lay.addWidget(card)
    lay.addStretch(1)
    return page


# ---------------------------------------------------------------- Epsilon

EPSILON_ABOUT = tr('Epsilon is the browser companion for AT0-M. With the Photar userscript, Steam Store and SteamDB pages get an "Add to at0-m" button; Epsilon receives the click on your computer (127.0.0.1:1952) and adds the game to SLSsteam, the same way ASSella does. It sleeps until it is used, so it costs nothing while idle.')


def _epsilon_install_page(dialog, page_lay, rebuild) -> None:
    card, cl = dialog._create_card_frame(tr('Install Epsilon - browser companion for AT0-M'))
    cl.addWidget(_label(EPSILON_ABOUT))
    cl.addWidget(_label(tr("Installs to ~/epsilon and sets up a small systemd user service. "
                        "Then install Photar in your browser's userscript manager.")))
    row = QHBoxLayout()
    install = _button(tr("Install Epsilon"), primary=True, accent=dialog.accent_color)
    install.setToolTip(tr('Runs: curl -fsSL {0} | bash').format(comp.EPSILON_INSTALL_URL,))
    guides = _button(tr("Guides ↗"))
    guides.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(comp.EPSILON_GUIDE_URL)))
    row.addWidget(install)
    row.addWidget(guides)
    row.addStretch(1)
    cl.addLayout(row)
    status = _label()
    cl.addWidget(status)

    def _install():
        install.setEnabled(False)
        install.setText(tr("Installing…"))
        _colored(status, tr('Downloading and setting up Epsilon…'), OFF)

        def _done(res):
            if sip.isdeleted(install):
                return
            install.setEnabled(True)
            install.setText(tr("Install Epsilon"))
            ok, out = (False, str(res)) if isinstance(res, Exception) else res
            _show_output(dialog, "Install Epsilon", ok, out)
            if ok:
                rebuild()
            else:
                _colored(status, tr('The installer did not finish (details shown).'), BAD)

        _start(dialog, lambda: comp.run_epsilon_action("install"), _done)

    install.clicked.connect(_install)
    page_lay.addWidget(card)
    page_lay.addStretch(1)


def _epsilon_console_card(dialog, page_lay, info, rebuild) -> None:
    """Pair the AT0-M web console with this machine's Epsilon bridge.

    The token is handed over in the URL fragment, which browsers never send to
    the web server, so the page can keep it locally after the first load.
    """
    card, cl = dialog._create_card_frame(tr('Web console (AT0-M)'))
    cl.addWidget(_label(
        tr("Browse Steam and register games from the at0m page. It talks to Epsilon on "
        "127.0.0.1 only, and needs the console token below. The token never leaves "
        "this machine and is never sent to the docs site.")
    ))

    token = str(info.get("console_token") or "")
    if token:
        display = token[:11] + "…" + token[-4:] if len(token) > 20 else token
        cl.addWidget(_label(tr('Token: {0}').format(display,), tr("color: #FFFFFF; font-family: monospace;"
                                 " font-size: 9pt; border: none; background: transparent;")))
    else:
        cl.addWidget(_label(
            tr("No token yet. Start the Epsilon bridge once (or press Refresh) and it will "
            "create one."), tr('color: {0}; font-size: 8.5pt; border: none; background: transparent;').format(WARN,)
        ))

    # Shared with Uran: the switch lives in settings.json, Uran draws the
    # button inside Steam, and Epsilon reports whether the CEF port is open.
    store_lbl = _label(tr("Store button: checking…"), MUTED)
    cl.addWidget(store_lbl)

    def _fill_store(state) -> None:
        if sip.isdeleted(store_lbl):
            return
        if not state:
            _colored(store_lbl, tr('Store button: bridge did not answer'), WARN, bold=False)
            return
        cef = state.get("cef") or {}
        enabled = state.get("enabled", True)
        if not enabled:
            _colored(store_lbl, tr('Store button: off · Uran will not draw it'), MUTED, bold=False)
        elif cef.get("store_tab"):
            _colored(store_lbl, tr('Store button: on · CEF {0} store page detected').format(cef.get('port')), "#7ee2a8", bold=False)
        elif cef.get("available"):
            _colored(
                store_lbl,
                tr('Store button: on · CEF {0} found, open a Store page to see it').format(cef.get('port')),
                MUTED,
                bold=False,
            )
        else:
            _colored(
                store_lbl,
                tr('Store button: on · no CEF port — enable CEF debugging in Settings → at0-m and restart Steam'),
                WARN,
                bold=False,
            )

    if token:
        _start(dialog, lambda: comp.epsilon_console_get("/v1/store"), _fill_store)

    row = QHBoxLayout()
    open_btn = _button(tr("Open web console"), primary=True)
    copy_btn = _button(tr("Copy token"))
    rotate_btn = _button(tr("New token"))
    rotate_btn.setToolTip(tr("Invalidates the current token; the console will ask to pair again."))
    open_btn.setEnabled(bool(token))
    copy_btn.setEnabled(bool(token))
    rotate_btn.setEnabled(True)

    def _open():
        live = comp.epsilon_console_token() or token
        if not live:
            ThemedMessageBox.information(
                dialog, tr("Web console"),
                tr("Start the Epsilon bridge first so it can create a console token."),
            )
            return
        QDesktopServices.openUrl(QUrl(f"{comp.EPSILON_CONSOLE_URL}#k={live}"))

    def _copy():
        live = comp.epsilon_console_token() or token
        if live:
            QApplication.clipboard().setText(live)

    def _rotate():
        if ThemedMessageBox.question(
            dialog, tr("New console token"),
            tr("Replace the current token? Any browser already paired with the web "
            "console will have to pair again."),
            ThemedMessageBox.StandardButton.Yes | ThemedMessageBox.StandardButton.No,
            ThemedMessageBox.StandardButton.No,
        ) != ThemedMessageBox.StandardButton.Yes:
            return
        comp.rotate_console_token()
        rebuild()

    open_btn.clicked.connect(_open)
    copy_btn.clicked.connect(_copy)
    rotate_btn.clicked.connect(_rotate)
    row.addWidget(open_btn)
    row.addWidget(copy_btn)
    row.addStretch(1)
    row.addWidget(rotate_btn)
    cl.addLayout(row)

    # Phone / LAN Access & Named QR Pairing
    lan_on = comp.is_epsilon_lan_enabled()
    lan_url = comp.epsilon_lan_url()
    t_row = QHBoxLayout()
    pair_phone_btn = _button(tr("Pair phone (QR)"), primary=True)
    lan_btn = _button(tr("Disable LAN") if lan_on else tr("Allow LAN"))
    lan_lbl = _label(
        tr('Phone / LAN active: {0} (works even when ASSella is closed).').format(lan_url)
        if lan_on
        else tr("Phone / LAN access: off (127.0.0.1 only, zero extra processes)."),
        WARN if lan_on else MUTED,
    )

    def _pair_phone():
        def _do():
            return comp.create_pairing_invite()

        def _done(res):
            ok, pair_url, err = res or (False, "", tr("Failed to create pairing invite."))
            if not ok:
                ThemedMessageBox.warning(dialog, tr("Pair Phone"), err)
                rebuild()
                return
            dialog._active_pair_url = pair_url
            rebuild()

        pair_phone_btn.setEnabled(False)
        _start(dialog, _do, _done)

    def _toggle_lan():
        want = not comp.is_epsilon_lan_enabled()
        if want and ThemedMessageBox.warning(
            dialog,
            tr("Allow Phone / LAN Access"),
            tr("This binds Epsilon's socket to 0.0.0.0:1952 so your phone can open the web UI on the same Wi-Fi, even when ASSella is closed.\n\n"
            "• Protected by per-device tokens\n"
            "• Still exits after 120s of inactivity (zero idle resources)\n"
            "• Anyone on the same Wi-Fi with a paired token can reach port 1952"),
            ThemedMessageBox.StandardButton.Yes | ThemedMessageBox.StandardButton.No,
            ThemedMessageBox.StandardButton.Yes,
        ) != ThemedMessageBox.StandardButton.Yes:
            return
        lan_btn.setEnabled(False)
        _start(
            dialog,
            lambda: comp.set_epsilon_lan_enabled(want),
            lambda res: (
                ThemedMessageBox.warning(dialog, tr("Phone / LAN"), res[1])
                if res and not res[0]
                else None,
                rebuild(),
            ),
        )

    pair_phone_btn.clicked.connect(_pair_phone)
    lan_btn.clicked.connect(_toggle_lan)
    t_row.addWidget(pair_phone_btn)
    t_row.addWidget(lan_btn)
    t_row.addStretch(1)
    cl.addLayout(t_row)
    cl.addWidget(lan_lbl)

    active_pair_url = getattr(dialog, "_active_pair_url", "")
    if active_pair_url:
        import shutil
        import subprocess
        qr_bin = shutil.which("qrencode")
        if qr_bin:
            try:
                res_qr = subprocess.run(
                    [qr_bin, "-o", "-", "-t", "PNG", "-s", "5", active_pair_url],
                    capture_output=True,
                    timeout=3,
                )
                if res_qr.returncode == 0 and res_qr.stdout:
                    from PyQt6.QtGui import QPixmap
                    pm = QPixmap()
                    if pm.loadFromData(res_qr.stdout, "PNG"):
                        qr_lbl = QLabel()
                        qr_lbl.setPixmap(pm)
                        qr_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
                        qr_lbl.setStyleSheet("background: transparent; border: none; padding: 4px;")
                        cl.addWidget(qr_lbl)
            except Exception as qr_err:
                logger.debug(tr("[companions_tab] QR render skipped: %s"), qr_err)
        cl.addWidget(_label(tr("Scan this QR on your phone, enter a device name, and tap Proceed (expires in 10m).")))

    paired_devices = comp.list_paired_devices()
    if paired_devices:
        from datetime import datetime
        cl.addWidget(_label(tr("Paired phones:"), "#E2E8F0"))
        for dev in paired_devices:
            d_row = QHBoxLayout()
            dev_id = str(dev.get("id", ""))
            dev_name = str(dev.get("name", "Phone"))
            ts = int(dev.get("created_at") or 0)
            when = datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M") if ts else ""
            d_row.addWidget(_label(f"• {dev_name}" + (f" ({when})" if when else ""), MUTED), 1)
            del_btn = _button("🗑")
            del_btn.setToolTip(tr('Revoke access for {0}').format(dev_name,))
            del_btn.setFixedWidth(36)

            def _revoke(_checked=False, _did=dev_id, _dname=dev_name):
                if ThemedMessageBox.question(
                    dialog,
                    tr("Revoke Device"),
                    tr("Remove '{0}' and revoke its access token?").format(_dname,),
                    ThemedMessageBox.StandardButton.Yes | ThemedMessageBox.StandardButton.No,
                    ThemedMessageBox.StandardButton.No,
                ) != ThemedMessageBox.StandardButton.Yes:
                    return
                comp.revoke_paired_device(_did)
                rebuild()

            del_btn.clicked.connect(_revoke)
            d_row.addWidget(del_btn)
            cl.addLayout(d_row)

    cl.addWidget(_label(
        tr("Tip: copy the token into the console if you open it on another browser. "
        "Rotate it if you ever pasted it somewhere you no longer trust.")
    ))
    page_lay.addWidget(card)


def _epsilon_installed_page(dialog, page_lay, info, rebuild) -> None:
    # 1. Live status
    card, cl = dialog._create_card_frame(tr('Epsilon'))
    stats = _StatGrid([tr("Bridge"), tr("Version"), tr("Auto-update"), tr("Games added (7 days)"), tr("Last added")])
    stats.set(tr("Version"), info["version"] or "unknown")
    cl.addWidget(stats)

    actions = QHBoxLayout()
    refresh_btn = _button(tr("Refresh"))
    restart_btn = _button(tr("Restart"))
    update_btn = _button(tr("Update"))
    logs_btn = _button(tr("Logs"))
    guides_btn = _button(tr("Guides ↗"))
    guides_btn.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(comp.EPSILON_GUIDE_URL)))
    for b in (refresh_btn, restart_btn, update_btn, logs_btn):
        actions.addWidget(b)
    actions.addStretch(1)
    actions.addWidget(guides_btn)
    cl.addLayout(actions)
    page_lay.addWidget(card)

    # 2. Service switches + Photar
    card2, cl2 = dialog._create_card_frame(tr('Service'))
    enabled_sw = _toggle(dialog, "Epsilon bridge", tr("Listen for Photar on 127.0.0.1:1952 (wakes on demand)."),
                         False, lambda v: _unit(comp.set_epsilon_enabled, v))
    updater_sw = _toggle(dialog, tr("Daily auto-update"), tr("Epsilon's own update timer."),
                         False, lambda v: _unit(comp.set_epsilon_updater, v))
    for w in (enabled_sw, updater_sw):
        w.setEnabled(False)
        cl2.addWidget(w)
    row = QHBoxLayout()
    photar_btn = _button(tr("Install Photar ↗"))
    photar_btn.setToolTip(tr("Opens the userscript; Tampermonkey or Violentmonkey installs it."))
    photar_btn.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(comp.PHOTAR_URL)))
    repair_btn = _button(tr("Repair service"))
    repair_btn.setToolTip(tr("Runs Epsilon's install.sh again (systemd units, socket)."))
    uninstall_btn = _button(tr("Uninstall"))
    uninstall_btn.setStyleSheet(f"QPushButton {{ color: {BAD}; }}")
    row.addWidget(photar_btn)
    row.addStretch(1)
    row.addWidget(repair_btn)
    row.addWidget(uninstall_btn)
    cl2.addLayout(row)
    page_lay.addWidget(card2)

    # 3. Settings (bottom)
    card3, cl3 = dialog._create_card_frame(tr('Epsilon settings'))
    s = info["settings"]

    def save(key):
        def _apply(value):
            if not comp.set_epsilon_setting(key, value):
                ThemedMessageBox.warning(dialog, tr("Epsilon"), tr('Could not write {0}.').format(info['settings_path'],))
        return _apply

    cl3.addWidget(_toggle(dialog, tr("Fetch DLCs when adding"), tr("Register the game's DLCs together with it."),
                          s.get("fetch_dlcs_on_inject", True), save("fetch_dlcs_on_inject")))
    cl3.addWidget(_toggle(dialog, tr("Add delisted DLCs"), tr("Include delisted and bonus DLC manifests."),
                          s.get("add_delisted_dlcs", True), save("add_delisted_dlcs")))
    cl3.addWidget(_row(tr("Hubcap route"), _combo(comp.GATEWAY_OPTIONS, s.get("hubcap_gateway", "auto"),
                                              save("hubcap_gateway")), tr("How Epsilon reaches the Hubcap API.")))
    _key_row(dialog, cl3, s.get("manifest_api_key", ""),
             lambda k, ts: comp.update_companion_settings(
                 {"manifest_api_key": k, "manifest_api_key_timestamp": ts}))
    cl3.addWidget(_label(tr("Saved to the settings file Uran and Epsilon share; used the next time the bridge wakes.")))
    page_lay.addWidget(card3)
    _epsilon_console_card(dialog, page_lay, info, rebuild)
    page_lay.addStretch(1)

    busy_buttons = (refresh_btn, restart_btn, update_btn, repair_btn, uninstall_btn)

    def _busy(on: bool):
        for b in busy_buttons:
            if not sip.isdeleted(b):
                b.setEnabled(not on)

    def _show(live):
        if sip.isdeleted(stats):
            return
        _busy(False)
        if isinstance(live, Exception):
            stats.set(tr("Bridge"), tr("unknown"), WARN)
            return
        sock, upd, st, sd = live["socket"], live["updater"], live["status"] or {}, live["stats"] or {}
        if not live["systemd"]:
            stats.set(tr("Bridge"), tr("no systemd user session"), WARN)
        elif st.get("ok"):
            stats.set(tr("Bridge"), tr("running"), OK)
        elif sock["active"]:
            stats.set(tr("Bridge"), tr("listening (asleep)"), OK)
        else:
            stats.set(tr("Bridge"), tr("off"), OFF)
        if st.get("version"):
            stats.set(tr("Version"), str(st["version"]))
        stats.set(tr("Auto-update"), tr("on") if (upd["enabled"] or upd["active"]) else tr("off"),
                  OK if (upd["enabled"] or upd["active"]) else OFF)
        if sd.get("available"):
            added = sd.get("added", 0)
            failed = sd.get("failed", 0)
            stats.set(tr("Games added (7 days)"), f"{added}" + (tr(' ({0} failed)').format(failed) if failed else ""),
                      WARN if failed else "#FFFFFF")
            stats.set(tr("Last added"), sd.get("last") or "—")
        else:
            stats.set(tr("Games added (7 days)"), "—", OFF)
            stats.set(tr("Last added"), "—", OFF)
        for w, state in ((enabled_sw, sock), (updater_sw, upd)):
            w.blockSignals(True)
            w.setChecked(state["enabled"] or state["active"])
            w.blockSignals(False)
            w.setEnabled(live["systemd"] and state["known"])
        if not sock["known"]:
            enabled_sw.setToolTip(tr("The service is not set up: use Repair service."))

    def refresh():
        _busy(True)
        _start(dialog, comp.epsilon_live_status, _show)

    def _unit(fn, value):
        def _done(res):
            if isinstance(res, Exception) or not res[0]:
                msg = str(res) if isinstance(res, Exception) else res[1]
                ThemedMessageBox.warning(dialog, tr("Epsilon"), tr('systemctl did not accept the change:\n\n{0}').format(msg,))
            refresh()

        _start(dialog, lambda: fn(bool(value)), _done)

    def _action(name: str, title: str):
        def _go():
            _busy(True)

            def _done(res):
                if sip.isdeleted(stats):
                    return
                ok, out = (False, str(res)) if isinstance(res, Exception) else res
                _show_output(dialog, title, ok, out)
                refresh()

            _start(dialog, lambda: comp.run_epsilon_action(name), _done)
        return _go

    def _uninstall():
        choice = ThemedMessageBox.choices(
            dialog, tr("Uninstall Epsilon"),
            tr("Stop Epsilon and remove its systemd service?\n\n"
            "You can also delete its files (the Epsilon folder). Your settings file is kept either way."),
            [("Cancel", "cancel"), (tr("Remove service"), "service"), (tr("Remove service and files"), "all")],
            default="cancel", severity="warning",
        )
        if choice not in ("service", "all"):
            return
        _busy(True)

        def _work():
            ok, out = comp.run_epsilon_action("uninstall")
            if ok and choice == "all":
                gone, where = comp.remove_epsilon_files()
                out += ("\n\nDeleted " + where) if gone and where else ("\n\n" + where if where else "")
            return ok, out

        def _done(res):
            ok, out = (False, str(res)) if isinstance(res, Exception) else res
            _show_output(dialog, tr("Uninstall Epsilon"), ok, out)
            rebuild()

        _start(dialog, _work, _done)

    def _logs():
        def _done(text):
            from PyQt6.QtWidgets import QDialog

            from ui.dialogs.themed_dialog import install_themed_frame

            d = QDialog(dialog)
            d.setWindowTitle(tr("Epsilon log"))
            d.resize(720, 420)
            body = install_themed_frame(d, margins=(12, 8, 12, 12), spacing=8)
            view = QPlainTextEdit(str(text))
            view.setReadOnly(True)
            view.setStyleSheet("font-family: 'JetBrains Mono','DejaVu Sans Mono',monospace; font-size: 8.5pt;")
            body.addWidget(view)
            view.moveCursor(view.textCursor().MoveOperation.End)
            d.exec()

        _start(dialog, comp.epsilon_log, _done)

    refresh_btn.clicked.connect(refresh)
    restart_btn.clicked.connect(_action(tr("restart"), tr("Restart Epsilon")))
    update_btn.clicked.connect(_action(tr("update"), tr("Update Epsilon")))
    repair_btn.clicked.connect(_action(tr("repair"), tr("Repair Epsilon")))
    uninstall_btn.clicked.connect(_uninstall)
    logs_btn.clicked.connect(_logs)
    refresh()


def _epsilon_page(dialog) -> QWidget:
    page = QWidget()
    lay = QVBoxLayout(page)
    lay.setContentsMargins(4, 8, 4, 4)
    lay.setSpacing(10)

    def rebuild():
        if sip.isdeleted(page):
            return
        while lay.count():
            item = lay.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        _fill()

    def _fill():
        info = comp.epsilon_info()
        if info["installed"]:
            _epsilon_installed_page(dialog, lay, info, rebuild)
        else:
            _epsilon_install_page(dialog, lay, rebuild)

    _fill()
    return page


# ---------------------------------------------------------------- page

def create_companions_tab(dialog) -> QWidget:
    from ui.dialogs.settings_tabs.downloads_tab import _scrolled

    tab = QWidget()
    main = QVBoxLayout(tab)
    main.setContentsMargins(12, 10, 12, 10)
    main.setSpacing(8)

    sub = QTabWidget()
    sub.setUsesScrollButtons(True)
    bg = dialog.settings.value("background_color", "#141416")
    sub.setStyleSheet(f"""
        QTabWidget::pane {{ border: none; }}
        QTabBar::tab {{ background: {bg}; color: rgba(255,255,255,0.6); padding: 6px 16px;
                        border: none; font-weight: bold; font-size: 9.5pt; }}
        QTabBar::tab:selected {{ color: {dialog.accent_color}; border-bottom: 2px solid {dialog.accent_color}; }}
        QTabBar::tab:hover {{ color: #FFFFFF; }}
    """)
    # Each sub-page is built when first shown, like the Settings pages.
    builders = {0: lambda: _uran_page(dialog), 1: lambda: _epsilon_page(dialog)}
    holders = []
    for name in ("Uran", "Epsilon"):
        holder = QWidget()
        QVBoxLayout(holder).setContentsMargins(0, 0, 0, 0)
        holders.append(holder)
        sub.addTab(holder, name)

    def _ensure(index: int):
        build = builders.pop(index, None)
        if build is not None:
            holders[index].layout().addWidget(_scrolled(build()))

    sub.currentChanged.connect(_ensure)
    _ensure(0)
    main.addWidget(sub)
    return tab
