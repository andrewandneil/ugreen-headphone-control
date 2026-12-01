#!/usr/bin/env python3
"""Qt front end for ugreen.py: window + system tray for UGREEN headphones."""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import ugreen as ug  # noqa: E402

from PySide6.QtCore import QObject, QThread, QTimer, Qt, Signal, Slot  # noqa: E402
from PySide6.QtGui import QAction, QActionGroup, QIcon  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QApplication, QButtonGroup, QCheckBox, QComboBox, QFormLayout, QGridLayout,
    QGroupBox, QHBoxLayout, QLabel, QMenu, QMessageBox, QProgressBar, QPushButton,
    QSlider, QSystemTrayIcon, QVBoxLayout, QWidget,
)

REFRESH_MS = 30_000     # full status refresh (battery etc.)
RETRY_MS = 10_000       # reconnect attempts while disconnected
POLL_MS = 300           # check for changes pushed by the headphones

ANC_LABELS = [("off", "Off"), ("ambient", "Ambient"), ("gentle", "Gentle"),
              ("general", "General"), ("ultra", "Ultra")]
EQ_LABELS = [("classic", "Classic"), ("jazz", "Jazz"), ("electronic", "Electronic"),
             ("popular", "Popular"), ("classical", "Classical"), ("rock", "Rock"),
             ("bass", "Bass"), ("treble", "Treble")]
TOGGLE_LABELS = [("game", "Game mode"), ("spatial", "Spatial sound"),
                 ("wind", "Wind noise reduction")]   # wind: shown only if the model has it
BUTTON_SLOT_LABELS = [("single", "Single click"), ("double", "Double click"), ("hold", "Press and hold")]
BUTTON_ACTION_LABELS = [("none", "No action"), ("anc", "ANC On/Off/Ambient"),
                        ("game", "Game mode"), ("spatial", "Spatial audio")]
VOL_BUTTON_LABELS = [("up", "Vol+ hold"), ("down", "Vol− hold")]
VOL_ACTION_LABELS = [("none", "No action"), ("previous", "Previous track"), ("next", "Next track")]
VOICE_LABELS = [("english", "English"), ("chinese", "Chinese"), ("tones", "Tones only")]


class Worker(QObject):
    """Owns the RFCOMM connection; all blocking I/O happens on its thread."""
    status = Signal(dict)
    devices = Signal(list)
    failed = Signal(str)
    reconnecting = Signal()

    def __init__(self, addr):
        super().__init__()
        self.addr = addr
        self.hp = None
        self.buttons_raw = None
        self.poller = None

    @Slot()
    def start(self):
        self.poller = QTimer(self)
        self.poller.timeout.connect(self.poll)
        self.poller.start(POLL_MS)
        self.refresh()

    def _ensure(self):
        if self.hp is None:
            self.hp = ug.Headphones(self.addr)
        return self.hp

    def _drop(self, err):
        if self.hp is not None:
            self.hp.close()
            self.hp = None
        self.failed.emit(str(err))

    def _emit_status(self, hp):
        st = hp.status()
        self.buttons_raw = st["buttons_raw"]
        self.status.emit(st)
        return st

    @Slot()
    def refresh(self):
        try:
            hp = self._ensure()
            self._emit_status(hp)
            self.devices.emit(hp.devices())
        except ug.UgreenError as e:
            self._drop(e)

    @Slot()
    def poll(self):
        if self.hp is None:
            return
        try:
            pushed = self.hp.poll()
            if pushed:
                self._emit_status(self.hp)
                if any(c in (ug.CMD_DEVICES, ug.CMD_DUALLINK) for c, _ in pushed):
                    self.devices.emit(self.hp.devices())
        except ug.UgreenError as e:
            self._drop(e)

    @Slot(int, bytes)
    def send(self, cmd, data):
        try:
            self._ensure().request(cmd, data)
            self._emit_status(self.hp)
        except ug.UgreenError as e:
            self._drop(e)

    @Slot(bool)
    def set_hires(self, on):
        try:
            self._ensure().set_hires(on)   # closes the channel; headphones reconnect
        except ug.UgreenError as e:
            self._drop(e)
            return
        self.hp = None
        self.reconnecting.emit()

    @Slot(bool)
    def set_sharing(self, on):
        try:
            hp = self._ensure()
            hp.set_sharing(on)
            self._emit_status(hp)
            self.devices.emit(hp.devices())
        except ug.UgreenError as e:
            self._drop(e)

    @Slot(bool)
    def set_duallink(self, on):
        try:
            hp = self._ensure()
            hp.duallink_on() if on else hp.duallink_off()
            self._emit_status(hp)
            self.devices.emit(hp.devices())
        except ug.UgreenError as e:
            self._drop(e)

    @Slot(str, str)
    def set_button(self, slot, action):
        try:
            hp = self._ensure()
            hp.set_button(slot, action, self.buttons_raw)
            self._emit_status(hp)
        except ug.UgreenError as e:
            self._drop(e)

    @Slot()
    def shutdown(self):
        if self.poller:
            self.poller.stop()
        if self.hp is not None:
            self.hp.close()
            self.hp = None


class Window(QWidget):
    want_start = Signal()
    want_refresh = Signal()
    want_send = Signal(int, bytes)
    want_button = Signal(str, str)
    want_duallink = Signal(bool)
    want_hires = Signal(bool)
    want_sharing = Signal(bool)

    def __init__(self, addr):
        super().__init__()
        self.model = "UGREEN headphones"   # replaced by the Bluetooth name once connected
        self.setWindowTitle(self.model)
        self.setWindowIcon(app_icon())
        self.connected = False
        self.last = {}
        self.controls = []
        self.button_labels = []

        root = QVBoxLayout(self)

        head = QHBoxLayout()
        self.title_label = QLabel(f"<b>{self.model}</b>")
        head.addWidget(self.title_label)
        head.addStretch()
        self.battery = QProgressBar()
        self.battery.setRange(0, 100)
        self.battery.setFormat("Battery %p%")
        self.battery.setFixedWidth(160)
        head.addWidget(self.battery)
        root.addLayout(head)
        self.state_label = QLabel("Connecting…")
        root.addWidget(self.state_label)

        # Noise control
        box = QGroupBox("Noise control")
        row = QHBoxLayout(box)
        self.anc_group = QButtonGroup(self)
        self.anc_buttons = {}
        for key, label in ANC_LABELS:
            b = self._check_button(label, self.anc_group)
            b.clicked.connect(lambda _=False, k=key: self.send(ug.CMD_ANC, ug.ANC[k]))
            self.anc_buttons[key] = b
            row.addWidget(b)
        root.addWidget(box)

        # Equaliser
        box = QGroupBox("Equaliser")
        grid = QGridLayout(box)
        self.eq_group = QButtonGroup(self)
        self.eq_buttons = {}
        for i, (key, label) in enumerate(EQ_LABELS):
            b = self._check_button(label, self.eq_group)
            b.clicked.connect(lambda _=False, k=key: self.send(ug.CMD_EQ, ug.EQ[k]))
            self.eq_buttons[key] = b
            grid.addWidget(b, i // 4, i % 4)
        root.addWidget(box)

        mid = QHBoxLayout()

        # Features
        box = QGroupBox("Features")
        col = QVBoxLayout(box)
        self.toggles = {}
        for key, label in TOGGLE_LABELS:
            c = QCheckBox(label)
            c.clicked.connect(lambda checked, k=key: self.send(ug.TOGGLES[k], int(checked)))
            c.setVisible(key != "wind")   # until we know the model supports it
            self.toggles[key] = c
            self.controls.append(c)
            col.addWidget(c)
        self.hires = QCheckBox("Hi-Res audio (LDAC)")
        self.hires.clicked.connect(self.on_hires)
        self.controls.append(self.hires)
        col.addWidget(self.hires)
        self.sharing = QCheckBox("Audio sharing")
        self.sharing.setToolTip("Play the same audio on a second pair of Studio Pro headphones")
        self.sharing.clicked.connect(self.on_sharing)
        self.sharing.setVisible(False)   # until we know the model supports it
        self.controls.append(self.sharing)
        col.addWidget(self.sharing)
        col.addStretch()
        mid.addWidget(box)

        # ANC button
        box = QGroupBox("ANC button")
        form = self._button_form(box)
        self.button_combos = {}
        for slot, label in BUTTON_SLOT_LABELS:
            cb = self._combo(BUTTON_ACTION_LABELS)
            cb.activated.connect(lambda i, s=slot, c=cb: self.want_button.emit(s, c.itemData(i)))
            self.button_combos[slot] = cb
            form.addRow(self._button_label(label, form), cb)
        right = QVBoxLayout()
        right.addWidget(box)

        # Volume buttons (press and hold): only on models that have it
        self.vol_box = QGroupBox("Volume buttons")
        form = self._button_form(self.vol_box)
        self.vol_combos = {}
        for key, label in VOL_BUTTON_LABELS:
            cb = self._combo(VOL_ACTION_LABELS)
            cb.activated.connect(lambda i, k=key, c=cb:
                                 self.send(ug.VOL_BUTTONS[k], ug.VOL_ACTIONS[c.itemData(i)]))
            self.vol_combos[key] = cb
            form.addRow(self._button_label(label, form), cb)
        self.vol_box.setVisible(False)
        # line up the two groups' dropdowns: every label as wide as the widest
        w = max(lbl.sizeHint().width() for lbl in self.button_labels)
        for lbl in self.button_labels:
            lbl.setFixedWidth(w)
        right.addWidget(self.vol_box)
        right.addStretch()
        mid.addLayout(right)
        root.addLayout(mid)

        # Voice prompts
        box = QGroupBox("Voice prompts")
        row = QHBoxLayout(box)
        self.voice = self._combo(VOICE_LABELS)
        self.voice.activated.connect(lambda i: self.send(ug.CMD_VOICE, ug.VOICE[self.voice.itemData(i)]))
        row.addWidget(self.voice)
        row.addSpacing(16)
        row.addWidget(QLabel("Volume"))
        self.prompt_vol = QSlider(Qt.Horizontal)
        self.prompt_vol.setRange(1, 15)
        self.prompt_vol.setPageStep(1)
        self.prompt_vol.setTickPosition(QSlider.TicksBelow)
        self.prompt_vol_label = QLabel("–")
        self.prompt_vol_label.setMinimumWidth(20)
        self.prompt_vol.valueChanged.connect(lambda v: self.prompt_vol_label.setText(str(v)))
        self.prompt_vol.sliderReleased.connect(self.send_prompt_volume)
        self.prompt_vol.actionTriggered.connect(  # keyboard / click-on-track
            lambda _: QTimer.singleShot(0, self.send_prompt_volume)
            if not self.prompt_vol.isSliderDown() else None)
        self.controls.append(self.prompt_vol)
        row.addWidget(self.prompt_vol, 1)
        row.addWidget(self.prompt_vol_label)
        root.addWidget(box)

        # Dual Link devices
        box = QGroupBox("Connected devices (Dual Link)")
        col = QVBoxLayout(box)
        self.duallink = QCheckBox("Dual Link (connect two devices at once)")
        self.duallink.clicked.connect(self.on_duallink)
        self.controls.append(self.duallink)
        col.addWidget(self.duallink)
        self.devices_label = QLabel("—")
        self.devices_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        col.addWidget(self.devices_label)
        self.devs = []
        root.addWidget(box)

        bottom = QHBoxLayout()
        bottom.addStretch()
        refresh = QPushButton(QIcon.fromTheme("view-refresh"), "Refresh")
        refresh.clicked.connect(self.want_refresh.emit)
        bottom.addWidget(refresh)
        root.addLayout(bottom)

        self.set_controls_enabled(False)

        # Worker thread
        self.thread = QThread(self)
        self.worker = Worker(addr)
        self.worker.moveToThread(self.thread)
        self.want_start.connect(self.worker.start)
        self.want_refresh.connect(self.worker.refresh)
        self.want_send.connect(self.worker.send)
        self.want_button.connect(self.worker.set_button)
        self.want_duallink.connect(self.worker.set_duallink)
        self.want_hires.connect(self.worker.set_hires)
        self.want_sharing.connect(self.worker.set_sharing)
        self.worker.reconnecting.connect(self.on_reconnecting)
        self.worker.status.connect(self.on_status)
        self.worker.devices.connect(self.on_devices)
        self.worker.failed.connect(self.on_failed)
        self.thread.start()
        self.want_start.emit()

        self.timer = QTimer(self)
        self.timer.timeout.connect(self.want_refresh.emit)
        self.timer.start(REFRESH_MS)

        self.tray = None
        if QSystemTrayIcon.isSystemTrayAvailable():
            self.build_tray()

    # ---- widget helpers ----
    def _check_button(self, label, group):
        b = QPushButton(label)
        b.setCheckable(True)
        group.addButton(b)
        self.controls.append(b)
        return b

    @staticmethod
    def _button_form(box):
        form = QFormLayout(box)
        form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)   # dropdowns fill the row
        return form

    def _button_label(self, text, form):
        lbl = QLabel(text)
        lbl.setAlignment((form.labelAlignment() & Qt.AlignHorizontal_Mask) | Qt.AlignVCenter)   # keep the style's alignment
        self.button_labels.append(lbl)
        return lbl

    def _combo(self, items):
        cb = QComboBox()
        for key, label in items:
            cb.addItem(label, key)
        self.controls.append(cb)
        return cb

    @staticmethod
    def _select(combo, key):
        i = combo.findData(key)
        if i >= 0:
            combo.setCurrentIndex(i)

    # ---- tray ----
    def build_tray(self):
        self.tray = QSystemTrayIcon(app_icon(), self)
        menu = QMenu()
        menu.addAction("Show window", self.show_window)
        menu.addSeparator()
        anc_menu = menu.addMenu("Noise control")
        self.tray_anc = QActionGroup(self)
        self.tray_anc_actions = {}
        for key, label in ANC_LABELS:
            a = QAction(label, self, checkable=True)
            a.triggered.connect(lambda _=False, k=key: self.send(ug.CMD_ANC, ug.ANC[k]))
            self.tray_anc.addAction(a)
            anc_menu.addAction(a)
            self.tray_anc_actions[key] = a
        self.tray_toggles = {}
        for key, label in TOGGLE_LABELS:
            a = QAction(label, self, checkable=True)
            a.triggered.connect(lambda checked, k=key: self.send(ug.TOGGLES[k], int(checked)))
            a.setVisible(key != "wind")
            menu.addAction(a)
            self.tray_toggles[key] = a
        menu.addSeparator()
        menu.addAction("Quit", self.quit)
        self.tray_menu = menu
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self.on_tray_activated)
        self.tray.setToolTip(self.model)
        self.tray.show()

    def on_tray_activated(self, reason):
        if reason == QSystemTrayIcon.Trigger:
            if self.isVisible():
                self.hide()
            else:
                self.show_window()

    def show_window(self):
        self.show()
        self.raise_()
        self.activateWindow()
        self.want_refresh.emit()

    # ---- actions ----
    def send(self, cmd, value):
        self.want_send.emit(cmd, bytes([value]))

    def send_prompt_volume(self):
        v = self.prompt_vol.value()
        if self.last.get("prompt_volume") != v:
            self.send(ug.CMD_PROMPT_VOLUME, v)

    def on_hires(self, checked):
        if checked:
            others = [name for i, name, _ in self.devs if i != 1]
            msg = ("Hi-Res audio can't be used together with Dual Link, so turning it on also "
                   "turns Dual Link off")
            msg += f" and disconnects {others[0]}." if others else "."
            msg += "\n\nThe headphones will reconnect to this PC, using LDAC."
        else:
            msg = "The headphones will reconnect to this PC using a standard codec (AAC)."
        if QMessageBox.question(self, "Hi-Res audio", msg + "\n\nContinue?") != QMessageBox.Yes:
            self.hires.setChecked(not checked)
            return
        self.want_hires.emit(checked)

    def on_sharing(self, checked):
        if checked:
            others = [name for i, name, _ in self.devs if i != 1]
            msg = ("Audio sharing lets a second pair of Studio Pro headphones play the same "
                   "audio. Turning it on also turns Dual Link off")
            msg += f" and disconnects {others[0]}." if others else "."
            msg += "\n\nAfter turning it on, put the second headphones into pairing mode."
            if QMessageBox.question(self, "Audio sharing", msg + "\n\nContinue?") != QMessageBox.Yes:
                self.sharing.setChecked(False)
                return
        self.want_sharing.emit(checked)

    @Slot()
    def on_reconnecting(self):
        self.connected = False
        self.set_controls_enabled(False)
        self.state_label.setText("Headphones reconnecting…")
        QTimer.singleShot(6000, self.want_refresh.emit)

    def on_duallink(self, checked):
        if not checked:
            others = [name for i, name, _ in self.devs if i != 1]
            if not others:
                QMessageBox.information(self, "Dual Link", "Turning Dual Link off needs a second "
                                        "device connected (it works by disconnecting that device).")
                self.duallink.setChecked(True)
                return
            if QMessageBox.question(
                    self, "Turn off Dual Link?",
                    f"This will disconnect {others[0]}.\n\nIf that device has the UGREEN app open, "
                    "close it first, or both devices may be dropped.") != QMessageBox.Yes:
                self.duallink.setChecked(True)
                return
        self.want_duallink.emit(checked)

    def set_controls_enabled(self, on):
        for w in self.controls:
            w.setEnabled(on)

    # ---- updates from worker ----
    @Slot(dict)
    def on_status(self, st):
        self.last = st
        if not self.connected:
            self.connected = True
            self.set_controls_enabled(True)
            self.timer.setInterval(REFRESH_MS)
        if st["model"] != self.model:
            self.model = st["model"]
            self.setWindowTitle(self.model)
            self.title_label.setText(f"<b>{self.model}</b>")
        self.state_label.setText("Connected")
        self.battery.setValue(st["battery"])
        if st["anc"] in self.anc_buttons:
            self.anc_buttons[st["anc"]].setChecked(True)
        if st["eq"] in self.eq_buttons:
            self.eq_buttons[st["eq"]].setChecked(True)
        for key, c in self.toggles.items():
            c.setVisible(st[key] is not None)
            c.setChecked(bool(st[key]))
        self.duallink.setChecked(st["duallink"])
        self.hires.setChecked(st["hires"])
        self.sharing.setVisible(st["sharing"] is not None)
        self.sharing.setChecked(bool(st["sharing"]))
        self.duallink.setEnabled(not st["hires"])
        self.duallink.setToolTip("Turn Hi-Res audio off to use Dual Link" if st["hires"] else "")
        for slot, cb in self.button_combos.items():
            self._select(cb, st["buttons"][slot])
        self.vol_box.setVisible(st["vol_hold"] is not None)
        for key, cb in self.vol_combos.items():
            if st["vol_hold"]:
                self._select(cb, st["vol_hold"][key])
        self._select(self.voice, st["voice"])
        if not self.prompt_vol.isSliderDown():
            self.prompt_vol.blockSignals(True)
            self.prompt_vol.setValue(st["prompt_volume"])
            self.prompt_vol.blockSignals(False)
            self.prompt_vol_label.setText(str(st["prompt_volume"]))
        if self.tray:
            anc_label = dict(ANC_LABELS).get(st["anc"], st["anc"])
            if st["anc"] in self.tray_anc_actions:
                self.tray_anc_actions[st["anc"]].setChecked(True)
            for key, a in self.tray_toggles.items():
                a.setVisible(st[key] is not None)
                a.setChecked(bool(st[key]))
            self.tray.setToolTip(f"{self.model}\nBattery {st['battery']}% · ANC {anc_label}")

    @Slot(list)
    def on_devices(self, devs):
        self.devs = devs
        self.devices_label.setText(
            "\n".join(f"{name}   ({mac})" for _, name, mac in devs) or "No devices reported")

    @Slot(str)
    def on_failed(self, msg):
        self.connected = False
        self.set_controls_enabled(False)
        self.state_label.setText("Not connected: " + msg.splitlines()[0])
        self.timer.setInterval(RETRY_MS)
        if self.tray:
            self.tray.setToolTip(f"{self.model}\nNot connected")

    # ---- lifecycle ----
    def closeEvent(self, event):
        if self.tray:
            event.ignore()
            self.hide()
        else:
            self.quit()

    def quit(self):
        self.timer.stop()
        QTimer.singleShot(0, self.worker, self.worker.shutdown)
        self.thread.quit()
        self.thread.wait(5000)
        QApplication.quit()


ICON_FILE = os.path.join(os.path.dirname(os.path.realpath(__file__)), "assets", "icon.png")


def app_icon():
    """Desktop theme's headphones icon, or the bundled one (Windows/macOS have no icon theme)."""
    icon = QIcon.fromTheme("audio-headphones")
    if icon.isNull():
        icon = QIcon.fromTheme("audio-headset")
    if icon.isNull():
        icon = QIcon(ICON_FILE)
    return icon


def main():
    p = argparse.ArgumentParser(description="UGREEN headphones control panel")
    p.add_argument("--addr", default=os.environ.get("UGREEN_ADDR"),
                   help="Bluetooth address (default: auto-detect a paired UGREEN device)")
    p.add_argument("--hidden", action="store_true", help="start in the system tray")
    args = p.parse_args()

    app = QApplication(sys.argv)
    app.setApplicationName("ugreen-qt")
    app.setDesktopFileName("ugreen-qt")
    app.setQuitOnLastWindowClosed(False)
    w = Window(args.addr)
    if not (args.hidden and w.tray):
        w.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
