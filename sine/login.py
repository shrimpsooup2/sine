"""Connect Sine to a cloud provider through the browser.

- ChatGPT: Sign in with ChatGPT (OpenAI's official flow for open-source apps), runs on the user's plan.
- OpenRouter: OAuth PKCE; the browser comes back with a code that's exchanged for a key on the user's account.
- Others don't let third-party apps sign in, so Sine opens their API-keys page and picks the key up from the
  clipboard the moment it's copied.
"""
import json
import re
import threading
import urllib.parse
import urllib.request
import webbrowser

from PySide6.QtCore import QObject, Signal
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QFormLayout, QHBoxLayout, QLabel, QLineEdit, QPushButton, QVBoxLayout, QWidget

from . import chatgpt, config
from .loopback import Loopback, pkce, random_token

# preset -> (API-keys page, key pattern)
KEY_PAGES = {
    "OpenAI": ("https://platform.openai.com/api-keys", r"sk-(?!ant-|or-)[A-Za-z0-9_-]{20,}"),
    "DeepSeek API": ("https://platform.deepseek.com/api_keys", r"sk-[A-Za-z0-9]{20,}"),
    "Anthropic": ("https://console.anthropic.com/settings/keys", r"sk-ant-[A-Za-z0-9_-]{20,}"),
    "OpenRouter": ("https://openrouter.ai/settings/keys", r"sk-or-[A-Za-z0-9_-]{20,}"),
    "Groq": ("https://console.groq.com/keys", r"gsk_[A-Za-z0-9]{20,}"),
    "Google Gemini": ("https://aistudio.google.com/apikey", r"AIza[0-9A-Za-z_-]{35}"),
}
SIGN_IN_WAIT = 600  # seconds a browser sign-in stays open


def can_log_in(preset: str) -> bool:
    return preset == config.CHATGPT or preset in KEY_PAGES


def _exchange_openrouter(code: str, verifier: str) -> str:
    req = urllib.request.Request(
        "https://openrouter.ai/api/v1/auth/keys",
        json.dumps({"code": code, "code_verifier": verifier, "code_challenge_method": "S256"}).encode(),
        {"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)["key"]


class ProviderLogin(QObject):
    """Runs one browser login at a time; signals arrive on the UI thread."""
    got_key = Signal(str, str)  # preset, key ("" for ChatGPT: tokens live in chatgpt.json)
    status = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.preset: str | None = None
        self._pattern: re.Pattern | None = None
        self._attempt: object | None = None  # identity of the running browser sign-in
        QGuiApplication.clipboard().dataChanged.connect(self._on_clipboard)

    def start(self, preset: str, new_account: bool = False):
        self.stop()
        self.preset = preset
        if preset == config.CHATGPT:
            self._run(self._chatgpt, new_account)
            self.status.emit("Sign in to ChatGPT in your browser and allow Sine to use your plan.")
            return
        page, pattern = KEY_PAGES[preset]
        self._pattern = re.compile(rf"\s*({pattern})\s*")  # a copied key works for every provider
        if preset == "OpenRouter":
            self._run(self._openrouter)
            self.status.emit("Sign in to OpenRouter in your browser and click Authorize.")
        else:
            webbrowser.open(page)
            self.status.emit("Log in, create an API key and copy it. I'll grab it from your clipboard.")

    def stop(self):
        self.preset = self._pattern = self._attempt = None  # a running sign-in notices and stops

    def _run(self, flow, *args):
        attempt = self._attempt = object()
        preset = self.preset

        def work():
            alive = lambda: self._attempt is attempt  # noqa: E731
            try:
                key = flow(alive, *args)
            except Exception as e:
                if alive():
                    self._attempt = None
                    self.status.emit(str(e))
                return
            self._deliver(preset, key)

        threading.Thread(target=work, daemon=True).start()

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

    @staticmethod
    def _chatgpt(alive, new_account: bool) -> str:
        chatgpt.sign_in(webbrowser.open, alive, new_account, SIGN_IN_WAIT)
        return ""

    @staticmethod
    def _openrouter(alive) -> str:
        verifier, challenge = pkce()
        state = random_token()
        loop = Loopback("/callback", (0,), "localhost")
        outcome: dict = {}

        def handle(q: dict) -> str | None:
            if q.get("state") != state or not q.get("code"):
                return None
            try:
                outcome["key"] = _exchange_openrouter(q["code"], verifier)
                return "Sine is connected to OpenRouter."
            except Exception as e:
                outcome["error"] = f"Couldn't finish connecting: {e}"
                return outcome["error"]

        webbrowser.open("https://openrouter.ai/auth?" + urllib.parse.urlencode({
            "callback_url": loop.uri, "code_challenge": challenge, "code_challenge_method": "S256",
            "state": state, "key_label": "Sine",
        }))
        loop.run(handle, alive, SIGN_IN_WAIT)
        if "key" in outcome:
            return outcome["key"]
        raise RuntimeError(outcome.get("error") or ("Sign-in timed out. Try again." if alive() else "Cancelled."))


class KeyRow(QWidget):
    """API-key field with a browser login button; for ChatGPT, the account status instead of a key."""
    connected = Signal(str)  # preset

    def __init__(self, key: str = ""):
        super().__init__()
        self.preset = ""
        v = QVBoxLayout(self)
        v.setContentsMargins(0, 0, 0, 0)
        row = QHBoxLayout()
        self.edit = QLineEdit(key)
        self.edit.setEchoMode(QLineEdit.Password)
        self.account = QLabel()
        self.account.linkActivated.connect(self.on_link)
        self.button = QPushButton("Log in…")
        self.button.clicked.connect(lambda: self.log_in())
        row.addWidget(self.edit, 1)
        row.addWidget(self.account, 1)
        row.addWidget(self.button)
        self.note = QLabel()
        self.note.setWordWrap(True)
        self.note.setOpenExternalLinks(True)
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
        is_chatgpt = preset == config.CHATGPT
        self.edit.setVisible(not is_chatgpt)
        self.account.setVisible(is_chatgpt)
        self.button.setVisible(can_log_in(preset))
        self.button.setText("Continue with ChatGPT" if is_chatgpt else "Log in…")
        self.button.setToolTip("" if is_chatgpt else "Sign in with OpenRouter" if preset == "OpenRouter"
                               else f"Open {preset}'s API-keys page; copy a key and it's filled in")
        self.note.hide()
        self._relabel()
        if is_chatgpt:
            self.show_account()

    def _relabel(self):
        form = self.parentWidget().layout() if self.parentWidget() else None
        label = form.labelForField(self) if isinstance(form, QFormLayout) else None
        if label:
            label.setText("Account" if self.preset == config.CHATGPT else "API key")

    def showEvent(self, e):  # the form row exists by now
        self._relabel()
        super().showEvent(e)

    def show_account(self):
        rec = chatgpt.account()
        if chatgpt.signed_in():
            self.account.setText(f"Signed in as <b>{rec.get('email') or 'ChatGPT'}</b> · "
                                 f"<a href='out'>sign out</a> · <a href='other'>another account</a>")
            self.button.hide()
        else:
            self.account.setText("Not signed in" + (" · <a href='other'>another account</a>" if rec else ""))
            self.button.show()

    def on_link(self, which: str):
        if which == "other":
            self.log_in(new_account=True)
        elif which == "out":
            confirmed = chatgpt.sign_out()
            self.show_account()
            self.show_note("Signed out." if confirmed else
                           "Signed out here, but ChatGPT didn't confirm. You can disconnect Sine in "
                           "<a href='https://chatgpt.com/settings'>ChatGPT settings</a>.")

    def show_note(self, text: str):
        self.note.setText(text)
        self.note.show()

    def log_in(self, new_account: bool = False):
        self.login.start(self.preset, new_account)

    def on_key(self, preset: str, key: str):
        if preset == config.CHATGPT:
            self.show_account()
            self.show_note(f"✓ Connected · <a href='{chatgpt.USAGE_URL}'>plan usage</a>")
        else:
            self.edit.setText(key)
            self.show_note(f"✓ Connected to {preset}.")
        w = self.window()
        w.raise_()
        w.activateWindow()
        self.connected.emit(preset)
