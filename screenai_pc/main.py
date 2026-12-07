"""Screen AI для ПК: горячая клавиша → скриншот → ответ ИИ в полупрозрачном окне поверх экрана.

Запуск:            screenai            (иконка в трее, окно настроек при первом запуске)
Сканировать:       screenai --scan     (повесьте на горячую клавишу в Hyprland/GNOME/KDE)
Windows / X11:     встроенная горячая клавиша Ctrl+Alt+A
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QObject, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QAction, QKeySequence, QColor, QDesktopServices, QFont, QGuiApplication, QIcon, QImage, QPainter, QPixmap
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import (
    QApplication, QButtonGroup, QDialog, QKeySequenceEdit, QHBoxLayout, QLabel, QLayout, QLineEdit, QMenu, QMessageBox,
    QPushButton, QRadioButton, QScrollArea, QSizeGrip, QSizePolicy, QFrame, QSystemTrayIcon, QTextBrowser, QVBoxLayout, QWidget,
)

from . import ai, i18n
from .i18n import t

APP_ID = "screenai"
OVERLAY_TITLE = "Screen AI — ответ"  # не переводим: по нему матчатся правила окон Hyprland
SOCKET_NAME = "screenai-pc"
HOTKEY = "<ctrl>+<alt>+a"  # по умолчанию; своя — в настройках (cfg["hotkey"], формат pynput)

_MODS = {"Ctrl": "<ctrl>", "Alt": "<alt>", "Shift": "<shift>", "Meta": "<cmd>"}
_KEYS = {"Space": "<space>", "Tab": "<tab>", "Ins": "<insert>", "Del": "<delete>", "Home": "<home>",
         "End": "<end>", "PgUp": "<page_up>", "PgDown": "<page_down>", "Print": "<print_screen>",
         "Pause": "<pause>", "Left": "<left>", "Right": "<right>", "Up": "<up>", "Down": "<down>"}


def qt_to_pynput(text: str) -> str | None:
    """«Ctrl+Shift+F2» (QKeySequence, PortableText) → «<ctrl>+<shift>+<f2>». None — нельзя (нет модификатора)."""
    if not text:
        return None
    parts = text.split("+")
    key = parts.pop() or "+"
    mods = [_MODS[m] for m in parts if m in _MODS]
    if not mods or len(mods) != len(parts):
        return None
    if len(key) == 1:
        k = key.lower()
    elif key in _KEYS:
        k = _KEYS[key]
    elif key[0] == "F" and key[1:].isdigit():
        k = f"<{key.lower()}>"
    else:
        return None
    return "+".join(mods + [k])


def hotkey_label(hk: str) -> str:
    rev = {v: k for k, v in {**_MODS, **_KEYS}.items()}
    out = []
    for p in hk.split("+"):
        out.append(rev.get(p) or (p.strip("<>").upper() if p.startswith("<") else p.upper()))
    return "+".join(out)
PRIVACY_URL = "https://kovalovkirill03-coder.github.io/screenai/privacy.html"
RELANG = 2  # код выхода окна настроек: сменили язык — открыть заново

DEFAULTS = {
    "provider": "gemini",
    "gemini_key": "", "gemini_model": "gemini-3.8-flash",
    "claude_key": "", "claude_model": "claude-opus-5-5",
    "language": "", "extra": "", "ui_lang": "en", "hotkey": "", "hotkey_hypr": "",
    "alpha": 0.85, "text_size": 13, "w": 520, "h": 360,
    "dx": None, "dy": None,  # смещение окна ответа от левого верхнего угла монитора (None — правый верхний угол)
    "disclosure_accepted": False,
}

IS_WAYLAND = sys.platform.startswith("linux") and (
    os.environ.get("WAYLAND_DISPLAY") or os.environ.get("XDG_SESSION_TYPE") == "wayland")
# Hyprland: глобальную клавишу назначаем на лету через `hyprctl eval` (без перезагрузки конфига)
IS_HYPR = IS_WAYLAND and bool(os.environ.get("HYPRLAND_INSTANCE_SIGNATURE")) and bool(shutil.which("hyprctl"))
CAN_HOTKEY = not IS_WAYLAND or IS_HYPR
HK_KEY = "hotkey_hypr" if IS_HYPR else "hotkey"
HK_DEFAULT = "<cmd>+a" if IS_HYPR else HOTKEY
HYPR_CONFIG_BIND = "SUPER + A"  # бинд из keybinds.lua, который заменяем


def cur_hotkey(cfg: dict) -> str:
    return cfg.get(HK_KEY) or HK_DEFAULT


_HYPR_MODS = {"<ctrl>": "CTRL", "<alt>": "ALT", "<shift>": "SHIFT", "<cmd>": "SUPER"}
_HYPR_KEYS = {"<space>": "space", "<tab>": "Tab", "<insert>": "Insert", "<delete>": "Delete", "<home>": "Home",
              "<end>": "End", "<page_up>": "Prior", "<page_down>": "Next", "<print_screen>": "Print",
              "<pause>": "Pause", "<left>": "Left", "<right>": "Right", "<up>": "Up", "<down>": "Down"}


def hypr_combo(hk: str) -> str:
    """«<ctrl>+<alt>+a» → «CTRL + ALT + A» (формат hl.bind)."""
    *mods, key = hk.split("+") if not hk.endswith("++") else hk[:-2].split("+") + ["+"]
    k = _HYPR_KEYS.get(key) or (key.strip("<>").upper() if key.startswith("<") else key.upper())
    return " + ".join([_HYPR_MODS[m] for m in mods] + [k])


def _scan_cmd() -> str:
    if getattr(sys, "frozen", False):
        exe = sys.executable
    else:
        exe = shutil.which("screenai") or f"{sys.executable} -m screenai_pc"
    return f"{exe} --scan"


def hypr_bind(new: str, old: str | None = None) -> bool:
    """Снимаем старый бинд (и бинд из конфига) и вешаем новый."""
    def ev(code: str) -> bool:
        r = subprocess.run(["hyprctl", "eval", code], capture_output=True, text=True, timeout=3)
        return r.stdout.strip() == "ok"
    combo = hypr_combo(new)
    for c in {HYPR_CONFIG_BIND, combo, hypr_combo(old) if old else combo}:
        ev(f"hl.unbind({json.dumps(c)})")
    return ev(f"hl.bind({json.dumps(combo)}, hl.dsp.exec_cmd({json.dumps(_scan_cmd())}))")


# ───── Настройки (JSON в папке пользователя, доступ только владельцу) ─────

def config_path() -> Path:
    base = Path(os.environ["APPDATA"]) if sys.platform == "win32" and os.environ.get("APPDATA") else \
        Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return base / "ScreenAI" / "config.json"


def load_config() -> dict:
    cfg = dict(DEFAULTS)
    try:
        cfg.update(json.loads(config_path().read_text(encoding="utf-8")))
    except (OSError, ValueError):
        pass
    return cfg


def save_config(cfg: dict) -> None:
    p = config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    if sys.platform != "win32":
        os.chmod(tmp, 0o600)
    tmp.replace(p)


# ───── Снимок экрана ─────

def _hypr_json(what: str):
    try:
        return json.loads(subprocess.run(["hyprctl", what, "-j"], capture_output=True, timeout=3).stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _hypr_overlay():
    """(окно ответа, его монитор) из hyprctl, или (None, None)."""
    clients, mons = _hypr_json("clients"), _hypr_json("monitors")
    if not clients or not mons:
        return None, None
    win = next((c for c in clients if c.get("class") == APP_ID and c.get("title") == OVERLAY_TITLE), None)
    mon = next((m for m in mons if win and m["id"] == win["monitor"]), None)
    return win, mon


def _hypr_move(address: str, x: int, y: int):
    lua = f'hl.dsp.window.move({{ x = {x}, y = {y}, window = "address:{address}" }})'
    r = subprocess.run(["hyprctl", "dispatch", lua], capture_output=True, text=True, timeout=3)
    if r.stdout.strip() != "ok":  # старый (не Lua) конфиг Hyprland
        subprocess.run(["hyprctl", "dispatch", "movewindowpixel", f"exact {x} {y},address:{address}"],
                       capture_output=True, timeout=3)


def grab_screen() -> tuple[QImage, int, int, float]:
    """Снимок активного монитора → (картинка, x и y монитора на рабочем столе, масштаб пикселей).
    Wayland — через grim, остальное — через mss."""
    x0 = y0 = 0
    scale = 1.0
    if IS_WAYLAND:
        if not shutil.which("grim"):
            raise RuntimeError(t("need_grim"))
        cmd = ["grim", "-t", "png"]
        mon = next((m for m in (_hypr_json("monitors") or []) if m.get("focused")), None) \
            if shutil.which("hyprctl") else None
        if mon:
            cmd += ["-o", mon["name"]]
            x0, y0, scale = mon["x"], mon["y"], float(mon["scale"])
        png = subprocess.run(cmd + ["-"], capture_output=True, timeout=10, check=True).stdout
        img = QImage.fromData(png, "PNG")
    else:
        import mss
        from PySide6.QtGui import QCursor
        with mss.mss() as sct:
            pos = QCursor.pos()
            mon = next((m for m in sct.monitors[1:] if m["left"] <= pos.x() < m["left"] + m["width"]
                        and m["top"] <= pos.y() < m["top"] + m["height"]), sct.monitors[1])
            shot = sct.grab(mon)
            img = QImage(shot.bgra, shot.width, shot.height, QImage.Format.Format_ARGB32).copy()
            x0, y0 = mon["left"], mon["top"]
    if img.isNull():
        raise RuntimeError(t("no_shot"))
    return img, x0, y0, scale


def to_jpeg_b64(img: QImage) -> str:
    """Длинная сторона ≤ 1600px, JPEG 85 — быстрее отправка и дешевле."""
    if max(img.width(), img.height()) > 1600:
        img = img.scaled(1600, 1600, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
    ba = QByteArray()
    buf = QBuffer(ba)
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    img.convertToFormat(QImage.Format.Format_RGB888).save(buf, "JPG", 85)
    return ai.to_b64(bytes(ba.data()))


def app_icon() -> QIcon:
    pm = QPixmap(64, 64)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setBrush(QColor(90, 110, 240))
    p.setPen(Qt.PenStyle.NoPen)
    p.drawRoundedRect(4, 4, 56, 56, 14, 14)
    p.setPen(QColor("white"))
    p.setFont(QFont("Sans", 30, QFont.Weight.Bold))
    p.drawText(pm.rect(), Qt.AlignmentFlag.AlignCenter, "✦")
    p.end()
    return QIcon(pm)


# ───── Окно ответа ─────

class Overlay(QWidget):
    rescan = Signal()
    follow_up = Signal(str)

    def __init__(self, cfg: dict):
        super().__init__(None, Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.Tool)
        self.cfg = cfg
        self.setWindowTitle(OVERLAY_TITLE)
        self.hypr = IS_WAYLAND and bool(shutil.which("hyprctl"))
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.resize(cfg["w"], cfg["h"])

        self.box = QWidget(self)
        self.box.setObjectName("box")
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(self.box)

        lay = QVBoxLayout(self.box)
        lay.setContentsMargins(10, 6, 10, 8)
        lay.setSpacing(6)

        head = QHBoxLayout()
        self.tips: list[QPushButton] = []
        self.title = QLabel("✦ Screen AI")
        self.title.setObjectName("title")
        head.addWidget(self.title, 1)
        for text, tip, fn in [
            ("A−", t("tip_smaller"), lambda: self._font(-1)), ("A+", t("tip_bigger"), lambda: self._font(1)),
            ("◐", t("tip_alpha"), self._cycle_alpha), ("↻", t("tip_rescan"), self.rescan.emit),
            ("✕", t("tip_close"), self.close_overlay),
        ]:
            b = QPushButton(text)
            b.setToolTip(tip)
            self.tips.append(b)
            b.setObjectName("hbtn")
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.clicked.connect(fn)
            head.addWidget(b)
        lay.addLayout(head)

        self.text = QTextBrowser()
        self.text.setOpenExternalLinks(True)
        lay.addWidget(self.text, 1)

        foot = QHBoxLayout()
        self.input = QLineEdit()
        self.input.setPlaceholderText(t("follow_up"))
        self.input.returnPressed.connect(self._send)
        send = QPushButton("➤")
        send.setObjectName("hbtn")
        send.clicked.connect(self._send)
        foot.addWidget(self.input, 1)
        foot.addWidget(send)
        foot.addWidget(QSizeGrip(self), 0, Qt.AlignmentFlag.AlignBottom | Qt.AlignmentFlag.AlignRight)
        lay.addLayout(foot)
        self._style()

    def retranslate(self):
        for b, k in zip(self.tips, ["tip_smaller", "tip_bigger", "tip_alpha", "tip_rescan", "tip_close"]):
            b.setToolTip(t(k))
        self.input.setPlaceholderText(t("follow_up"))

    # Перетаскивание за заголовок (работает и на Wayland — двигает композитор)
    def mousePressEvent(self, e):
        if e.button() == Qt.MouseButton.LeftButton and e.position().y() < 40 and self.windowHandle():
            self.windowHandle().startSystemMove()

    def keyPressEvent(self, e):
        if e.key() == Qt.Key.Key_Escape:
            self.close_overlay()
        else:
            super().keyPressEvent(e)

    def resizeEvent(self, e):
        self.cfg["w"], self.cfg["h"] = self.width(), self.height()
        super().resizeEvent(e)

    def close_overlay(self):
        self.remember_pos()
        self.hide()

    def remember_pos(self):
        """Запоминаем, куда пользователь перетащил окно (относительно монитора)."""
        if self.isVisible() and self.hypr:
            win, mon = _hypr_overlay()
            if win and mon:
                self.cfg["dx"], self.cfg["dy"] = win["at"][0] - mon["x"], win["at"][1] - mon["y"]

    def _place_hypr(self):
        """Hyprland сам ставит плавающее окно в центр — переносим в угол активного монитора."""
        win, _ = _hypr_overlay()
        mons = _hypr_json("monitors") or []
        mon = next((m for m in mons if m.get("focused")), None)
        if not win or not mon:
            return
        mw, mh = int(mon["width"] / mon["scale"]), int(mon["height"] / mon["scale"])
        top = mon["reserved"][1] if mon.get("reserved") else 0
        w, h = win["size"]
        dx = self.cfg["dx"] if self.cfg["dx"] is not None else mw - w - 16
        dy = self.cfg["dy"] if self.cfg["dy"] is not None else top + 12
        dx, dy = max(0, min(dx, mw - w)), max(0, min(dy, mh - h))
        _hypr_move(win["address"], mon["x"] + dx, mon["y"] + dy)

    def hideEvent(self, e):
        save_config(self.cfg)
        super().hideEvent(e)

    def _send(self):
        q = self.input.text().strip()
        if q:
            self.input.clear()
            self.follow_up.emit(q)

    def _font(self, d: int):
        self.cfg["text_size"] = max(10, min(20, self.cfg["text_size"] + d))
        self._style()

    def _cycle_alpha(self):
        steps = [0.55, 0.7, 0.85, 1.0]
        cur = min(range(len(steps)), key=lambda i: abs(steps[i] - self.cfg["alpha"]))
        self.cfg["alpha"] = steps[(cur + 1) % len(steps)]
        self._style()

    def _style(self):
        a = int(self.cfg["alpha"] * 255)
        ts = self.cfg["text_size"]
        self.box.setStyleSheet(f"""
            #box {{ background: rgba(16,20,30,{a}); border: 1px solid rgba(255,255,255,30); border-radius: 16px; }}
            QLabel#title {{ color: #ffffff; font-weight: bold; font-size: 13pt; }}
            QTextBrowser {{ background: transparent; border: none; color: #f0f0f0; font-size: {ts}pt; }}
            QLineEdit {{ background: rgba(255,255,255,60); color: #ffffff; border: none;
                         border-radius: 10px; padding: 6px 10px; font-size: {ts}pt; }}
            QTextBrowser a {{ color: #7fd1ff; }}
            QPushButton#hbtn {{ background: transparent; color: rgba(255,255,255,170); border: none; border-radius: 8px; font-size: 13pt;
                                min-width: 26px; padding: 3px 6px; }}
            QPushButton#hbtn:hover {{ background: rgba(255,255,255,55); }}
        """)

    def show_text(self, title: str, body: str):
        self.title.setText(title)
        self.text.setMarkdown(body)
        self.text.verticalScrollBar().setValue(self.text.verticalScrollBar().maximum())
        if not self.isVisible():
            if self.hypr:
                self.show()
                QTimer.singleShot(60, self._place_hypr)
            elif not IS_WAYLAND:  # на прочих Wayland позицию выбирает композитор
                g = QGuiApplication.screenAt(self.mapToGlobal(self.rect().center())) or QGuiApplication.primaryScreen()
                r = g.availableGeometry()
                self.move(r.right() - self.width() - 24, r.top() + 24)
                self.show()
            else:
                self.show()
        self.raise_()
        self.activateWindow()


# ───── Настройки ─────

SETTINGS_QSS = """
QDialog, QWidget#body, QScrollArea { background: #10141e; }
QScrollBar:vertical { background: transparent; width: 8px; }
QScrollBar::handle:vertical { background: #2c3446; border-radius: 4px; min-height: 30px; }
QScrollBar::add-line, QScrollBar::sub-line { height: 0; }
QLabel { color: #e6e8ee; font-size: 10.5pt; }
QLabel#h1 { color: #ffffff; font-size: 22pt; font-weight: bold; }
QLabel#lbl { color: #9aa3b5; font-size: 9.5pt; padding-top: 6px; }
QLabel#desc { color: #c9cfdb; }
QLabel a { color: #7fd1ff; }
QLineEdit { background: #1c2230; color: #ffffff; border: 1px solid #2c3446; border-radius: 10px;
            padding: 9px 12px; font-size: 11pt; selection-background-color: #3d6cf0; }
QLineEdit:focus { border: 1px solid #7fd1ff; }
QKeySequenceEdit QLineEdit { text-align: center; }
QRadioButton { color: #e6e8ee; font-size: 11pt; spacing: 8px; padding: 4px 14px 4px 0; }
QRadioButton::indicator { width: 16px; height: 16px; border-radius: 9px; border: 2px solid #7f8aa3; }
QRadioButton::indicator:checked { border: 2px solid #7fd1ff; background: qradialgradient(cx:.5, cy:.5, radius:.5,
            fx:.5, fy:.5, stop:0 #7fd1ff, stop:.45 #7fd1ff, stop:.55 transparent); }
QPushButton { background: #232a3a; color: #e6e8ee; border: none; border-radius: 20px;
              padding: 10px 18px; font-size: 10.5pt; font-weight: 600; }
QPushButton:hover { background: #2d3549; }
QPushButton:disabled { color: #7f8aa3; }
QPushButton#primary { background: #3d6cf0; color: #ffffff; font-size: 12pt; padding: 12px 18px; }
QPushButton#primary:hover { background: #5280ff; }
"""


class SettingsDialog(QDialog):
    def __init__(self, cfg: dict, parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self.setWindowTitle(t("settings_title"))
        self.setWindowIcon(app_icon())
        self.setMinimumWidth(460)
        self.setStyleSheet(SETTINGS_QSS)
        # содержимое в прокрутке: на невысоких экранах окно не влезает целиком
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.body = QWidget()
        self.body.setObjectName("body")
        self.scroll.setWidget(self.body)
        outer.addWidget(self.scroll)
        lay = QVBoxLayout(self.body)
        lay.setContentsMargins(24, 18, 24, 18)
        lay.setSpacing(5)

        def label(t: str) -> QLabel:
            l = QLabel(t)
            l.setObjectName("lbl")
            return l

        def field(value: str, hint: str, pw: bool = False) -> QLineEdit:
            e = QLineEdit(value)
            e.setPlaceholderText(hint)
            e.setMinimumHeight(40)
            if pw:
                e.setEchoMode(QLineEdit.EchoMode.Password)
            return e

        title = QLabel("✦ Screen AI")
        title.setObjectName("h1")
        lrow = QHBoxLayout()
        lrow.addWidget(title)
        lrow.addStretch()
        lgrp = QButtonGroup(self)
        for code, name in i18n.LANGS:
            rb = QRadioButton({"uk": "UA"}.get(code, code.upper()))
            rb.setToolTip(name)
            rb.setChecked(code == i18n.lang)
            rb.toggled.connect(lambda on, c=code: on and self._relang(c))
            lgrp.addButton(rb)
            lrow.addWidget(rb)
        lay.addLayout(lrow)

        how = t("how_hotkey", hk=hotkey_label(cur_hotkey(cfg)).replace("Meta", "Win" if sys.platform == "win32" else "Super")) if CAN_HOTKEY else t("how_wayland")
        info = QLabel(how)
        info.setObjectName("desc")
        info.setWordWrap(True)
        lay.addWidget(info)

        lay.addWidget(label(t("provider")))
        prov = QHBoxLayout()
        self.r_gem = QRadioButton(t("gemini_free"))
        self.r_cl = QRadioButton(t("claude_paid"))
        grp = QButtonGroup(self)
        grp.addButton(self.r_gem)
        grp.addButton(self.r_cl)
        (self.r_cl if cfg["provider"] == "claude" else self.r_gem).setChecked(True)
        prov.addWidget(self.r_gem)
        prov.addWidget(self.r_cl)
        prov.addStretch()
        lay.addLayout(prov)

        self.gem = QWidget()
        gl = QVBoxLayout(self.gem)
        gl.setContentsMargins(0, 0, 0, 0)
        gl.setSpacing(6)
        gl.addWidget(label(t("gemini_key")))
        self.gem_key = field(cfg["gemini_key"], t("key_hint"), pw=True)
        gl.addWidget(self.gem_key)
        self.check_btn = QPushButton(t("check_key"))
        self.check_btn.clicked.connect(self._check)
        self.check_btn.setMinimumHeight(40)
        krow = QHBoxLayout()
        krow.setSpacing(8)
        krow.addWidget(self.check_btn)
        get = QPushButton(t("get_key"))
        get.clicked.connect(lambda: QDesktopServices.openUrl(QUrl("https://aistudio.google.com/apikey")))
        get.setMinimumHeight(40)
        krow.addWidget(get)
        gl.addLayout(krow)
        gl.addWidget(label(t("gemini_model")))
        self.gem_model = field(cfg["gemini_model"], DEFAULTS["gemini_model"])
        gl.addWidget(self.gem_model)
        self.gem.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        lay.addWidget(self.gem)

        self.cl = QWidget()
        cl = QVBoxLayout(self.cl)
        cl.setContentsMargins(0, 0, 0, 0)
        cl.setSpacing(6)
        cl.addWidget(label(t("claude_key")))
        self.cl_key = field(cfg["claude_key"], "sk-ant-…", pw=True)
        cl.addWidget(self.cl_key)
        cl.addWidget(label(t("claude_model")))
        self.cl_model = field(cfg["claude_model"], DEFAULTS["claude_model"])
        cl.addWidget(self.cl_model)
        self.cl.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        lay.addWidget(self.cl)

        self.hk_edit = None
        if CAN_HOTKEY:  # на прочих Wayland (GNOME/KDE) клавишу назначают в настройках системы
            lay.addWidget(label(t("hotkey")))
            hrow = QHBoxLayout()
            hrow.setSpacing(8)
            self.hk_edit = QKeySequenceEdit(QKeySequence(hotkey_label(cur_hotkey(cfg))))
            self.hk_edit.setMaximumSequenceLength(1)
            self.hk_edit.setMinimumHeight(40)
            self.hk_edit.setToolTip(t("hotkey_hint"))
            hrow.addWidget(self.hk_edit, 1)
            reset = QPushButton("↺")
            reset.setToolTip(hotkey_label(HK_DEFAULT))
            reset.setMinimumHeight(40)
            reset.clicked.connect(lambda: self.hk_edit.setKeySequence(QKeySequence(hotkey_label(HK_DEFAULT))))
            hrow.addWidget(reset)
            lay.addLayout(hrow)
            self.hk_err = QLabel(t("hotkey_bad"))
            self.hk_err.setObjectName("lbl")
            self.hk_err.setStyleSheet("color: #ff8a80;")
            self.hk_err.hide()
            lay.addWidget(self.hk_err)

        lay.addWidget(label(t("answer_lang")))
        self.lang = field(cfg["language"], t("answer_lang_hint"))
        lay.addWidget(self.lang)
        lay.addWidget(label(t("extra")))
        self.extra = field(cfg["extra"], t("extra_hint"))
        lay.addWidget(self.extra)

        note = QLabel(f'{t("privacy_note")} <a style="color:#7fd1ff" href="{PRIVACY_URL}">{t("privacy")}</a>')
        note.setObjectName("lbl")
        note.setOpenExternalLinks(True)
        note.setWordWrap(True)
        lay.addWidget(note)

        lay.addSpacing(4)
        ok = QPushButton(t("save"))
        ok.setObjectName("primary")
        ok.setDefault(True)
        ok.setMinimumHeight(46)
        ok.setCursor(Qt.CursorShape.PointingHandCursor)
        ok.clicked.connect(self.accept)
        lay.addWidget(ok)

        self.r_gem.toggled.connect(self._toggle)
        self._toggle()

    def _toggle(self):
        self.gem.setVisible(self.r_gem.isChecked())
        self.cl.setVisible(self.r_cl.isChecked())
        self._fit()

    def _fit(self):
        # размеры полей известны только после применения стиля — пересчитываем раскладку
        for w in (self.gem, self.cl):
            w.layout().invalidate()
            w.updateGeometry()
        self.body.layout().invalidate()
        self.body.layout().activate()
        h = self.body.sizeHint().height()
        scr = (self.screen() or QGuiApplication.primaryScreen()).availableGeometry()
        self.resize(max(460, self.body.sizeHint().width() + 12), min(h, scr.height() - 60))

    def showEvent(self, e):
        super().showEvent(e)
        QTimer.singleShot(0, self._fit)

    def _check(self):
        key = ai.clean_key(self.gem_key.text())
        self.gem_key.setText(key)
        self.check_btn.setText(t("checking"))
        self.check_btn.setEnabled(False)
        res = ai.check_gemini_key(key)  # короткий запрос; окно настроек и так модальное
        self.check_btn.setText(t("check_key"))
        self.check_btn.setEnabled(True)
        QMessageBox.information(self, t("gemini_key"), res)

    def _relang(self, code: str):
        if code == i18n.lang:
            return
        self._store()
        i18n.lang = self.cfg["ui_lang"] = code
        save_config(self.cfg)
        self.done(RELANG)

    def accept(self):
        if self.hk_edit is not None:
            hk = qt_to_pynput(self.hk_edit.keySequence().toString(QKeySequence.SequenceFormat.PortableText))
            if not hk:
                self.hk_err.show()
                self._fit()
                return
            self.old_hotkey = cur_hotkey(self.cfg)
            self.cfg[HK_KEY] = hk
        self._store()
        save_config(self.cfg)
        super().accept()

    def _store(self):
        c = self.cfg
        c["provider"] = "claude" if self.r_cl.isChecked() else "gemini"
        c["gemini_key"] = ai.clean_key(self.gem_key.text())
        c["gemini_model"] = self.gem_model.text().strip() or DEFAULTS["gemini_model"]
        c["claude_key"] = ai.clean_key(self.cl_key.text())
        c["claude_model"] = self.cl_model.text().strip() or DEFAULTS["claude_model"]
        c["language"] = self.lang.text().strip()
        c["extra"] = self.extra.text()


# ───── Приложение ─────

class Bridge(QObject):
    """Сигналы из фоновых потоков (ответ ИИ, горячая клавиша) в UI-поток."""
    answered = Signal(int, str)
    hotkey = Signal()


class App:
    def __init__(self, qapp: QApplication):
        self.qapp = qapp
        self.cfg = load_config()
        i18n.lang = self.cfg.get("ui_lang") or "en"
        self.chat: ai.Chat | None = None
        self.busy = False
        self.gen = 0  # номер скана: ответы старых сканов игнорируем
        self.bridge = Bridge()
        self.bridge.answered.connect(self._on_answer)
        self.bridge.hotkey.connect(self.scan)

        self.overlay = Overlay(self.cfg)
        self.overlay.rescan.connect(self.scan)
        self.overlay.follow_up.connect(self.follow_up)

        self.server = QLocalServer()
        QLocalServer.removeServer(SOCKET_NAME)
        self.server.listen(SOCKET_NAME)
        self.server.newConnection.connect(self._on_ipc)

        self.tray = None
        if QSystemTrayIcon.isSystemTrayAvailable():
            self.tray = QSystemTrayIcon(app_icon())
            self.tray.setToolTip("Screen AI")
            menu = QMenu()
            self._acts = []
            for key, fn in [("tray_scan", self.scan), ("tray_settings", self.settings), ("tray_quit", qapp.quit)]:
                act = QAction(t(key), menu)
                act.triggered.connect(fn)
                menu.addAction(act)
                self._acts.append((act, key))
            self.tray.setContextMenu(menu)
            self.tray.activated.connect(
                lambda r: self.scan() if r == QSystemTrayIcon.ActivationReason.Trigger else None)
            self.tray.show()
            self._menu = menu

        self._start_hotkey()

    def _start_hotkey(self, old: str | None = None):
        if IS_HYPR:
            try:
                hypr_bind(cur_hotkey(self.cfg), old)
            except Exception as e:  # noqa: BLE001
                print(f"hyprctl: {e}", file=sys.stderr)
            return
        if IS_WAYLAND:
            return  # GNOME/KDE: клавишу задают в настройках системы на команду screenai --scan
        try:
            from pynput import keyboard
            if getattr(self, "_hk", None):
                self._hk.stop()
            self._hk = keyboard.GlobalHotKeys({cur_hotkey(self.cfg): self.bridge.hotkey.emit})
            self._hk.daemon = True
            self._hk.start()
        except Exception as e:  # noqa: BLE001
            print(f"Горячая клавиша недоступна: {e}", file=sys.stderr)

    def _on_ipc(self):
        sock = self.server.nextPendingConnection()
        def read():
            cmd = bytes(sock.readAll().data()).decode().strip()
            if cmd == "scan":
                self.scan()
            elif cmd == "settings":
                self.settings()
            sock.disconnectFromServer()
        sock.readyRead.connect(read)

    def settings(self) -> bool:
        while True:
            dlg = SettingsDialog(self.cfg)
            r = dlg.exec()
            if r != RELANG:
                if r == QDialog.DialogCode.Accepted:
                    self._start_hotkey(getattr(dlg, "old_hotkey", None))
                return r == QDialog.DialogCode.Accepted
            self.overlay.retranslate()
            for act, key in getattr(self, "_acts", []):
                act.setText(t(key))

    def _disclosure(self) -> bool:
        if self.cfg.get("disclosure_accepted"):
            return True
        provider = "Anthropic Claude" if self.cfg["provider"] == "claude" else "Google Gemini"
        box = QMessageBox()
        box.setWindowTitle(t("disc_title"))
        box.setIcon(QMessageBox.Icon.Information)
        box.setText(t("disc_text", provider=provider))
        yes = box.addButton(t("agree"), QMessageBox.ButtonRole.AcceptRole)
        box.addButton(t("cancel"), QMessageBox.ButtonRole.RejectRole)
        box.exec()
        if box.clickedButton() is not yes:
            return False
        self.cfg["disclosure_accepted"] = True
        save_config(self.cfg)
        return True

    def _key_missing(self) -> bool:
        return not (self.cfg["claude_key"] if self.cfg["provider"] == "claude" else self.cfg["gemini_key"])

    def scan(self):
        if self._key_missing() and not self.settings():
            return
        if self._key_missing() or not self._disclosure():
            return
        # Окно не прячем (чтобы не мигало и не прыгало) — на снимке закрашиваем его область
        QTimer.singleShot(0, self._capture)

    def _overlay_rect(self):
        """Где окно ответа на рабочем столе (логические координаты) или None."""
        if not self.overlay.isVisible():
            return None
        if self.overlay.hypr:
            win, _ = _hypr_overlay()
            return (win["at"][0], win["at"][1], win["size"][0], win["size"][1]) if win else None
        if IS_WAYLAND:
            return None
        g = self.overlay.frameGeometry()
        return g.x(), g.y(), g.width(), g.height()

    def _capture(self):
        try:
            img, x0, y0, scale = grab_screen()
            r = self._overlay_rect()
            if r:
                if not self.overlay.hypr and self.overlay.screen():
                    scale = self.overlay.screen().devicePixelRatio()
                p = QPainter(img)
                p.fillRect(int((r[0] - x0) * scale), int((r[1] - y0) * scale),
                           int(r[2] * scale), int(r[3] * scale), QColor(30, 30, 30))
                p.end()
            b64 = to_jpeg_b64(img)
        except Exception as e:  # noqa: BLE001
            self.overlay.show_text("✦ Screen AI", t("shot_failed", e=e))
            return
        self.chat = ai.Chat(b64)
        self._run(None, t("looking"))

    def follow_up(self, q: str):
        if not self.chat or self.busy:
            return
        self.overlay.show_text("✦ Screen AI", self._history_md() + f"\n\n**{t('you')}:** {q}\n\n" + t("thinking"))
        self._run(q, None)

    def _run(self, question: str | None, placeholder: str | None):
        self.gen += 1
        gen, chat, cfg = self.gen, self.chat, dict(self.cfg)
        self.busy = True
        if placeholder:
            self.overlay.show_text("✦ Screen AI", placeholder)
        threading.Thread(target=lambda: self.bridge.answered.emit(gen, ai.ask(cfg, chat, question)),
                         daemon=True).start()

    def _history_md(self) -> str:
        out = []
        for i, (user, text) in enumerate(self.chat.turns if self.chat else []):
            if user and i == 0:
                continue  # первый «вопрос» — служебный
            out.append(f"**{t('you')}:** {text}" if user else text)
        return "\n\n---\n\n".join(out)

    def _on_answer(self, gen: int, text: str):
        if gen != self.gen:
            return
        self.busy = False
        hist = self._history_md()
        failed = text.startswith(("❌", "⏳", "⚠️"))
        body = (hist + "\n\n---\n\n" + text) if failed and hist else (hist or text)
        model = self.chat.model if self.chat and not failed else ""
        self.overlay.show_text(f"✦ Screen AI · {model}" if model else "✦ Screen AI", body)


def _send_to_running(cmd: str) -> bool:
    s = QLocalSocket()
    s.connectToServer(SOCKET_NAME)
    if not s.waitForConnected(500):
        return False
    s.write(cmd.encode())
    s.flush()
    s.waitForBytesWritten(500)
    s.disconnectFromServer()
    return True


def main():
    args = sys.argv[1:]
    cmd = "scan" if "--scan" in args else "settings" if "--settings" in args else None

    QGuiApplication.setDesktopFileName(APP_ID)  # app_id/class для правил окон
    qapp = QApplication(sys.argv)
    qapp.setApplicationName("Screen AI")
    qapp.setQuitOnLastWindowClosed(False)
    qapp.setWindowIcon(app_icon())

    if _send_to_running(cmd or "settings"):
        return  # уже запущено — передали команду

    app = App(qapp)
    if cmd == "scan":
        QTimer.singleShot(0, app.scan)
    elif cmd == "settings" or app._key_missing() or not app.tray:
        QTimer.singleShot(0, app.settings)
    sys.exit(qapp.exec())


if __name__ == "__main__":
    main()
