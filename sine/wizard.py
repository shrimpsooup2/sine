"""First-run setup wizard: helps put a model in Sine (local via Ollama, or a cloud API key)."""
import subprocess
import threading

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QFormLayout, QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem,
    QProgressBar, QPushButton, QRadioButton, QVBoxLayout, QWizard, QWizardPage,
)

from . import config, providers
from .login import KeyRow

WELCOME, LOCAL, CLOUD, FINISH = range(4)

# name, download GB, blurb
SUGGESTED = [
    ("deepseek-r1:8b", 5.2, "DeepSeek R1 8B: good all-rounder"),
    ("qwen2.5:7b", 4.7, "Qwen 2.5 7B: quick, good at following tool instructions"),
    ("qwen2.5-coder:7b", 4.7, "Qwen 2.5 Coder 7B: best for writing code"),
    ("llama3.1:8b", 4.9, "Llama 3.1 8B: solid general chat"),
    ("deepseek-r1:14b", 9.0, "DeepSeek R1 14B: smarter, needs a big GPU"),
    ("qwen2.5:14b", 9.0, "Qwen 2.5 14B: smarter, needs a big GPU"),
    ("llama3.2:3b", 2.0, "Llama 3.2 3B: small and fast, for weaker PCs"),
    ("deepseek-r1:1.5b", 1.1, "DeepSeek R1 1.5B: tiny, runs almost anywhere"),
]


def gpu_vram_gb() -> float | None:
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=memory.total", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=5,
                             creationflags=subprocess.CREATE_NO_WINDOW).stdout
        return max(float(x) for x in out.split()) / 1024
    except Exception:
        return None


class Runner(QObject):
    """Run a blocking call on a thread, deliver the outcome on the UI thread."""
    finished = Signal(object, object)  # result, error
    progress = Signal(str, object)

    def run(self, fn, *args):
        def work():
            try:
                self.finished.emit(fn(*args), None)
            except Exception as e:
                self.finished.emit(None, e)
        threading.Thread(target=work, daemon=True).start()


class WelcomePage(QWizardPage):
    def __init__(self):
        super().__init__()
        self.setTitle("Hi, I'm Sine")
        self.setSubTitle("First, give me a brain. Which kind of model should I use?")
        v = QVBoxLayout(self)
        self.local = QRadioButton("A local model on this PC (free, private, works offline, uses your GPU)")
        self.cloud = QRadioButton("A cloud model: your ChatGPT plan, or an account with OpenAI, DeepSeek, Anthropic, "
                                  "Gemini, OpenRouter, Groq…")
        self.local.setChecked(True)
        v.addWidget(self.local)
        v.addWidget(self.cloud)
        v.addStretch()

    def nextId(self):
        return LOCAL if self.local.isChecked() else CLOUD


class LocalPage(QWizardPage):
    def __init__(self, cfg: dict):
        super().__init__()
        self.cfg = cfg
        self.setTitle("Local model")
        self.vram = gpu_vram_gb()
        gpu = f"Your GPU has {self.vram:.0f} GB of memory." if self.vram else "No NVIDIA GPU found, so models run on the CPU (slower); pick a small one."
        self.setSubTitle(f"Runs through Ollama. {gpu}")
        v = QVBoxLayout(self)
        row = QHBoxLayout()
        self.ollama_status = QLabel()
        self.install_btn = QPushButton("Install Ollama")
        self.install_btn.clicked.connect(self.install_ollama)
        row.addWidget(self.ollama_status, 1)
        row.addWidget(self.install_btn)
        v.addLayout(row)
        v.addWidget(QLabel("Pick a model (installed ones are ready now):"))
        self.list = QListWidget()
        self.list.currentItemChanged.connect(lambda *_: self.sync())
        v.addWidget(self.list, 1)
        row2 = QHBoxLayout()
        self.download_btn = QPushButton("Download")
        self.download_btn.clicked.connect(self.download)
        self.bar = QProgressBar()
        self.bar.setTextVisible(True)
        row2.addWidget(self.bar, 1)
        row2.addWidget(self.download_btn)
        v.addLayout(row2)
        self.msg = QLabel()
        self.msg.setWordWrap(True)
        v.addWidget(self.msg)
        self.installed: list[str] = []
        self.busy = False
        self.runner = Runner()
        self.runner.progress.connect(self.on_progress)

    def ollama_cfg(self) -> dict:
        pr = config.PRESETS["Ollama (local)"]
        return {**self.cfg, "preset": "Ollama (local)", "kind": "ollama", "base_url": pr["base_url"]}

    def initializePage(self):
        self.refresh()

    def refresh(self):
        have = providers.ollama_installed()
        self.installed = providers.list_models(self.ollama_cfg()) if have else []
        self.ollama_status.setText("Ollama is installed ✓" if have else "Ollama isn't installed yet.")
        self.install_btn.setVisible(not have)
        cur = self.selected() or self.cfg.get("model") or "deepseek-r1:8b"
        self.list.clear()
        names = list(self.installed) + [s[0] for s in SUGGESTED if s[0] not in self.installed]
        for name in names:
            info = next((s for s in SUGGESTED if s[0] == name), None)
            if name in self.installed:
                label = f"{name}   ✓ installed"
            else:
                fits = ""
                if self.vram:
                    fits = "   fits your GPU" if info[1] * 1.15 + 2.5 <= self.vram else "   too big for your GPU (slow)"
                label = f"{name}   ({info[1]:.1f} GB){fits}"
            if info:
                label += f"\n      {info[2]}"
            it = QListWidgetItem(label)
            it.setData(Qt.UserRole, name)
            self.list.addItem(it)
            if name == cur:
                self.list.setCurrentItem(it)
        self.sync()

    def selected(self) -> str | None:
        it = self.list.currentItem()
        return it.data(Qt.UserRole) if it else None

    def sync(self):
        name = self.selected()
        ready = bool(name) and name in self.installed
        self.download_btn.setEnabled(bool(name) and not ready and not self.busy and providers.ollama_installed())
        self.download_btn.setText("Installed" if ready else "Download")
        self.completeChanged.emit()

    def isComplete(self):
        return not self.busy and self.selected() in self.installed

    def install_ollama(self):
        self.busy = True
        self.install_btn.setEnabled(False)
        self.msg.setText("Installing Ollama with winget… (a Windows prompt may appear)")
        self.bar.setRange(0, 0)

        def install():
            r = subprocess.run(["winget", "install", "--id", "Ollama.Ollama", "-e", "--silent",
                                "--accept-source-agreements", "--accept-package-agreements"],
                               capture_output=True, text=True, creationflags=subprocess.CREATE_NO_WINDOW)
            if r.returncode != 0 and not providers.ollama_installed():
                raise RuntimeError((r.stdout + r.stderr).strip()[-400:] or "winget failed")

        self.runner.finished.connect(self.on_installed, Qt.SingleShotConnection)
        self.runner.run(install)

    def on_installed(self, _, err):
        self.busy = False
        self.bar.setRange(0, 100)
        self.bar.setValue(0)
        self.install_btn.setEnabled(True)
        self.msg.setText(f"Couldn't install: {err}\nGet it from https://ollama.com/download" if err else "Ollama installed.")
        self.refresh()

    def download(self):
        name = self.selected()
        self.busy = True
        self.sync()
        self.msg.setText(f"Downloading {name}…")
        self.runner.finished.connect(self.on_downloaded, Qt.SingleShotConnection)
        self.runner.run(providers.pull_model, self.ollama_cfg(), name, self.runner.progress.emit)

    def on_progress(self, status: str, frac):
        if frac is None:
            self.bar.setRange(0, 0)
        else:
            self.bar.setRange(0, 1000)
            self.bar.setValue(int(frac * 1000))
        self.bar.setFormat(status[:60] + ("  %p%" if frac is not None else ""))

    def on_downloaded(self, _, err):
        self.busy = False
        self.bar.setRange(0, 100)
        self.bar.setValue(0 if err else 100)
        self.bar.setFormat("%p%")
        self.msg.setText(f"Download failed: {err}" if err else "Ready!")
        self.refresh()

    def apply(self, cfg: dict):
        cfg.update(self.ollama_cfg())
        cfg["model"] = self.selected()

    def nextId(self):
        return FINISH


class CloudPage(QWizardPage):
    def __init__(self, cfg: dict):
        super().__init__()
        self.cfg = cfg
        self.setTitle("Cloud model")
        self.setSubTitle("Sign in with your provider or paste an API key. It's stored only on this PC.")
        f = QFormLayout(self)
        self.preset = QComboBox()
        self.preset.addItems([n for n, p in config.PRESETS.items() if p["kind"] != "ollama"])
        self.base = QLineEdit()
        self.key_row = KeyRow()
        self.key_row.connected.connect(self.on_connected)
        self.key = self.key_row.edit
        self.model = QComboBox()
        self.model.setEditable(True)
        fetch = QPushButton("List models")
        fetch.clicked.connect(self.fetch)
        mrow = QHBoxLayout()
        mrow.addWidget(self.model, 1)
        mrow.addWidget(fetch)
        self.test_btn = QPushButton("Test it")
        self.test_btn.clicked.connect(self.test)
        self.result = QLabel()
        self.result.setWordWrap(True)
        f.addRow("Provider", self.preset)
        f.addRow("Base URL", self.base)
        f.addRow("API key", self.key_row)
        f.addRow("Model", mrow)
        f.addRow(self.test_btn, self.result)
        self.preset.currentTextChanged.connect(self.on_preset)
        for w in (self.key, self.base):
            w.textChanged.connect(self.completeChanged)
        self.model.currentTextChanged.connect(self.completeChanged)
        self.runner = Runner()
        self.on_preset(self.preset.currentText())

    def on_preset(self, name):
        pr = config.PRESETS[name]
        self.base.setText(pr["base_url"])
        self.model.clear()
        self.model.setCurrentText(pr["model"])
        self.key.setText(self.cfg.get("api_keys", {}).get(name, ""))
        self.key_row.set_preset(name)

    def on_connected(self, _preset: str):
        self.fetch()
        self.test()

    def current(self) -> dict:
        name = self.preset.currentText()
        keys = {**self.cfg.get("api_keys", {}), name: self.key.text().strip()}
        return {**self.cfg, "preset": name, "kind": config.PRESETS[name]["kind"], "base_url": self.base.text().strip(),
                "model": self.model.currentText().strip(), "api_keys": {k: v for k, v in keys.items() if v}}

    def isComplete(self):
        return bool(self.base.text().strip() and self.model.currentText().strip())

    def fetch(self):
        models = providers.list_models(self.current())
        cur = self.model.currentText()
        self.model.clear()
        self.model.addItems(models)
        self.model.setCurrentText(cur if cur in models or not models else models[0])
        self.result.setText(f"{len(models)} models found." if models else "Couldn't list models (check key/URL).")

    def test(self):
        self.test_btn.setEnabled(False)
        self.result.setText("asking…")
        self.runner.finished.connect(self.on_tested, Qt.SingleShotConnection)
        self.runner.run(providers.chat, self.current(), [{"role": "user", "content": "Reply with only the word: hi"}])

    def on_tested(self, reply, err):
        self.test_btn.setEnabled(True)
        self.result.setText(f"✗ {err}" if err else f"✓ it said: {reply[:80]}")

    def apply(self, cfg: dict):
        cfg.update(self.current())

    def nextId(self):
        return FINISH


class FinishPage(QWizardPage):
    def __init__(self, cfg: dict, startup_enabled, set_startup):
        super().__init__()
        self.set_startup = set_startup
        self.setTitle("Almost done")
        self.setSubTitle("Click me or type the hotword anywhere to ask me things. Drag me wherever you like.")
        f = QFormLayout(self)
        self.hotword = QLineEdit(cfg.get("hotword", "@sine"))
        self.startup = QCheckBox("Start Sine when Windows starts")
        self.startup.setChecked(startup_enabled())
        self.confirm = QCheckBox("Ask me before deleting, overwriting or running risky commands")
        self.confirm.setChecked(bool(cfg.get("confirm_risky", True)))
        f.addRow("Hotword", self.hotword)
        f.addRow("", self.startup)
        f.addRow("", self.confirm)

    def apply(self, cfg: dict):
        cfg["hotword"] = self.hotword.text().strip() or "@sine"
        cfg["confirm_risky"] = self.confirm.isChecked()
        self.set_startup(self.startup.isChecked())

    def nextId(self):
        return -1


class SetupWizard(QWizard):
    def __init__(self, cfg: dict, startup_enabled, set_startup):
        super().__init__(None, Qt.WindowStaysOnTopHint | Qt.WindowCloseButtonHint)
        self.setWindowTitle("Set up Sine")
        self.setWizardStyle(QWizard.ModernStyle)
        self.setMinimumSize(620, 520)
        self.cfg = dict(cfg)
        self.welcome = WelcomePage()
        self.local = LocalPage(self.cfg)
        self.cloud = CloudPage(self.cfg)
        self.finish = FinishPage(self.cfg, startup_enabled, set_startup)
        for pid, page in ((WELCOME, self.welcome), (LOCAL, self.local), (CLOUD, self.cloud), (FINISH, self.finish)):
            self.setPage(pid, page)
        if cfg.get("kind") not in (None, "ollama"):
            self.welcome.cloud.setChecked(True)
            self.cloud.preset.setCurrentText(cfg.get("preset", ""))

    def result_cfg(self) -> dict:
        cfg = dict(self.cfg)
        (self.local if self.welcome.local.isChecked() else self.cloud).apply(cfg)
        cfg["models"] = {**cfg.get("models", {}), cfg["preset"]: cfg["model"]}
        self.finish.apply(cfg)
        cfg["setup_done"] = True
        return cfg
