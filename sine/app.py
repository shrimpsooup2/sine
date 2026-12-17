"""Sine: the desktop buddy window, tray icon, settings and @sine hotword."""
import ctypes
import html
import math
import os
import random
import sys
import threading
import time
import winreg
from pathlib import Path

from PySide6.QtCore import QObject, QPoint, QPointF, QRect, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (
    QAction, QActionGroup, QColor, QFont, QFontMetrics, QIcon, QPainter, QPainterPath, QPen, QPixmap,
)
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileSystemModel,
    QFormLayout, QHBoxLayout, QInputDialog, QLabel, QLineEdit, QListView, QMenu, QMessageBox, QPlainTextEdit,
    QPushButton, QSpinBox, QSystemTrayIcon, QTextBrowser, QToolButton, QVBoxLayout, QWidget,
)

from . import chatgpt, config, providers, tools
from .agent import Agent
from .login import KeyRow
from .wizard import SetupWizard

IDLE, PROMPT, THINKING, REPLY = "idle", "prompt", "thinking", "reply"
PEEK = "peek"  # still working; the sine mouth is opened to show what it's doing
PEEK_MAX_TEXT_H = 220
EFFORT_LABELS = {
    "low": "Low: quick, up to 6 steps",
    "medium": "Medium: up to 15 steps",
    "high": "High: thinks first, up to 30 steps (slower)",
}
KEYLESS_PRESETS = {"Ollama (local)", "LM Studio (local)"}

# Body sizes (logical px), proportions taken from the sketches.
IDLE_W, IDLE_H = 230, 56
THINK_W, THINK_H = 240, 62
PROMPT_W, PROMPT_H = 236, 64
REPLY_W = 380
REPLY_TOP = 40                    # where the mouth box starts inside the reply body
REPLY_MAX_TEXT_H = 300
BUBBLE_W = 290                    # prompt speech bubble
BUBBLE_MAX_LINES = 7
BUBBLE_GAP = 30                   # between bubble and ear (the tail spans it)
FOLDER_PANEL_H = 250
IMAGE_PANEL_MAX_H = 300
PAD = 10                          # transparent margin around everything (overshooting strokes)

INK = QColor(20, 20, 20)
PAPER = QColor(255, 255, 255)
HAND_FONT = "Segoe Print"
TEXT_FONT = "Segoe UI"

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
ENTRY = Path(__file__).resolve().parent.parent / "sine.pyw"


# ------------------------------------------------------------------ hand-drawn shapes
def jittered_line(pts, rng, amp=0.7, step=14.0):
    """Subdivide a polyline and nudge every point a little (deterministic for a given rng)."""
    out = []
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        n = max(1, int(math.hypot(x1 - x0, y1 - y0) / step))
        for i in range(n):
            t = i / n
            out.append((x0 + (x1 - x0) * t + rng.uniform(-amp, amp), y0 + (y1 - y0) * t + rng.uniform(-amp, amp)))
    out.append((pts[-1][0] + rng.uniform(-amp, amp), pts[-1][1] + rng.uniform(-amp, amp)))
    return out


def path_through(pts, close=False) -> QPainterPath:
    path = QPainterPath(QPointF(*pts[0]))
    for p in pts[1:]:
        path.lineTo(QPointF(*p))
    if close:
        path.closeSubpath()
    return path


def sketch_box(r: QRectF, rng, skew=5.0, bow=3.5):
    """An imperfect quadrilateral: crooked corners, slightly bowed edges, wobbly strokes.

    Returns (outline path, list of little corner-overshoot strokes)."""
    c = [
        (r.left() + rng.uniform(-skew, skew), r.top() + rng.uniform(-skew, skew)),
        (r.right() + rng.uniform(-skew, skew), r.top() + rng.uniform(-skew, skew)),
        (r.right() + rng.uniform(-skew, skew), r.bottom() + rng.uniform(-skew, skew)),
        (r.left() + rng.uniform(-skew, skew), r.bottom() + rng.uniform(-skew, skew)),
    ]
    pts = []
    for (x0, y0), (x1, y1) in zip(c, c[1:] + c[:1]):
        length = math.hypot(x1 - x0, y1 - y0)
        nx, ny = (y1 - y0) / length, -(x1 - x0) / length  # outward-ish normal
        b = rng.uniform(-bow, bow)
        kink_at, kink = rng.uniform(0.2, 0.8), rng.uniform(-1.5, 1.5)
        n = max(2, int(length / 14))
        for i in range(n):
            t = i / n
            off = b * math.sin(math.pi * t) + kink * math.exp(-((t - kink_at) * 9) ** 2)
            pts.append((x0 + (x1 - x0) * t + nx * off + rng.uniform(-0.6, 0.6),
                        y0 + (y1 - y0) * t + ny * off + rng.uniform(-0.6, 0.6)))
    overshoots = []
    for i in rng.sample(range(4), rng.choice((0, 1, 1, 2))):  # a stroke running past a corner
        (px, py), (cx, cy) = c[i - 1], c[i]
        d = math.hypot(cx - px, cy - py)
        k = rng.uniform(3, 8) / d
        overshoots.append(((cx, cy), (cx + (cx - px) * k, cy + (cy - py) * k)))
    return path_through(pts, close=True), overshoots


def sketch_bubble(r: QRectF, rng):
    """A rough rounded speech bubble outline."""
    pts = []
    cx, cy, rx, ry = r.center().x(), r.center().y(), r.width() / 2, r.height() / 2
    n = 48
    phase = rng.uniform(0, math.tau)
    for i in range(n):
        a = i * math.tau / n
        # superellipse (boxy-round) with a little lumpiness
        ca, sa = math.cos(a), math.sin(a)
        ex = math.copysign(abs(ca) ** 0.45, ca)
        ey = math.copysign(abs(sa) ** 0.45, sa)
        lump = 1 + 0.012 * math.sin(3 * a + phase) + rng.uniform(-0.004, 0.004)
        pts.append((cx + rx * ex * lump, cy + ry * ey * lump))
    return path_through(pts, close=True)


# ------------------------------------------------------------------ windows helpers
def force_foreground(hwnd: int) -> None:
    """Windows blocks focus stealing; attach to the foreground thread's input to get it."""
    u = ctypes.windll.user32
    fg = u.GetForegroundWindow()
    fg_tid = u.GetWindowThreadProcessId(fg, None)
    me = ctypes.windll.kernel32.GetCurrentThreadId()
    if fg_tid != me:
        u.AttachThreadInput(me, fg_tid, True)
    u.BringWindowToTop(hwnd)
    u.SetForegroundWindow(hwnd)
    if fg_tid != me:
        u.AttachThreadInput(me, fg_tid, False)


def startup_enabled() -> bool:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            winreg.QueryValueEx(k, "Sine")
            return True
    except OSError:
        return False


def set_startup(on: bool) -> None:
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if on:
            pyw = Path(sys.executable).with_name("pythonw.exe")
            winreg.SetValueEx(k, "Sine", 0, winreg.REG_SZ, f'"{pyw}" "{ENTRY}"')
        else:
            try:
                winreg.DeleteValue(k, "Sine")
            except OSError:
                pass


# ------------------------------------------------------------------ worker bridge
class Bridge(QObject):
    activity = Signal()
    done = Signal(str)
    failed = Signal(str)
    confirm_req = Signal(str, object)
    panel = Signal(str, str)
    hotword = Signal()
    models_ready = Signal(str, object)  # preset, [model names]


# ------------------------------------------------------------------ panels shown in the reply mouth
PANEL_STYLE = (
    "QListView{background:transparent;border:none;color:#141414}"
    "QListView::item:selected{background:#e6e6e6;color:#141414}"
    "QToolButton{border:none;color:#141414;padding:0 4px}"
    "QToolButton:hover{text-decoration:underline}"
    "QLabel{color:#555}"
    "QScrollBar:vertical{width:6px;background:transparent}"
    "QScrollBar::handle:vertical{background:#999;border-radius:3px;min-height:20px}"
    "QScrollBar::add-line,QScrollBar::sub-line{height:0}"
)


class FolderPanel(QWidget):
    """A little file browser: double-click to open/enter, drag files out to anywhere."""

    def __init__(self, parent, path: str):
        super().__init__(parent)
        self.setStyleSheet(PANEL_STYLE)
        self.setFont(QFont(TEXT_FONT, 9))
        v = QVBoxLayout(self)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(2)
        head = QHBoxLayout()
        up = QToolButton(text="‹ up")
        up.clicked.connect(self.go_up)
        self.where = QLabel()
        explorer = QToolButton(text="open")
        explorer.clicked.connect(lambda: os.startfile(self.path))
        head.addWidget(up)
        head.addWidget(self.where, 1)
        head.addWidget(explorer)
        v.addLayout(head)
        self.model = QFileSystemModel(self)
        self.view = QListView()
        self.view.setModel(self.model)
        self.view.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.view.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.view.setDragEnabled(True)
        self.view.setDragDropMode(QAbstractItemView.DragOnly)
        self.view.doubleClicked.connect(self.activate)
        v.addWidget(self.view, 1)
        self.go(path)

    def go(self, path: str):
        self.path = str(Path(path))
        self.view.setRootIndex(self.model.setRootPath(self.path))
        self.where.setText(QFontMetrics(self.where.font()).elidedText(self.path, Qt.ElideMiddle, 250))
        self.where.setToolTip(self.path)

    def go_up(self):
        parent = Path(self.path).parent
        if parent != Path(self.path):
            self.go(str(parent))

    def activate(self, index):
        p = self.model.filePath(index)
        if self.model.isDir(index):
            self.go(p)
        else:
            os.startfile(p)


class ImagePanel(QLabel):
    def __init__(self, parent, path: str, width: int):
        super().__init__(parent)
        self.path = path
        pm = QPixmap(path)
        if pm.width() > width or pm.height() > IMAGE_PANEL_MAX_H:
            pm = pm.scaled(width, IMAGE_PANEL_MAX_H, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        self.setPixmap(pm)
        self.setAlignment(Qt.AlignCenter)
        self.panel_h = max(20, pm.height())

    def mouseDoubleClickEvent(self, _):
        os.startfile(self.path)


# ------------------------------------------------------------------ hotword
class HotwordListener:
    """Watches typing system-wide; fires when the hotword (default '@sine') is typed."""

    def __init__(self, bridge: Bridge, get_word):
        from pynput import keyboard

        self.kb = keyboard
        self.bridge = bridge
        self.get_word = get_word
        self.buf = ""
        self.passthrough = {keyboard.Key.shift, keyboard.Key.shift_r, keyboard.Key.alt_gr, keyboard.Key.caps_lock}
        self.listener = keyboard.Listener(on_press=self.on_press)
        self.listener.daemon = True
        self.listener.start()

    def on_press(self, key):
        ch = getattr(key, "char", None)
        if ch:
            self.buf = (self.buf + ch)[-32:]
            word = self.get_word().lower()
            if word and self.buf.lower().endswith(word):
                self.buf = ""
                self.bridge.hotword.emit()
        elif key == self.kb.Key.backspace:
            self.buf = self.buf[:-1]
        elif key not in self.passthrough:
            self.buf = ""

    def erase(self, n: int) -> None:
        c = self.kb.Controller()
        for _ in range(n):
            c.tap(self.kb.Key.backspace)


# ------------------------------------------------------------------ the buddy
class Sine(QWidget):
    def __init__(self):
        super().__init__(None, Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setWindowTitle("Sine")
        self.cfg = config.load()
        self.state = IDLE
        self.peek_timer = QTimer(self, singleShot=True, timeout=self.toggle_peek)
        self.swallow_release = False  # the release that follows a double-click isn't a click
        self.attachments: list[str] = []  # files dropped on Sine for the next request
        self.catching = False             # a file drag is hovering over Sine
        self.opened_for_drag = False
        self.model_cache: dict[str, list[str]] = {}
        self.fetching_models: set[str] = set()
        self._model_menu: QMenu | None = None
        self.t0 = time.time()
        self.shape_seed = 1
        self.face = {}
        self.next_face = 0.0
        self.blink_until = 0.0
        self.next_blink = time.time() + 3
        self.hovered = False
        self.drag_from: QPoint | None = None
        self.dragging = False
        self.reply_deadline = 0.0
        self.reply_text_h = 0
        self.panel: QWidget | None = None
        self.pending_panel: tuple[str, str] | None = None
        self.bubble_lines = 1
        self.bubble_side = "left"   # where the prompt bubble sits: left/right/above/below
        self.ear_side = "left"
        self.busy = False
        self.origin = QPointF()          # screen position of the window's top-left
        self.rects: dict[str, QRectF] = {}

        self.bridge = Bridge()
        self.bridge.activity.connect(self.on_activity)
        self.bridge.done.connect(self.on_done)
        self.bridge.failed.connect(self.on_failed)
        self.bridge.confirm_req.connect(self.on_confirm)
        self.bridge.hotword.connect(self.on_hotword)
        self.bridge.panel.connect(self.on_panel)
        self.bridge.models_ready.connect(self.on_models_ready)
        self.agent = Agent(lambda: dict(self.cfg), self.bridge.activity.emit, self.confirm_from_worker,
                           self.bridge.panel.emit)

        self.entry = QPlainTextEdit(self)
        self.entry.setFont(QFont(HAND_FONT, 10))
        self.entry.setPlaceholderText("what should i do?")
        self.entry.setFrameShape(QPlainTextEdit.NoFrame)
        self.entry.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.entry.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.entry.setStyleSheet("QPlainTextEdit{background:transparent;color:#141414;border:none}")
        self.entry.document().setDocumentMargin(0)
        self.entry.textChanged.connect(self.on_entry_changed)
        self.entry.installEventFilter(self)
        self.entry.setAcceptDrops(False)  # drops go to Sine itself (as attachments)
        self.entry.hide()

        self.attach_label = QLabel(self)
        self.attach_label.setFont(QFont(TEXT_FONT, 9))
        self.attach_label.setStyleSheet("QLabel{color:#555;background:transparent}")
        self.attach_label.linkActivated.connect(lambda _: self.clear_attachments())
        self.attach_label.hide()
        self.setAcceptDrops(True)

        self.reply = QTextBrowser(self)
        self.reply.setOpenExternalLinks(True)
        self.reply.setFrameShape(QTextBrowser.NoFrame)
        self.reply.setFont(QFont(TEXT_FONT, 10))
        self.reply.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.reply.setStyleSheet(
            "QTextBrowser{background:transparent;color:#141414;border:none}"
            "QScrollBar:vertical{width:6px;background:transparent}"
            "QScrollBar::handle:vertical{background:#999;border-radius:3px;min-height:20px}"
            "QScrollBar::add-line,QScrollBar::sub-line{height:0}"
        )
        self.reply.viewport().installEventFilter(self)
        self.reply.setAcceptDrops(False)
        self.reply.hide()

        self.tick = QTimer(self, interval=33, timeout=self.on_tick)
        self.tick.start()

        self.anchor = self.default_anchor()   # screen position of the body's top-left
        self.new_face()
        self.relayout()
        self.make_tray()
        try:
            self.hot = HotwordListener(self.bridge, lambda: self.cfg.get("hotword", "@sine"))
        except Exception as e:  # keyboard hook unavailable
            self.hot = None
            print("hotword disabled:", e, file=sys.stderr)

    # ---------------------------------------------------------------- look
    def reshape(self):
        """New imperfect box outline. Happens on every visible change, not continuously."""
        self.shape_seed = random.getrandbits(32)

    def new_face(self):
        r = random.Random()
        kind = r.choices(["tilt", "flat", "smile", "wiggle", "smirk"], weights=[4, 2, 2, 1.5, 1])[0]
        self.face = {
            "kind": kind,
            "x0": r.uniform(0.07, 0.13), "x1": r.uniform(0.8, 0.9),
            "y": r.uniform(0.6, 0.68),
            "tilt": r.uniform(0.03, 0.11) if kind == "tilt" else r.uniform(-0.02, 0.02),
            "bend": r.uniform(-2.5, 2.5),
            "eyes": [(r.uniform(0.32, 0.38), r.uniform(0.3, 0.38)), (r.uniform(0.54, 0.6), r.uniform(0.33, 0.42))],
            # thinking wave: a few detuned sines so it never looks like a perfect one
            "k": [r.uniform(8, 11), r.uniform(15, 21), r.uniform(3, 5)],
            "w": [r.uniform(1.8, 2.6), -r.uniform(2.6, 3.6), r.uniform(0.8, 1.4)],
            "p": [r.uniform(0, math.tau) for _ in range(3)],
        }
        self.reshape()

    # ---------------------------------------------------------------- geometry
    def default_anchor(self) -> QPointF:
        x, y = self.cfg.get("x"), self.cfg.get("y")
        if x is not None and y is not None and QApplication.screenAt(QPoint(int(x) + 20, int(y) + 20)):
            return QPointF(x, y)
        g = QApplication.primaryScreen().availableGeometry()
        return QPointF(g.right() - IDLE_W - 60, g.bottom() - IDLE_H - 80)

    def body_size(self) -> tuple[float, float]:
        if self.state == PROMPT:
            return PROMPT_W, PROMPT_H
        if self.state == THINKING:
            return THINK_W, THINK_H
        if self.state == REPLY:
            return REPLY_W, REPLY_TOP + self.reply_text_h + self.panel_h() + 26
        if self.state == PEEK:
            return REPLY_W, REPLY_TOP + self.reply_text_h + 30
        return IDLE_W, IDLE_H

    def panel_h(self) -> int:
        if not self.panel:
            return 0
        h = self.panel.panel_h if isinstance(self.panel, ImagePanel) else FOLDER_PANEL_H
        return h + (8 if self.reply_text_h else 0)

    def bubble_text_h(self) -> float:
        return QFontMetrics(self.entry.font()).lineSpacing() * self.bubble_lines

    def attach_h(self) -> int:
        return QFontMetrics(self.attach_label.font()).height() + 4 if self.attachments else 0

    def compute_rects(self) -> dict[str, QRectF]:
        """Everything in screen coordinates."""
        w, h = self.body_size()
        scr = QApplication.screenAt(self.anchor.toPoint() + QPoint(10, 10)) or QApplication.primaryScreen()
        g = QRectF(scr.availableGeometry())
        body = QRectF(self.anchor, QPointF(self.anchor.x() + w, self.anchor.y() + h))
        if not self.dragging:  # keep it on screen as it grows; the saved anchor stays put
            body.moveLeft(max(g.left() + 6, min(body.left(), g.right() - w - 8)))
            body.moveTop(max(g.top() + 6, min(body.top(), g.bottom() - h - 8)))
        rects = {"body": body}
        if self.state == PROMPT:
            rects.update(self.place_bubble(body, g))
        return rects

    def place_bubble(self, body: QRectF, g: QRectF) -> dict[str, QRectF]:
        """Put the prompt bubble toward the open part of the screen; the ear faces it."""
        bh = self.bubble_text_h() + 30 + self.attach_h()
        toward_left = body.center().x() > g.center().x()
        lower_half = body.center().y() > g.center().y()
        # sit a little above when Sine is low on screen, a little below when high
        lift = -0.35 * bh if lower_half else 0.35 * bh

        def ear_rect(side):
            x = body.left() - 37 if side == "left" else body.right() - 3
            return QRectF(x, body.center().y() - 27, 40, 52)

        def clamp_y(r: QRectF):
            r.moveTop(max(g.top() + 6, min(r.top(), g.bottom() - r.height() - 6)))
            return r

        def clamp_x(r: QRectF):
            r.moveLeft(max(g.left() + 6, min(r.left(), g.right() - r.width() - 6)))
            return r

        candidates = []
        for side in (("left", "right") if toward_left else ("right", "left")):
            ear = ear_rect(side)
            x = ear.left() - BUBBLE_GAP - BUBBLE_W if side == "left" else ear.right() + BUBBLE_GAP
            b = clamp_y(QRectF(x, ear.center().y() - bh / 2 + lift, BUBBLE_W, bh))
            candidates.append((side, side, ear, b))
        ear_side = "left" if toward_left else "right"
        ear = ear_rect(ear_side)
        shift = -BUBBLE_W * 0.6 if toward_left else -BUBBLE_W * 0.4
        above = clamp_x(QRectF(ear.center().x() + shift, body.top() - BUBBLE_GAP - bh, BUBBLE_W, bh))
        below = clamp_x(QRectF(ear.center().x() + shift, body.bottom() + BUBBLE_GAP, BUBBLE_W, bh))
        vertical = [("above", ear_side, ear, above), ("below", ear_side, ear, below)]
        candidates += vertical if lower_half else vertical[::-1]
        for side, es, ear, b in candidates:
            if g.contains(b.adjusted(-4, -4, 4, 4)):
                break
        self.bubble_side, self.ear_side = side, es
        return {"ear": ear, "bubble": b}

    def relayout(self):
        self.rects = self.compute_rects()
        box = QRectF()
        for r in self.rects.values():
            box = box.united(r)
        box = box.adjusted(-PAD, -PAD, PAD, PAD).toAlignedRect()
        self.origin = QPointF(box.topLeft())
        self.setGeometry(box)
        if self.state == PROMPT:
            b = self.local(self.rects["bubble"])
            ah = self.attach_h()
            self.attach_label.setGeometry(int(b.left() + 18), int(b.top() + 12), int(b.width() - 36), ah)
            self.entry.setGeometry(QRect(int(b.left() + 18), int(b.top() + 14 + ah), int(b.width() - 36),
                                         int(self.bubble_text_h() + 4)))
        if self.state in (REPLY, PEEK):
            b = self.local(self.rects["body"])
            x, y, w = int(b.left() + 22), int(b.top() + REPLY_TOP + 10), int(b.width() - 44)
            self.reply.setVisible(self.reply_text_h > 0)
            self.reply.setGeometry(x, y, w, self.reply_text_h)
            if self.panel:
                gap = 8 if self.reply_text_h else 0
                self.panel.setGeometry(x, y + self.reply_text_h + gap, w, self.panel_h() - gap)
                self.panel.show()
        self.update()

    def local(self, r: QRectF) -> QRectF:
        return r.translated(-self.origin)

    def set_state(self, s: str):
        self.state = s
        self.entry.setVisible(s == PROMPT)
        self.attach_label.setVisible(s == PROMPT and bool(self.attachments))
        self.reply.setVisible(s in (REPLY, PEEK))
        if s != REPLY and self.panel:
            self.panel.deleteLater()
            self.panel = None
        self.new_face()
        self.relayout()

    # ---------------------------------------------------------------- painting
    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.translate(-self.origin)
        rng = random.Random(self.shape_seed)
        pen = QPen(INK, 2.2, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
        p.setPen(pen)
        b = self.rects["body"]
        w, h, x0, y0 = b.width(), b.height(), b.left(), b.top()
        f = self.face

        if self.state == PROMPT:
            self.paint_bubble(p, rng)
            self.paint_ear(p, rng)

        outline, overs = sketch_box(b, rng)
        p.setBrush(PAPER)
        p.drawPath(outline)
        for a, c in overs:
            p.drawLine(QPointF(*a), QPointF(*c))

        def eye(fx, fy):
            ex, ey = x0 + fx * w, y0 + fy * h
            p.setBrush(INK)
            if time.time() < self.blink_until:
                p.drawLine(QPointF(ex - 3, ey), QPointF(ex + 3, ey))
            else:
                p.drawEllipse(QPointF(ex, ey), 2.3, 2.3)

        def mouth(pts, amp=0.6):
            p.setBrush(Qt.NoBrush)
            p.drawPath(path_through(jittered_line(pts, rng, amp)))

        xa, xb = x0 + f["x0"] * w, x0 + f["x1"] * w
        if self.state == IDLE:
            for ex, ey in f["eyes"]:
                eye(ex, ey)
            my = y0 + f["y"] * h
            dy = f["tilt"] * h
            kind = f["kind"]
            pts = []
            for i in range(25):
                u = i / 24
                y = my + dy * u + f["bend"] * math.sin(math.pi * u)
                if kind == "smile":
                    y += 4 * math.sin(math.pi * u)
                elif kind == "wiggle":
                    y += 1.6 * math.sin(u * 14 + f["p"][0]) * math.sin(math.pi * u)
                elif kind == "smirk":
                    y -= 5 * max(0.0, u - 0.7) / 0.3
                pts.append((xa + (xb - xa) * u, y))
            mouth(pts)
        elif self.state == THINKING:
            eye(0.33, 0.42)
            eye(0.6, 0.47)
            t = time.time() - self.t0
            mouth(self.sine_line(xa, xb, y0 + 0.74 * h, t), 0.35)
        elif self.state == PEEK:  # the same sine mouth, opened up around what it's doing
            eye(0.36, 16 / h)
            eye(0.6, 19 / h)
            t = time.time() - self.t0
            l, r = x0 + 14, x0 + w - 14
            top = self.sine_line(l, r, y0 + REPLY_TOP, t, ends=0.45)
            bottom = self.sine_line(l, r, y0 + h - 16, t + 1.7, ends=0.45, flip=True)
            p.setBrush(PAPER)
            p.drawPath(path_through(jittered_line(top + bottom[::-1], rng, 0.3, step=6), close=True))
        elif self.state == PROMPT and self.catching:  # a file is hovering: wide eyes, mouth open to catch it
            p.setBrush(INK)
            p.drawEllipse(QPointF(x0 + 0.36 * w, y0 + 0.3 * h), 3.4, 3.4)
            p.drawEllipse(QPointF(x0 + 0.6 * w, y0 + 0.3 * h), 3.4, 3.4)
            gulp, _ = sketch_box(QRectF(x0 + 0.38 * w, y0 + 0.5 * h, 0.2 * w, 0.32 * h), rng, 2.0, 1.5)
            p.setBrush(PAPER)
            p.drawPath(gulp)
        elif self.state == PROMPT:  # eyes glance toward the ear / bubble
            ex = 0.2 if self.ear_side == "left" else 0.55
            eye(ex + rng.uniform(-0.01, 0.01), 0.42)
            eye(ex + 0.25 + rng.uniform(-0.01, 0.01), 0.42)
            mouth([(x0 + 0.08 * w, y0 + 0.72 * h), (x0 + 0.86 * w, y0 + 0.73 * h)])
        elif self.state == REPLY:
            eye(0.38, 18 / h)
            eye(0.62, 20 / h)
            inner, _ = sketch_box(QRectF(x0 + 14, y0 + REPLY_TOP, w - 28, h - REPLY_TOP - 14), rng, 2.5, 1.5)
            p.setBrush(PAPER)
            p.drawPath(inner)
        p.end()

    def sine_line(self, xa, xb, my, t, ends=0.0, flip=False):
        """Sine's wavy mouth: a few detuned, drifting sines so it never looks like a perfect one.

        ends: how much the wave still moves at the two ends (0 = pinned like the closed mouth)."""
        f = self.face
        amp = 3.6 + 1.6 * math.sin(0.9 * t + f["p"][1]) + 0.8 * math.sin(2.3 * t)
        k, wv, ph = f["k"], f["w"], f["p"]
        sign = -1 if flip else 1
        pts = []
        for i in range(49):
            u = i / 48
            env = ends + (1 - ends) * math.sin(math.pi * u) ** 0.6
            y = (math.sin(u * k[0] + wv[0] * t + ph[0])
                 + 0.45 * math.sin(u * k[1] + wv[1] * t + ph[1])
                 + 0.35 * math.sin(u * k[2] + wv[2] * t + ph[2]))
            pts.append((xa + (xb - xa) * u, my + sign * amp * env * y))
        return pts

    def paint_ear(self, p: QPainter, rng):
        b = self.rects["body"]
        p.save()
        if self.ear_side == "right":  # same ear, mirrored around the body's centre
            p.translate(2 * b.center().x(), 0)
            p.scale(-1, 1)
        ex, cy = b.left() + 7, b.center().y()  # attaches to the body's left edge; body hides the seam
        j = lambda: rng.uniform(-0.8, 0.8)  # noqa: E731
        outer = QPainterPath(QPointF(ex, cy - 22))
        outer.cubicTo(ex - 22 + j(), cy - 30 + j(), ex - 40 + j(), cy - 14 + j(), ex - 32 + j(), cy + 2 + j())
        outer.cubicTo(ex - 26 + j(), cy + 12 + j(), ex - 24 + j(), cy + 26 + j(), ex - 12 + j(), cy + 25 + j())
        outer.cubicTo(ex - 6 + j(), cy + 24 + j(), ex - 3, cy + 20, ex, cy + 17)
        outer.closeSubpath()
        p.setBrush(PAPER)
        p.drawPath(outer)
        p.setBrush(Qt.NoBrush)
        inner = QPainterPath(QPointF(ex - 6 + j(), cy + 12 + j()))  # antihelix curl
        inner.cubicTo(ex - 18 + j(), cy + 14 + j(), ex - 26 + j(), cy - 2 + j(), ex - 20 + j(), cy - 10 + j())
        inner.cubicTo(ex - 14 + j(), cy - 18 + j(), ex - 4 + j(), cy - 12 + j(), ex - 8 + j(), cy - 3 + j())
        inner.cubicTo(ex - 10 + j(), cy + 2 + j(), ex - 15 + j(), cy + 2 + j(), ex - 16 + j(), cy - 2 + j())
        p.drawPath(inner)
        p.restore()

    def paint_bubble(self, p: QPainter, rng):
        bub, ear = self.rects["bubble"], self.rects["ear"]
        tip_x = ear.left() + 14 if self.ear_side == "left" else ear.right() - 14
        tip = QPointF(tip_x + rng.uniform(-1, 1), ear.center().y() + 2 + rng.uniform(-1, 1))
        if self.bubble_side in ("left", "right"):
            bx = bub.right() - 6 if self.bubble_side == "left" else bub.left() + 6
            by = max(bub.top() + 14, min(tip.y(), bub.bottom() - 14)) + rng.uniform(-3, 3)
            a, c = QPointF(bx, by - 8), QPointF(bx, by + 8)
        else:
            bx = max(bub.left() + 30, min(tip.x() - 14, bub.right() - 30))
            by = bub.bottom() - 6 if self.bubble_side == "above" else bub.top() + 6
            a, c = QPointF(bx - 8, by), QPointF(bx + 8, by)
        tail = QPainterPath(a)
        mid = (a + tip) / 2 + QPointF(rng.uniform(-3, 3), rng.uniform(-3, 3))
        tail.quadTo(mid, tip)
        mid2 = (c + tip) / 2 + QPointF(rng.uniform(-3, 3), rng.uniform(-3, 3))
        tail.quadTo(mid2, c)
        tail.closeSubpath()
        shape = sketch_bubble(bub, rng).united(tail)
        p.setBrush(PAPER)
        p.drawPath(shape)

    def on_tick(self):
        now = time.time()
        dirty = self.state in (THINKING, PEEK)  # the wave moves every frame
        if self.state == IDLE and now > self.next_face:
            if self.next_face:
                self.new_face()
            self.next_face = now + random.uniform(3.5, 8)
            dirty = True
        if self.state in (THINKING, PEEK) and now > self.next_face:
            self.reshape()
            self.next_face = now + random.uniform(2, 3.5)
        if now > self.next_blink and self.state in (IDLE, PROMPT, REPLY):
            self.blink_until = now + 0.13
            self.next_blink = now + random.uniform(2.5, 6.5)
            dirty = True
        if self.blink_until and now > self.blink_until:
            self.blink_until = 0.0
            dirty = True
        if self.state == REPLY and not self.hovered and now > self.reply_deadline:
            self.set_state(IDLE)
        if dirty:
            self.update()

    # ---------------------------------------------------------------- mouse
    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            self.drag_from = e.globalPosition()
            self.drag_anchor = QPointF(self.rects["body"].topLeft())
            self.dragging = False

    def mouseMoveEvent(self, e):
        if self.drag_from is None:
            return
        d = e.globalPosition() - self.drag_from
        if not self.dragging and d.manhattanLength() > 4:
            self.dragging = True
        if self.dragging:
            self.anchor = self.drag_anchor + d
            self.relayout()

    def mouseReleaseEvent(self, e):
        if self.swallow_release:
            self.swallow_release = False
            return
        if e.button() != Qt.LeftButton or self.drag_from is None:
            return
        self.drag_from = None
        if self.dragging:
            self.dragging = False
            self.cfg["x"], self.cfg["y"] = self.anchor.x(), self.anchor.y()
            config.save(self.cfg)
            self.reshape()
            self.relayout()
        elif self.rects["body"].contains(e.globalPosition()) or self.state != PROMPT:
            self.clicked()

    def clicked(self):
        if self.state in (IDLE, REPLY):
            self.open_prompt()
        elif self.state == PROMPT:
            self.entry.setFocus()
        elif self.state in (THINKING, PEEK):
            # wait out the double-click interval: a double-click means "stop" instead
            self.peek_timer.start(QApplication.styleHints().mouseDoubleClickInterval())

    def toggle_peek(self):
        if self.state == THINKING:
            self.set_state(PEEK)
            self.refresh_peek()
        elif self.state == PEEK:
            self.set_state(THINKING)

    def refresh_peek(self):
        rows = []
        for kind, text in list(self.agent.log):
            t = html.escape(text)
            rows.append({"say": f"<p style='color:#666'><i>{t}</i></p>",
                         "do": f"<p>→ {t}</p>",
                         "fail": f"<p style='color:#a33'>&nbsp;&nbsp;✗ {t}</p>"}[kind])
        if not rows:
            rows.append("<p style='color:#666'><i>thinking about it…</i></p>")
        self.reply.setHtml("".join(rows))
        doc = self.reply.document().clone(self)
        doc.setTextWidth(REPLY_W - 44 - 8)
        self.reply_text_h = int(min(PEEK_MAX_TEXT_H, max(28, doc.size().height() + 6)))
        doc.deleteLater()
        self.relayout()
        sb = self.reply.verticalScrollBar()
        sb.setValue(sb.maximum())  # newest step in view

    def mouseDoubleClickEvent(self, e):
        if e.button() == Qt.LeftButton and self.state in (THINKING, PEEK):
            self.peek_timer.stop()
            self.swallow_release = True
            self.stop()

    def stop(self):
        self.agent.cancel.set()

    def contextMenuEvent(self, e):
        self.menu().exec(e.globalPos())

    def enterEvent(self, _):
        self.hovered = True

    def leaveEvent(self, _):
        self.hovered = False
        if self.state == REPLY:
            self.reply_deadline = max(self.reply_deadline, time.time() + 6)

    def eventFilter(self, obj, ev):
        t = ev.type()
        if obj is self.entry:
            if t == ev.Type.KeyPress:
                if ev.key() == Qt.Key_Escape:
                    self.entry.clear()
                    self.attachments.clear()
                    self.set_state(IDLE)
                    return True
                if ev.key() in (Qt.Key_Return, Qt.Key_Enter) and not ev.modifiers() & Qt.ShiftModifier:
                    self.submit()
                    return True
            if t == ev.Type.FocusOut and not self.entry.toPlainText().strip() and self.state == PROMPT:
                QTimer.singleShot(150, self._collapse_empty_prompt)
        elif obj is self.reply.viewport() and t == ev.Type.MouseButtonRelease:
            if self.swallow_release:
                self.swallow_release = False
            elif not self.reply.textCursor().hasSelection() and not self.reply.anchorAt(ev.position().toPoint()):
                self.clicked()
        elif obj is self.reply.viewport() and t == ev.Type.MouseButtonDblClick and self.state == PEEK:
            self.peek_timer.stop()
            self.swallow_release = True
            self.stop()
            return True
        return False

    def _collapse_empty_prompt(self):
        if (self.state == PROMPT and not self.entry.hasFocus() and not self.entry.toPlainText().strip()
                and not self.attachments and not self.catching):
            self.set_state(IDLE)

    # ---------------------------------------------------------------- dropping files on Sine
    @staticmethod
    def _dropped_paths(mime) -> list[str]:
        return [u.toLocalFile() for u in mime.urls() if u.isLocalFile()] if mime.hasUrls() else []

    def dragEnterEvent(self, e):
        if self.busy or not self._dropped_paths(e.mimeData()):
            e.ignore()
            return
        e.acceptProposedAction()
        self.catching = True
        if self.state != PROMPT:
            self.opened_for_drag = True
            self.set_state(PROMPT)
        self.reshape()
        self.update()

    def dragMoveEvent(self, e):
        e.acceptProposedAction()

    def dragLeaveEvent(self, _):
        self.catching = False
        if self.opened_for_drag and not self.attachments and not self.entry.toPlainText().strip():
            self.set_state(IDLE)
        self.opened_for_drag = False
        self.update()

    def dropEvent(self, e):
        self.catching = self.opened_for_drag = False
        for p in self._dropped_paths(e.mimeData()):
            p = str(Path(p))
            if p not in self.attachments:
                self.attachments.append(p)
        e.acceptProposedAction()
        self.update_attachments()
        self.open_prompt()

    def update_attachments(self):
        names = [Path(p).name or p for p in self.attachments]
        shown = ", ".join(names[:3]) + (f" +{len(names) - 3}" if len(names) > 3 else "")
        fm = QFontMetrics(self.attach_label.font())
        shown = fm.elidedText(shown, Qt.ElideRight, BUBBLE_W - 70)
        self.attach_label.setText(f"📎 {html.escape(shown)} &nbsp;<a href='clear' style='color:#888'>✕</a>")
        self.attach_label.setToolTip("\n".join(self.attachments))
        self.attach_label.setVisible(self.state == PROMPT and bool(self.attachments))
        self.entry.setPlaceholderText("what should i do with these?" if self.attachments else "what should i do?")
        self.reshape()
        self.relayout()

    def clear_attachments(self):
        self.attachments.clear()
        self.update_attachments()
        self.entry.setFocus()

    def attachment_note(self) -> str:
        rows = []
        for p in self.attachments:
            path = Path(p)
            try:
                kind = "folder" if path.is_dir() else f"{path.stat().st_size:,} bytes"
            except OSError:
                kind = "missing"
            rows.append(f"- {p} ({kind})")
        return "\n\n(The user dropped these files on you:\n" + "\n".join(rows) + ")"

    # ---------------------------------------------------------------- prompting
    def on_entry_changed(self):
        doc = self.entry.document()
        lines = 0
        block = doc.begin()
        while block.isValid():
            lines += max(1, block.layout().lineCount())
            block = block.next()
        lines = max(1, min(BUBBLE_MAX_LINES, lines))
        self.entry.setVerticalScrollBarPolicy(
            Qt.ScrollBarAsNeeded if lines == BUBBLE_MAX_LINES else Qt.ScrollBarAlwaysOff)
        if lines != self.bubble_lines:
            self.bubble_lines = lines
            self.reshape()
            self.relayout()

    def open_prompt(self):
        if self.busy:
            return
        self.show()
        self.bubble_lines = 1
        self.set_state(PROMPT)
        self.raise_()
        self.activateWindow()
        force_foreground(int(self.winId()))
        self.entry.setFocus(Qt.OtherFocusReason)

    def on_hotword(self):
        if self.isActiveWindow():  # typed into Sine itself
            return
        if self.hot:
            self.hot.erase(len(self.cfg.get("hotword", "@sine")))
        self.show()
        if not self.busy:
            QTimer.singleShot(60, self.open_prompt)

    def submit(self):
        text = self.entry.toPlainText().strip()
        if not text and not self.attachments:
            return
        if self.attachments:
            text = (text or "Have a look at these.") + self.attachment_note()
            self.attachments.clear()
            self.update_attachments()
        self.entry.clear()
        self.busy = True
        self.pending_panel = None
        self.set_state(THINKING)
        self.next_face = time.time() + 2

        def work():
            try:
                self.bridge.done.emit(self.agent.run(text))
            except Exception as e:
                self.bridge.failed.emit(str(e))

        threading.Thread(target=work, daemon=True).start()

    def on_activity(self):
        self.reshape()  # every action gets a freshly drawn box
        if self.state == PEEK:
            self.refresh_peek()
        self.update()

    def show_reply(self, text: str, markdown=True, panel: tuple[str, str] | None = None):
        self.busy = False
        if self.panel:
            self.panel.deleteLater()
            self.panel = None
        text = text.strip()
        self.reply.setMarkdown(text) if markdown else self.reply.setPlainText(text)
        if text:
            doc = self.reply.document().clone(self)  # detached copy: the widget re-wraps its own to its old width
            doc.setTextWidth(REPLY_W - 44 - 8)
            self.reply_text_h = int(min(REPLY_MAX_TEXT_H, max(28, doc.size().height() + 6)))
            doc.deleteLater()
        else:
            self.reply_text_h = 0
        self.reply_deadline = time.time() + min(90, 10 + len(text) * 0.06)
        if panel:
            kind, path = panel
            self.panel = FolderPanel(self, path) if kind == "folder" else ImagePanel(self, path, REPLY_W - 44)
            self.panel.hide()
            self.reply_deadline = time.time() + 600  # leave it up while they use it
        self.set_state(REPLY)
        self.reply.verticalScrollBar().setValue(0)

    def keyPressEvent(self, e):
        if e.key() == Qt.Key_Escape and self.state == REPLY:
            self.set_state(IDLE)
        else:
            super().keyPressEvent(e)

    def on_panel(self, kind: str, path: str):
        self.pending_panel = (kind, path)

    def browse(self, path: str | None = None):
        if self.busy:
            return
        self.show_reply("", panel=("folder", path or str(tools.FOLDERS["home"])))
        self.activateWindow()

    def on_done(self, text: str):
        self.show_reply(text, panel=self.pending_panel)

    def on_failed(self, err: str):
        self.show_reply(f"uh oh, something broke:\n\n{err}", markdown=False)

    def confirm_from_worker(self, message: str) -> bool:
        if not self.cfg.get("confirm_risky", True):
            return True
        box = {"event": threading.Event(), "ok": False}
        self.bridge.confirm_req.emit(message, box)
        box["event"].wait()
        return box["ok"]

    def on_confirm(self, message: str, box: dict):
        mb = QMessageBox(QMessageBox.Question, "Sine wants to…", message, QMessageBox.Yes | QMessageBox.No)
        mb.setWindowFlag(Qt.WindowStaysOnTopHint)
        mb.setDefaultButton(QMessageBox.No)
        box["ok"] = mb.exec() == QMessageBox.Yes
        box["event"].set()

    # ---------------------------------------------------------------- menu / tray
    def menu(self) -> QMenu:
        m = QMenu()
        if self.busy:
            m.addAction("Stop", self.stop)
        else:
            m.addAction("Ask…", self.open_prompt)
            m.addAction("Browse files…", self.browse)
        m.addAction("New chat", self.new_chat)
        m.addSeparator()
        m.addMenu(self.provider_menu(m))
        m.addMenu(self.model_menu(m))
        m.addMenu(self.effort_menu(m))
        m.addSeparator()
        m.addAction("Settings…", self.open_settings)
        m.addAction("Setup wizard…", self.open_wizard)
        m.addAction("Open memory", lambda: os.startfile(self._ensure_file(tools.MEMORY_PATH)))
        m.addAction("Open workspace", lambda: os.startfile(self._ensure_dir(config.WORKSPACE)))
        start = QAction("Start with Windows", m, checkable=True, checked=startup_enabled())
        start.toggled.connect(set_startup)
        m.addAction(start)
        m.addSeparator()
        m.addAction("Hide" if self.isVisible() else "Show", self.toggle_visible)
        m.addAction("Quit", QApplication.quit)
        self._menu = m  # keep alive
        return m

    # ---------------------------------------------------------------- provider / model / effort
    def save_cfg(self, **changes):
        self.cfg.update(changes)
        config.save(self.cfg)

    def provider_menu(self, parent: QMenu) -> QMenu:
        pm = QMenu(f"Provider: {self.cfg.get('preset')}", parent)
        group = QActionGroup(pm)
        for name in config.PRESETS:
            a = pm.addAction(name)
            a.setCheckable(True)
            a.setChecked(name == self.cfg.get("preset"))
            group.addAction(a)
            a.triggered.connect(lambda _=False, n=name: self.switch_provider(n))
        return pm

    def switch_provider(self, name: str):
        if name == self.cfg.get("preset"):
            return
        pr = config.PRESETS[name]
        new = {**self.cfg, "preset": name, "kind": pr["kind"], "base_url": pr["base_url"],
               "model": self.cfg.get("models", {}).get(name) or pr["model"]}
        if name == config.CHATGPT:
            needs_key = not chatgpt.signed_in()
        else:
            needs_key = name not in KEYLESS_PRESETS and not self.cfg.get("api_keys", {}).get(name)
        if needs_key or not new["base_url"] or not new["model"]:
            dlg = SettingsDialog(new)  # fill in the key / URL / model first
            if dlg.exec() != QDialog.Accepted:
                return
            new = dlg.result_cfg
        self.cfg = new
        config.save(self.cfg)

    def model_menu(self, parent: QMenu) -> QMenu:
        mm = QMenu(f"Model: {self.cfg.get('model') or '(none)'}", parent)
        mm.aboutToShow.connect(lambda: self.fill_model_menu(mm))
        self._model_menu = mm
        self.fetch_models()  # start now so the list is likely ready by the time the submenu opens
        return mm

    def fetch_models(self):
        preset = self.cfg.get("preset", "")
        if preset in self.model_cache or preset in self.fetching_models:
            return
        self.fetching_models.add(preset)
        cfg = dict(self.cfg)
        threading.Thread(target=lambda: self.bridge.models_ready.emit(preset, providers.list_models(cfg)),
                         daemon=True).start()

    def on_models_ready(self, preset: str, models: list):
        self.fetching_models.discard(preset)
        self.model_cache[preset] = models
        mm = self._model_menu
        try:
            if mm is not None and mm.isVisible():
                self.fill_model_menu(mm)
        except RuntimeError:  # menu already destroyed
            pass

    def fill_model_menu(self, mm: QMenu):
        mm.clear()
        preset, current = self.cfg.get("preset", ""), self.cfg.get("model", "")
        models = self.model_cache.get(preset, [])
        names = ([current] if current and current not in models else []) + models
        group = QActionGroup(mm)
        for name in names:
            a = mm.addAction(name)
            a.setCheckable(True)
            a.setChecked(name == current)
            group.addAction(a)
            a.triggered.connect(lambda _=False, n=name: self.set_model(n))
        if preset in self.fetching_models:
            mm.addAction("loading models…").setEnabled(False)
        mm.addSeparator()
        mm.addAction("Other model…", self.ask_model)
        if self.cfg.get("kind") == "ollama":
            mm.addAction("Download more models…", self.open_wizard)

    def set_model(self, name: str):
        self.save_cfg(model=name, models={**self.cfg.get("models", {}), self.cfg.get("preset", ""): name})

    def ask_model(self):
        name, ok = QInputDialog.getText(None, "Sine", f"Model name for {self.cfg.get('preset')}:",
                                        text=self.cfg.get("model", ""))
        if ok and name.strip():
            self.set_model(name.strip())

    def effort_menu(self, parent: QMenu) -> QMenu:
        em = QMenu(f"Effort: {self.cfg.get('effort', 'medium')}", parent)
        group = QActionGroup(em)
        for e in providers.EFFORTS:
            a = em.addAction(EFFORT_LABELS[e])
            a.setCheckable(True)
            a.setChecked(e == self.cfg.get("effort", "medium"))
            group.addAction(a)
            a.triggered.connect(lambda _=False, v=e: self.save_cfg(effort=v))
        return em

    @staticmethod
    def _ensure_file(p: Path) -> str:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.touch(exist_ok=True)
        return str(p)

    @staticmethod
    def _ensure_dir(p: Path) -> str:
        p.mkdir(parents=True, exist_ok=True)
        return str(p)

    def new_chat(self):
        self.agent.reset()
        if not self.busy:
            self.set_state(IDLE)

    def toggle_visible(self):
        self.setVisible(not self.isVisible())

    def make_tray(self):
        pm = QPixmap(64, 64)
        pm.fill(Qt.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(QPen(INK, 4))
        p.setBrush(PAPER)
        p.drawPolygon([QPointF(4, 19), QPointF(60, 16), QPointF(59, 46), QPointF(5, 47)])
        p.setBrush(INK)
        p.drawEllipse(QPointF(24, 27), 3, 3)
        p.drawEllipse(QPointF(38, 29), 3, 3)
        p.drawLine(10, 37, 54, 39)
        p.end()
        icon = QIcon(pm)
        self.setWindowIcon(icon)
        QApplication.setWindowIcon(icon)
        self.tray = QSystemTrayIcon(icon, self)
        self.tray.setToolTip("Sine")
        self.tray.activated.connect(lambda r: self.open_prompt() if r == QSystemTrayIcon.Trigger else None)
        self.tray.setContextMenu(QMenu())
        self.tray.contextMenu().aboutToShow.connect(self._fill_tray_menu)
        self.tray.show()

    def _fill_tray_menu(self):
        tm = self.tray.contextMenu()
        tm.clear()
        for a in self.menu().actions():
            tm.addAction(a)

    def open_settings(self):
        dlg = SettingsDialog(self.cfg)
        if dlg.exec() == QDialog.Accepted:
            self.cfg = dlg.result_cfg
            config.save(self.cfg)
            self.model_cache.clear()  # URL / key may have changed

    def open_wizard(self):
        wiz = SetupWizard(self.cfg, startup_enabled, set_startup)
        if wiz.exec() == QDialog.Accepted:
            self.cfg = wiz.result_cfg()
            config.save(self.cfg)
            self.model_cache.clear()  # new downloads


# ------------------------------------------------------------------ settings
class SettingsDialog(QDialog):
    def __init__(self, cfg: dict):
        super().__init__(None, Qt.WindowStaysOnTopHint | Qt.WindowCloseButtonHint)
        self.setWindowTitle("Sine settings")
        self.setMinimumWidth(460)
        self.cfg = dict(cfg)
        self.keys = dict(cfg.get("api_keys", {}))
        f = QFormLayout(self)

        self.preset = QComboBox()
        self.preset.addItems(list(config.PRESETS))
        self.preset.setCurrentText(cfg.get("preset", "Ollama (local)"))
        self.base = QLineEdit(cfg.get("base_url", ""))
        self.key_row = KeyRow(self.keys.get(cfg.get("preset", ""), ""))
        self.key_row.set_preset(self.preset.currentText())
        self.key_row.connected.connect(lambda _: self.refresh_models())
        self.key = self.key_row.edit
        self.key.setPlaceholderText("not needed for local models")
        self.model = QComboBox()
        self.model.setEditable(True)
        self.model.setCurrentText(cfg.get("model", ""))
        refresh = QPushButton("↻")
        refresh.setFixedWidth(30)
        refresh.clicked.connect(self.refresh_models)
        mrow = QHBoxLayout()
        mrow.addWidget(self.model, 1)
        mrow.addWidget(refresh)
        self.ctx = QSpinBox()
        self.ctx.setRange(2048, 262144)
        self.ctx.setSingleStep(4096)
        self.ctx.setValue(int(cfg.get("num_ctx", 16384)))
        self.effort = QComboBox()
        for e in providers.EFFORTS:
            self.effort.addItem(EFFORT_LABELS[e], e)
        self.effort.setCurrentIndex(providers.EFFORTS.index(cfg.get("effort", "medium")))
        self.confirm = QCheckBox("ask before deleting / overwriting / risky commands")
        self.confirm.setChecked(bool(cfg.get("confirm_risky", True)))
        self.hotword = QLineEdit(cfg.get("hotword", "@sine"))

        f.addRow("Provider", self.preset)
        f.addRow("Base URL", self.base)
        f.addRow("API key", self.key_row)
        f.addRow("Model", mrow)
        f.addRow("Effort", self.effort)
        f.addRow("Context (Ollama)", self.ctx)
        f.addRow("", self.confirm)
        f.addRow("Hotword", self.hotword)
        bb = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        f.addRow(bb)
        self.preset.currentTextChanged.connect(self.on_preset)
        self.last_preset = self.preset.currentText()
        self.sync_enabled()

    def kind(self) -> str:
        return config.PRESETS[self.preset.currentText()]["kind"]

    def sync_enabled(self):
        self.ctx.setEnabled(self.kind() == "ollama")

    def on_preset(self, name: str):
        self.keys[self.last_preset] = self.key.text().strip()
        self.last_preset = name
        pr = config.PRESETS[name]
        self.base.setText(pr["base_url"])
        self.model.clear()
        self.model.setCurrentText(self.cfg.get("models", {}).get(name) or pr["model"])
        self.key.setText(self.keys.get(name, ""))
        self.key_row.set_preset(name)
        self.sync_enabled()

    def current(self) -> dict:
        preset, model = self.preset.currentText(), self.model.currentText().strip()
        self.keys[preset] = self.key.text().strip()
        return {
            **self.cfg,
            "preset": preset,
            "kind": self.kind(),
            "base_url": self.base.text().strip(),
            "model": model,
            "models": {**self.cfg.get("models", {}), preset: model},
            "api_keys": {k: v for k, v in self.keys.items() if v},
            "num_ctx": self.ctx.value(),
            "effort": self.effort.currentData(),
            "confirm_risky": self.confirm.isChecked(),
            "hotword": self.hotword.text().strip() or "@sine",
        }

    def refresh_models(self):
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            models = providers.list_models(self.current())
        finally:
            QApplication.restoreOverrideCursor()
        cur = self.model.currentText()
        self.model.clear()
        self.model.addItems(models)
        self.model.setCurrentText(cur if cur in models or not models else models[0])
        if not models:
            QMessageBox.information(self, "Sine", "Couldn't list models (check URL / key). You can still type a name.")

    def accept(self):
        self.result_cfg = self.current()
        super().accept()


# ------------------------------------------------------------------ main
def main():
    mutex = ctypes.windll.kernel32.CreateMutexW(None, False, "Local\\SineDesktopBuddy")
    if ctypes.windll.kernel32.GetLastError() == 183:  # already running
        return 0
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    app.setApplicationName("Sine")
    cfg = config.load()
    if not cfg.get("setup_done"):
        wiz = SetupWizard(cfg, startup_enabled, set_startup)
        if wiz.exec() == QDialog.Accepted:
            config.save(wiz.result_cfg())
    w = Sine()
    w.show()
    rc = app.exec()
    del mutex
    return rc
