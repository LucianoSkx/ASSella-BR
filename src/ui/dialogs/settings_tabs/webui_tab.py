import logging
import os
import socket
import subprocess
import sys

from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import (
    QWidget,
    QVBoxLayout,
    QHBoxLayout,
    QGroupBox,
    QLabel,
    QSpinBox,
    QPushButton,
)
from ui.dialogs.themed_message_box import ThemedMessageBox

from utils.helpers import create_checkbox_setting
from utils.i18n import tr

logger = logging.getLogger(__name__)


def create_webui_tab(dialog) -> QWidget:
    """Create the WebUI settings tab."""
    tab = QWidget()
    layout = QVBoxLayout(tab)
    layout.setContentsMargins(15, 15, 15, 15)

    # Web Server Group
    server_group = QGroupBox(tr("Web Server Configuration"))
    server_layout = QVBoxLayout()

    dialog.remote_web_ui_checkbox = create_checkbox_setting(
        tr('Enable Remote Web UI'),
        "enable_remote_web_ui",
        False,
        dialog,
        tr('Access and queue updates for your game library from a mobile browser on your local network.'),
    )
    server_layout.addWidget(dialog.remote_web_ui_checkbox)

    # Port Layout
    port_layout = QHBoxLayout()
    port_label = QLabel(tr("Web UI Port:"))
    dialog.web_ui_port_spinbox = QSpinBox()
    dialog.web_ui_port_spinbox.setRange(1024, 65535)
    dialog.web_ui_port_spinbox.setValue(dialog.settings.value("web_ui_port", 8765, type=int))
    dialog.web_ui_port_spinbox.setFixedWidth(100)

    check_port_btn = QPushButton(tr("Check Availability"))
    check_port_btn.clicked.connect(lambda: check_port_availability(dialog))

    port_layout.addWidget(port_label)
    port_layout.addWidget(dialog.web_ui_port_spinbox)
    port_layout.addWidget(check_port_btn)
    port_layout.addStretch()
    server_layout.addLayout(port_layout)

    server_group.setLayout(server_layout)
    layout.addWidget(server_group)

    # Background Service Group (Linux only)
    if sys.platform != "win32":
        service_group = QGroupBox(tr("Background Service (systemd)"))
        service_layout = QVBoxLayout()

        dialog.service_status_label = QLabel(tr("Background Service: Checking..."))
        dialog.service_boot_label = QLabel(tr("Start on Boot: Checking..."))
        service_layout.addWidget(dialog.service_status_label)
        service_layout.addWidget(dialog.service_boot_label)

        # Control buttons
        control_layout = QHBoxLayout()
        dialog.start_service_btn = QPushButton(tr("Start Service"))
        dialog.start_service_btn.clicked.connect(lambda: start_service(dialog))
        dialog.stop_service_btn = QPushButton(tr("Stop Service"))
        dialog.stop_service_btn.clicked.connect(lambda: stop_service(dialog))
        control_layout.addWidget(dialog.start_service_btn)
        control_layout.addWidget(dialog.stop_service_btn)
        service_layout.addLayout(control_layout)

        # Boot buttons
        boot_layout = QHBoxLayout()
        dialog.enable_boot_btn = QPushButton(tr("Enable on Boot"))
        dialog.enable_boot_btn.clicked.connect(lambda: enable_boot(dialog))
        dialog.disable_boot_btn = QPushButton(tr("Disable on Boot"))
        dialog.disable_boot_btn.clicked.connect(lambda: disable_boot(dialog))
        boot_layout.addWidget(dialog.enable_boot_btn)
        boot_layout.addWidget(dialog.disable_boot_btn)
        service_layout.addLayout(boot_layout)

        service_group.setLayout(service_layout)
        layout.addWidget(service_group)

        dialog.service_poll_timer = QTimer(dialog)
        dialog.service_poll_timer.timeout.connect(lambda: update_service_status(dialog))
        dialog.service_poll_timer.start(2000)
        update_service_status(dialog)

    layout.addStretch()
    dialog.tab_widget.addTab(tab, tr("WebUI"))
    return tab


def check_port_availability(dialog) -> None:
    port = dialog.web_ui_port_spinbox.value()

    is_our_running_port = False
    if dialog.main_window and hasattr(dialog.main_window, "web_server_manager"):
        if dialog.main_window.web_server_manager.is_running():
            if dialog.main_window.web_server_manager.server.port == port:
                is_our_running_port = True

    if is_our_running_port:
        ThemedMessageBox.information(
            dialog,
            tr("Port Check"),
            tr('Port {0} is currently in use by this instance of ASSella (Active).').format(port,)
        )
        return

    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", port))
        s.close()
        ThemedMessageBox.information(
            dialog,
            tr("Port Check"),
            tr('Port {0} is free and available!').format(port,)
        )
    except OSError:
        ThemedMessageBox.warning(
            dialog,
            tr("Port Check"),
            tr('Port {0} is already in use by another application or the background service.').format(port,)
        )


def get_service_status() -> str:
    try:
        service_path = os.path.expanduser("~/.config/systemd/user/assella-testing.service")
        if not os.path.exists(service_path):
            return "not_installed"

        res = subprocess.run(
            ["systemctl", "--user", "is-active", "assella-testing.service"],
            capture_output=True,
            text=True,
            timeout=2.0,
        )
        status = res.stdout.strip()
        if status == "active":
            return "running"
        else:
            return "stopped"
    except Exception as e:
        logger.error(tr('Error checking service status: {0}').format(e))
        return "unknown"


def is_service_enabled() -> bool:
    try:
        res = subprocess.run(
            ["systemctl", "--user", "is-enabled", "assella-testing.service"],
            capture_output=True,
            text=True,
            timeout=2.0,
        )
        return res.stdout.strip() == "enabled"
    except Exception:
        return False


def update_service_status(dialog) -> None:
    """Refresh the service badges without blocking the GUI thread.

    ``systemctl`` can take up to a couple of seconds, and the poll timer fires
    every 2s, so probe on a worker thread and apply the result on the main one.
    """
    if sys.platform == "win32":
        return
    if getattr(dialog, "_service_status_probe_running", False):
        return
    dialog._service_status_probe_running = True

    import threading

    from utils.main_thread import post_to_main_thread

    def _probe():
        status = get_service_status()
        enabled = is_service_enabled()
        post_to_main_thread(lambda: _apply_service_status(dialog, status, enabled))

    threading.Thread(target=_probe, daemon=True, name="webui_service_status").start()


def _apply_service_status(dialog, status: str, enabled: bool) -> None:
    from PyQt6 import sip

    dialog._service_status_probe_running = False
    if sip.isdeleted(dialog):
        return

    if status == "running":
        dialog.service_status_label.setText(tr("Background Service: <font color='#44cc44'>Active (Running)</font>"))
        dialog.start_service_btn.setEnabled(False)
        dialog.stop_service_btn.setEnabled(True)
    elif status == "stopped":
        dialog.service_status_label.setText(tr("Background Service: <font color='#cc4444'>Inactive (Stopped)</font>"))
        dialog.start_service_btn.setEnabled(True)
        dialog.stop_service_btn.setEnabled(False)
    elif status == "not_installed":
        dialog.service_status_label.setText(tr("Background Service: <font color='#888888'>Not Configured / Installed</font>"))
        dialog.start_service_btn.setEnabled(False)
        dialog.stop_service_btn.setEnabled(False)
    else:
        dialog.service_status_label.setText(tr("Background Service: Unknown Status"))
        dialog.start_service_btn.setEnabled(False)
        dialog.stop_service_btn.setEnabled(False)

    if status != "not_installed":
        dialog.enable_boot_btn.setEnabled(not enabled)
        dialog.disable_boot_btn.setEnabled(enabled)
        boot_text = "Enabled" if enabled else "Disabled"
        dialog.service_boot_label.setText(tr('Start on Boot: <b>{0}</b>').format(boot_text,))
    else:
        dialog.enable_boot_btn.setEnabled(False)
        dialog.disable_boot_btn.setEnabled(False)
        dialog.service_boot_label.setText(tr("Start on Boot: N/A"))

    if dialog.main_window and hasattr(dialog.main_window, "_update_web_ui_status_label"):
        dialog.main_window._update_web_ui_status_label()


def start_service(dialog) -> None:
    try:
        subprocess.run(["systemctl", "--user", "start", "assella-testing.service"], timeout=5.0)
        update_service_status(dialog)
    except Exception as e:
        ThemedMessageBox.critical(dialog, tr("Service Error"), tr('Failed to start service: {0}').format(e,))


def stop_service(dialog) -> None:
    try:
        subprocess.run(["systemctl", "--user", "stop", "assella-testing.service"], timeout=5.0)
        update_service_status(dialog)
    except Exception as e:
        ThemedMessageBox.critical(dialog, tr("Service Error"), tr('Failed to stop service: {0}').format(e,))


def enable_boot(dialog) -> None:
    try:
        subprocess.run(["systemctl", "--user", "enable", "assella-testing.service"], timeout=5.0)
        update_service_status(dialog)
    except Exception as e:
        ThemedMessageBox.critical(dialog, tr("Service Error"), tr('Failed to enable service on boot: {0}').format(e,))


def disable_boot(dialog) -> None:
    try:
        subprocess.run(["systemctl", "--user", "disable", "assella-testing.service"], timeout=5.0)
        update_service_status(dialog)
    except Exception as e:
        ThemedMessageBox.critical(dialog, tr("Service Error"), tr('Failed to disable service on boot: {0}').format(e,))
