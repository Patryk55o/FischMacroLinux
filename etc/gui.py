#!/usr/bin/env python3
"""Qt front-end for FischTux.

The layout lives in ``futurefischtux.ui``.  This module only wires the named
widgets to the existing profile, macro-process, webhook, and picker behavior.
"""
import configparser
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import urllib.request
from pathlib import Path
import sys

# PySide6 wheels use their bundled Qt plugin directory by default.  On KDE,
# make the distro's Qt6 plugins visible as well so the installed Breeze widget
# style can be loaded instead of silently falling back to Fusion.
_qt_plugin_dirs = [
    Path("/usr/lib/x86_64-linux-gnu/qt6/plugins"),
    Path("/usr/lib/qt6/plugins"),
]
_system_qt_plugins = next((str(path) for path in _qt_plugin_dirs if path.exists()), None)
if _system_qt_plugins:
    _existing_qt_plugins = os.environ.get("QT_PLUGIN_PATH")
    os.environ["QT_PLUGIN_PATH"] = ":".join(filter(None, (_system_qt_plugins, _existing_qt_plugins)))

_pyside_qt_lib = next(Path(sys.prefix).glob("lib/python*/site-packages/PySide6/Qt/lib"), None)
if _pyside_qt_lib:
    _existing_qt_lib = os.environ.get("LD_LIBRARY_PATH")
    os.environ["LD_LIBRARY_PATH"] = ":".join(filter(None, (str(_pyside_qt_lib), _existing_qt_lib)))

    # LD_LIBRARY_PATH must be present before the Python process starts loading
    # Qt. Re-exec once for direct ``python etc/gui.py`` launches; the shell
    # launcher already supplies these variables, so this is a no-op there.
    if __name__ == "__main__" and os.environ.get("FISCHTUX_QT_ENV_READY") != "1":
        _qt_env = os.environ.copy()
        _qt_env["LD_LIBRARY_PATH"] = ":".join(filter(None, (str(_pyside_qt_lib), _existing_qt_lib)))
        _qt_env["QT_PLUGIN_PATH"] = ":".join(filter(None, (_system_qt_plugins, _qt_env.get("QT_PLUGIN_PATH"))))
        _qt_env["FISCHTUX_QT_ENV_READY"] = "1"
        os.execve(sys.executable, [sys.executable, *sys.argv], _qt_env)

try:
    import mss
    from PySide6.QtCore import QObject, QTimer, Qt, Signal
    from PySide6.QtGui import QColor, QImage, QPixmap
    from PySide6.QtWidgets import QApplication, QComboBox, QDialog, QInputDialog, QLabel, QMessageBox, QStyleFactory, QVBoxLayout
    from PySide6.QtUiTools import QUiLoader
    ALIGN_CENTER = Qt.AlignCenter
    FORMAT_RGB888 = QImage.Format_RGB888
    MSG_YES = QMessageBox.Yes
    MSG_NO = QMessageBox.No
except ImportError as exc:
    raise SystemExit(f"Missing GUI dependency: {exc}. Install dependencies with `pip install -r requirements.txt`")

SETTINGS_FILE = "Settings.ini"
MACRO_SCRIPT = "fisch_macro.py"
PROFILES_DIR = Path("Profiles")
VERSION_CURRENT = "1.12.2"
VERSION_URL = "https://raw.githubusercontent.com/Patryk55o/FischMacroLinux/refs/heads/main/etc/macroversion.txt"
DEFAULT_COLOR_UI_STR = "0xffdcac:10, 0x3d381b:10, 0xfffde4:10"
DEFAULT_COLOR_FISH_STR = "0x434b5b:3, 0x4a4a5c:4, 0x47515d:4"
DEFAULT_COLOR_BAR_STR = "0x848587:4, 0x787773:4, 0x7a7873:4"
ANSI_ESCAPE_RE = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")


def list_profiles():
    PROFILES_DIR.mkdir(parents=True, exist_ok=True)
    return sorted(p.name for p in PROFILES_DIR.iterdir() if p.is_dir())


def get_profile_json_path(name):
    return PROFILES_DIR / name / "profile_settings.json"


def load_profile_data(name):
    path = get_profile_json_path(name)
    try:
        return json.loads(path.read_text()) if path.exists() else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_profile_data(name, macro, fisch):
    folder = PROFILES_DIR / name
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "profile_settings.json").write_text(json.dumps({"profile_name": name, "Macro": macro, "Fisch": fisch}, indent=2))


def create_profile(name, macro=None, fisch=None):
    save_profile_data(name, macro or {"window-title": "", "exit-key": "f8", "steering": "mouse", "pulse-ms": "", "hold-scale": "1.0", "shake-min-pixels": "12", "deadzone-px": "6", "color-ui": DEFAULT_COLOR_UI_STR, "color-fish": DEFAULT_COLOR_FISH_STR, "color-bar": DEFAULT_COLOR_BAR_STR}, fisch or {"control": "0"})


def parse_hex_colors(value):
    result = []
    for token in (part.strip() for part in (value or "").split(",")):
        raw = token.split(":", 1)[0].replace("#", "").replace("0x", "")
        if len(raw) == 6:
            try:
                int(raw, 16)
                result.append(raw.upper())
            except ValueError:
                pass
    return result


class ColorPicker(QDialog):
    colorSelected = Signal(str)

    def __init__(self, parent, image):
        super().__init__(parent)
        self.setWindowTitle("FischTux screen color picker")
        self.setModal(True)
        self.image = image
        self.label = QLabel("Click a pixel to pick its color")
        self.label.setPixmap(QPixmap.fromImage(image))
        self.label.setAlignment(ALIGN_CENTER)
        self.label.mousePressEvent = self.pick
        layout = QVBoxLayout(self)
        layout.addWidget(self.label)
        self.resize(min(image.width() + 40, 1200), min(image.height() + 80, 800))

    def pick(self, event):
        point = event.position().toPoint()
        pixmap = self.label.pixmap()
        if not pixmap:
            return
        x = max(0, min(point.x(), pixmap.width() - 1))
        y = max(0, min(point.y(), pixmap.height() - 1))
        color = QColor(pixmap.toImage().pixel(x, y)).name().replace("#", "")
        tolerance, ok = QInputDialog.getInt(self, "Color tolerance", f"Tolerance for 0x{color}:", 10, 0, 255)
        if ok:
            self.colorSelected.emit(f"0x{color}:{tolerance}")
            self.accept()


class Signals(QObject):
    log = Signal(str)
    ended = Signal()
    hotkey = Signal()


class MacroGUI(QObject):
    def __init__(self):
        super().__init__()
        self.app = QApplication.instance() or QApplication(sys.argv)
        # Prefer KDE's native Breeze style.  Keep the platform/default style as
        # a fallback for environments where the Breeze plugin is not installed.
        breeze = next((name for name in QStyleFactory.keys() if name.lower() == "breeze"), None)
        if breeze:
            self.app.setStyle(breeze)
        loader = QUiLoader()
        ui_path = Path(__file__).resolve().parents[1] / "futurefischtux.ui"
        self.window = loader.load(str(ui_path))
        if self.window is None:
            raise RuntimeError(f"Could not load {ui_path}")
        self.process = None
        self.is_running = False
        self.active_profile = "Default"
        if not list_profiles():
            create_profile("Default")
        self.signals = Signals()
        self.signals.log.connect(self.write_log)
        self.signals.ended.connect(self.process_ended)
        self.signals.hotkey.connect(self.start_region_color_picker)
        self.connect_ui()
        self.load_settings()
        self.setup_f9_hotkey()
        QTimer.singleShot(1000, self.check_for_update)

    def __getattr__(self, name):
        return getattr(self.window, name)

    def connect_ui(self):
        self.StartButton.clicked.connect(self.start_macro)
        self.StopButton.clicked.connect(self.stop_macro)
        self.clearButton.clicked.connect(self.clear_log)
        self.profileList.currentTextChanged.connect(self.switch_to_profile)
        self.tabProfileList.currentTextChanged.connect(self.switch_to_profile)
        for name in ("saveGeneralButton", "saveTuningButton", "saveColorsButton", "saveWebhookButton"):
            getattr(self, name).clicked.connect(self.save_settings)
        self.screenPickerButton.clicked.connect(self.start_region_color_picker)
        self.resetColorsButton.clicked.connect(self.reset_default_colors)
        self.createProfileButton.clicked.connect(self.on_create_profile)
        self.deleteProfileButton.clicked.connect(self.on_delete_profile)
        self.testWebhookButton.clicked.connect(self.test_webhook)

    def setup_f9_hotkey(self):
        try:
            from pynput import keyboard
            listener = keyboard.Listener(on_press=lambda key: self.signals.hotkey.emit() if key == keyboard.Key.f9 else None)
            listener.daemon = True
            listener.start()
        except Exception as exc:
            self.write_log(f"F9 hotkey notice: {exc}")

    def start_region_color_picker(self):
        self.window.hide()
        QTimer.singleShot(350, self.capture_picker)

    def capture_picker(self):
        try:
            with mss.mss() as screen:
                monitor = screen.monitors[1]
                raw = screen.grab(monitor)
            image = QImage(raw.rgb, raw.width, raw.height, FORMAT_RGB888).copy()
            dialog = ColorPicker(self.window, image)
            dialog.colorSelected.connect(self.apply_picked_color)
            dialog.finished.connect(self.window.show)
            dialog.show()
        except Exception as exc:
            self.window.show()
            self.write_log(f"Screen capture failed: {exc}")

    def apply_picked_color(self, value):
        current = self.colorUiEdit.text().strip()
        self.colorUiEdit.setText(f"{current}, {value}" if current else value)
        self.save_settings()

    def fields(self):
        return {"window-title": self.windowTitleEdit, "exit-key": self.exitKeyEdit, "steering": self.steeringCombo, "pulse-ms": self.pulseEdit, "hold-scale": self.holdScaleEdit, "shake-min-pixels": self.shakeMinEdit, "deadzone-px": self.deadzoneEdit, "color-ui": self.colorUiEdit, "color-fish": self.colorFishEdit, "color-bar": self.colorBarEdit}

    def gather_macro_dict(self, profile=None):
        values = {key: (widget.currentText() if isinstance(widget, QComboBox) else widget.text()).strip() for key, widget in self.fields().items()}
        values["profile"] = profile or self.profileList.currentText() or "Default"
        return values

    def gather_fisch_dict(self):
        return {"control": self.controlEdit.text().strip()}

    def load_settings(self):
        cfg = configparser.ConfigParser(strict=False)
        if Path(SETTINGS_FILE).exists(): cfg.read(SETTINGS_FILE)
        name = cfg.get("Macro", "profile", fallback="Default")
        if name not in list_profiles(): name = list_profiles()[0]
        self.switch_to_profile(name, save=False)
        self.webhookEdit.setText(cfg.get("Discord", "url", fallback=""))

    def switch_to_profile(self, name, save=True):
        if not name or name not in list_profiles(): return
        if save and self.active_profile and self.active_profile != name: self.save_settings(quiet=True)
        self.active_profile = name
        for combo in (self.profileList, self.tabProfileList):
            combo.blockSignals(True); combo.clear(); combo.addItems(list_profiles()); combo.setCurrentText(name); combo.blockSignals(False)
        data = load_profile_data(name); macro = data.get("Macro", {}); fisch = data.get("Fisch", {})
        defaults = {"window-title": "", "exit-key": "f8", "steering": "mouse", "pulse-ms": "", "hold-scale": "1.0", "shake-min-pixels": "12", "deadzone-px": "6", "color-ui": DEFAULT_COLOR_UI_STR, "color-fish": DEFAULT_COLOR_FISH_STR, "color-bar": DEFAULT_COLOR_BAR_STR}
        for key, widget in self.fields().items():
            value = macro.get(key, defaults[key])
            if isinstance(widget, QComboBox): widget.setCurrentText(value)
            else: widget.setText(value)
        self.controlEdit.setText(fisch.get("control", "0"))
        self.profileInfoLabel.setText(f"Current Profile: {name}\nFile: {get_profile_json_path(name).resolve()}")
        self.deleteProfileButton.setEnabled(len(list_profiles()) > 1)

    def save_settings(self, quiet=False):
        name = self.profileList.currentText() or "Default"
        macro, fisch = self.gather_macro_dict(name), self.gather_fisch_dict()
        save_profile_data(name, macro, fisch)
        cfg = configparser.ConfigParser(strict=False)
        if Path(SETTINGS_FILE).exists(): cfg.read(SETTINGS_FILE)
        for section in ("Macro", "Fisch", "Discord"):
            if not cfg.has_section(section): cfg.add_section(section)
        for key, value in macro.items(): cfg.set("Macro", key, str(value))
        for key, value in fisch.items(): cfg.set("Fisch", key, str(value))
        cfg.set("Discord", "url", self.webhookEdit.text().strip())
        with open(SETTINGS_FILE, "w") as handle: cfg.write(handle)
        if not quiet: self.write_log("Configuration saved.")

    def on_create_profile(self):
        name = re.sub(r"[^\w-]", "", self.newProfileEdit.text().strip())
        if name and name not in list_profiles(): create_profile(name, self.gather_macro_dict(name), self.gather_fisch_dict()); self.newProfileEdit.clear(); self.switch_to_profile(name)

    def on_delete_profile(self):
        name = self.profileList.currentText()
        if len(list_profiles()) > 1: shutil.rmtree(PROFILES_DIR / name); self.switch_to_profile(list_profiles()[0], save=False)

    def reset_default_colors(self):
        self.colorUiEdit.setText(DEFAULT_COLOR_UI_STR); self.colorFishEdit.setText(DEFAULT_COLOR_FISH_STR); self.colorBarEdit.setText(DEFAULT_COLOR_BAR_STR)

    def test_webhook(self):
        url = self.webhookEdit.text().strip()
        if not url: self.write_log("Webhook Test: No URL specified."); return
        try:
            import requests
            response = requests.post(url, json={"embeds": [{"title": "Fisch Macro Webhook Test", "description": "Webhook connection successfully verified!", "color": 0x2BFB42}]}, timeout=5)
            self.write_log("Webhook Test: SUCCESS!" if response.status_code in (200, 204) else f"Webhook Test Failed: HTTP {response.status_code}")
        except Exception as exc: self.write_log(f"Webhook Test Error: {exc}")

    def write_log(self, text):
        self.logOutput.appendPlainText(ANSI_ESCAPE_RE.sub("", text).replace(" | ", "\n"))

    def clear_log(self): self.logOutput.clear()

    def start_macro(self):
        if not os.path.exists(MACRO_SCRIPT): self.write_log(f"ERROR: Cannot find {MACRO_SCRIPT}."); return
        self.save_settings(quiet=True); self.is_running = True; self.StartButton.setEnabled(False); self.StopButton.setEnabled(True)
        threading.Thread(target=self.run_process_thread, daemon=True).start()

    def run_process_thread(self):
        try:
            self.process = subprocess.Popen([sys.executable, MACRO_SCRIPT, "--profile", self.profileList.currentText()], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
            for line in self.process.stdout:
                if not self.is_running: break
                self.signals.log.emit(line.rstrip())
        except Exception as exc: self.signals.log.emit(f"Process Error: {exc}")
        finally: self.signals.ended.emit()

    def stop_macro(self):
        if self.process and self.is_running: self.write_log("Stopping macro..."); self.is_running = False; self.process.terminate()

    def process_ended(self):
        self.is_running = False; self.StartButton.setEnabled(True); self.StopButton.setEnabled(False); self.write_log("Macro offline.")

    def check_for_update(self):
        try:
            with urllib.request.urlopen(VERSION_URL, timeout=5) as response: version = response.read().decode().strip()
            if version and version != VERSION_CURRENT and QMessageBox.question(self.window, "FischTux update", f"Your version is {VERSION_CURRENT}. Latest is {version}. Update now?", MSG_YES | MSG_NO) == MSG_YES:
                subprocess.run(["git", "pull"], check=False); self.write_log(f"Updated FischTux to {version}.")
        except Exception as exc: self.write_log(f"Update check failed: {exc}")

    def show(self): self.window.show()


if __name__ == "__main__":
    gui = MacroGUI(); gui.show(); raise SystemExit(gui.app.exec())
