"""Connect Sine to a cloud provider through the browser.

OpenRouter has a real sign-in for apps (OAuth PKCE): the browser comes back to a one-shot local server with a
code that's exchanged for a key on the user's account. The other providers don't let third-party apps sign
in, so Sine opens their API-keys page and picks the key up from the clipboard the moment it's copied.
"""
import base64
import hashlib
import html
import http.server
import json
import re
import secrets
import threading
import time
import urllib.parse
import urllib.request
import webbrowser

from PySide6.QtCore import QObject, Signal
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QHBoxLayout, QLabel, QLineEdit, QPushButton, QVBoxLayout, QWidget

# preset -> (API-keys page, key pattern)
KEY_PAGES = {
    "OpenAI": ("https://platform.openai.com/api-keys", r"sk-(?!ant-|or-)[A-Za-z0-9_-]{20,}"),
    "DeepSeek API": ("https://platform.deepseek.com/api_keys", r"sk-[A-Za-z0-9]{20,}"),
    "Anthropic": ("https://console.anthropic.com/settings/keys", r"sk-ant-[A-Za-z0-9_-]{20,}"),
    "OpenRouter": ("https://openrouter.ai/settings/keys", r"sk-or-[A-Za-z0-9_-]{20,}"),
    "Groq": ("https://console.groq.com/keys", r"gsk_[A-Za-z0-9]{20,}"),
    "Google Gemini": ("https://aistudio.google.com/apikey", r"AIza[0-9A-Za-z_-]{35}"),
}
OAUTH_WAIT = 600  # seconds the OpenRouter sign-in stays open

DONE_PAGE = b"""<!doctype html><meta charset=utf-8><title>Sine</title>
<body style="font:18px sans-serif;text-align:center;margin-top:20vh">
<p>%s</p><p style="color:#888">You can close this tab.</p>"""


def _pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(32)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def _exchange_openrouter(code: str, verifier: str) -> str:
    req = urllib.request.Request(
        "https://openrouter.ai/api/v1/auth/keys",
        json.dumps({"code": code, "code_verifier": verifier, "code_challenge_method": "S256"}).encode(),
        {"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)["key"]


class ProviderLogin(QObject):
    """Opens the provider in the browser and reports the key it gets back (signals arrive on the UI thread)."""
    got_key = Signal(str, str)  # preset, key
    status = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.preset: str | None = None
        self._pattern: re.Pattern | None = None
        self._server: http.server.HTTPServer | None = None
        QGuiApplication.clipboard().dataChanged.connect(self._on_clipboard)

    def start(self, preset: str):
        self.stop()
        page, pattern = KEY_PAGES[preset]
        self.preset = preset
        self._pattern = re.compile(rf"\s*({pattern})\s*")
        if preset == "OpenRouter":
            self._start_openrouter()
        else:
            webbrowser.open(page)
            self.status.emit("Log in, create an API key and copy it. I'll grab it from your clipboard.")

    def stop(self):
        self.preset = self._pattern = None
        self._server = None  # the serving thread notices and closes its socket

    def _deliver(self, preset: str, key: str):
        if preset == self.preset:
            self.stop()
            self.got_key.emit(preset, key)

    def _on_clipboard(self):
        if self._pattern is None:
            return
        m = self._pattern.fullmatch(QGuiApplication.clipboard().text())
        if m:
            self._deliver(self.preset, m.group(1))

    def _start_openrouter(self):
        verifier, challenge = _pkce()
        state = secrets.token_urlsafe(16)
        owner = self
        preset = self.preset

        class Callback(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                code = q.get("code", [""])[0]
                if not code or q.get("state", [""])[0] != state:
                    self.send_response(404)
                    self.end_headers()
                    return
                try:
                    key, msg = _exchange_openrouter(code, verifier), "Sine is connected to OpenRouter."
                except Exception as e:  # shown in the tab and in the dialog
                    key, msg = None, f"Couldn't finish connecting: {e}"
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(DONE_PAGE % html.escape(msg).encode())
                server.done = True
                if key:
                    owner._deliver(preset, key)
                else:
                    owner.status.emit(msg)

            def log_message(self, *_):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Callback)
        server.timeout = 1
        server.done = False
        self._server = server
        callback = f"http://localhost:{server.server_port}/callback"
        url = "https://openrouter.ai/auth?" + urllib.parse.urlencode({
            "callback_url": callback, "code_challenge": challenge, "code_challenge_method": "S256",
            "state": state, "key_label": "Sine",
        })

        def serve():
            deadline = time.time() + OAUTH_WAIT
            try:
                while self._server is server and not server.done and time.time() < deadline:
                    server.handle_request()
            finally:
                server.server_close()
            if self._server is server and not server.done:
                self.status.emit("Sign-in timed out. Try again.")

        threading.Thread(target=serve, daemon=True).start()
        webbrowser.open(url)
        self.status.emit("Sign in to OpenRouter in your browser and click Authorize.")


class KeyRow(QWidget):
    """API-key field with a "Log in…" button that fills it from the browser."""
    connected = Signal(str)  # preset

    def __init__(self, key: str = ""):
        super().__init__()
        self.preset = ""
        v = QVBoxLayout(self)
        v.setContentsMargins(0, 0, 0, 0)
        row = QHBoxLayout()
        self.edit = QLineEdit(key)
        self.edit.setEchoMode(QLineEdit.Password)
        self.button = QPushButton("Log in…")
        self.button.clicked.connect(self.log_in)
        row.addWidget(self.edit, 1)
        row.addWidget(self.button)
        self.note = QLabel()
        self.note.setWordWrap(True)
        self.note.setStyleSheet("color:#666")
        self.note.hide()
        v.addLayout(row)
        v.addWidget(self.note)
        self.login = ProviderLogin(self)
        self.login.status.connect(self.show_note)
        self.login.got_key.connect(self.on_key)

    def set_preset(self, preset: str):
        self.login.stop()
        self.preset = preset
        self.button.setVisible(preset in KEY_PAGES)
        self.button.setToolTip("Sign in with OpenRouter" if preset == "OpenRouter"
                               else f"Open {preset}'s API-keys page; copy a key and it's filled in")
        self.note.hide()

    def show_note(self, text: str):
        self.note.setText(text)
        self.note.show()

    def log_in(self):
        self.login.start(self.preset)

    def on_key(self, preset: str, key: str):
        self.edit.setText(key)
        self.show_note(f"✓ Connected to {preset}.")
        w = self.window()
        w.raise_()
        w.activateWindow()
        self.connected.emit(preset)
