"""Model backends. Every backend takes OpenAI-style messages and returns plain text.

kinds:
  ollama     native Ollama /api/chat (lets us set context size + thinking)
  openai     any OpenAI-compatible /chat/completions endpoint
             (OpenAI, DeepSeek API, OpenRouter, Groq, Gemini, LM Studio, ...)
  anthropic  Anthropic /v1/messages
"""
import json
import os
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from . import config

THINK_RE = re.compile(r"<think>.*?</think>", re.S)


class ProviderError(Exception):
    pass


def _post(url: str, body: dict, headers: dict, timeout: float = 900) -> dict:
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", **headers},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:500]
        raise ProviderError(f"HTTP {e.code} from {url}: {detail}") from None
    except urllib.error.URLError as e:
        raise ProviderError(f"Can't reach {url}: {e.reason}") from None


def _ollama_up(base: str) -> bool:
    try:
        with urllib.request.urlopen(f"{base}/api/version", timeout=2):
            return True
    except Exception:
        return False


def ensure_ollama(cfg: dict) -> None:
    """Start a local `ollama serve` in the background if it isn't running."""
    base = cfg["base_url"].rstrip("/")
    if urllib.parse.urlparse(base).hostname not in ("localhost", "127.0.0.1") or _ollama_up(base):
        return
    exe = shutil.which("ollama") or str(Path(os.environ.get("LOCALAPPDATA", "")) / "Programs/Ollama/ollama.exe")
    if not Path(exe).exists():
        raise ProviderError("Ollama isn't installed. Get it from https://ollama.com/download")
    env = {**os.environ, **{k: str(v) for k, v in cfg.get("ollama_env", {}).items()}}
    subprocess.Popen([exe, "serve"], env=env, creationflags=subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True)
    for _ in range(40):
        time.sleep(0.5)
        if _ollama_up(base):
            return
    raise ProviderError("Started Ollama but it didn't come up on " + base)


_thinking_models: dict[str, bool] = {}


def _ollama_can_think(base: str, model: str) -> bool:
    if model not in _thinking_models:
        try:
            info = _post(f"{base}/api/show", {"model": model}, {}, timeout=10)
            _thinking_models[model] = "thinking" in info.get("capabilities", [])
        except ProviderError:
            _thinking_models[model] = False
    return _thinking_models[model]


def _clean(text: str) -> str:
    text = THINK_RE.sub("", text or "")
    # Some servers emit only the closing tag when the opening one was in the prompt.
    if "</think>" in text:
        text = text.split("</think>", 1)[1]
    return text.strip()


def chat(cfg: dict, messages: list[dict]) -> str:
    kind = cfg["kind"]
    base = cfg["base_url"].rstrip("/")
    model = cfg["model"]
    key = config.api_key(cfg)
    if not model:
        raise ProviderError("No model set. Right-click Sine → Settings.")

    if kind == "ollama":
        ensure_ollama(cfg)
        body = {
            "model": model,
            "messages": messages,
            "stream": False,
            "options": {"num_ctx": int(cfg.get("num_ctx", 16384)), "temperature": 0.3},
            "think": bool(cfg.get("think")),
        }
        if not cfg.get("think") and _ollama_can_think(base, model):
            # Some reasoning models (deepseek-r1) ignore think=false; an empty think block
            # as the start of the reply skips the (often minutes-long) reasoning.
            body["messages"] = [*messages, {"role": "assistant", "content": "<think>\n\n</think>\n\n"}]
        try:
            data = _post(f"{base}/api/chat", body, {})
        except ProviderError as e:
            if "think" not in str(e).lower():
                raise
            body.pop("think")  # model has no thinking mode
            data = _post(f"{base}/api/chat", body, {})
        return _clean(data["message"]["content"])

    if kind == "openai":
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        data = _post(f"{base}/chat/completions", {"model": model, "messages": messages}, headers)
        try:
            return _clean(data["choices"][0]["message"]["content"])
        except (KeyError, IndexError, TypeError):
            raise ProviderError(f"Unexpected response: {str(data)[:300]}") from None

    if kind == "anthropic":
        system = "\n\n".join(m["content"] for m in messages if m["role"] == "system")
        convo: list[dict] = []
        for m in messages:
            if m["role"] == "system":
                continue
            if convo and convo[-1]["role"] == m["role"]:  # API requires alternation
                convo[-1]["content"] += "\n\n" + m["content"]
            else:
                convo.append({"role": m["role"], "content": m["content"]})
        data = _post(
            f"{base}/v1/messages",
            {"model": model, "system": system, "messages": convo, "max_tokens": 4096},
            {"x-api-key": key, "anthropic-version": "2023-06-01"},
        )
        return _clean("".join(b.get("text", "") for b in data.get("content", [])))

    raise ProviderError(f"Unknown provider kind: {kind}")


def ollama_installed() -> bool:
    exe = shutil.which("ollama") or str(Path(os.environ.get("LOCALAPPDATA", "")) / "Programs/Ollama/ollama.exe")
    return Path(exe).exists()


def pull_model(cfg: dict, model: str, on_progress) -> None:
    """Download an Ollama model; on_progress(status: str, fraction: float | None)."""
    ensure_ollama(cfg)
    base = cfg["base_url"].rstrip("/")
    req = urllib.request.Request(f"{base}/api/pull", data=json.dumps({"model": model}).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=3600) as r:
            for line in r:
                if not line.strip():
                    continue
                ev = json.loads(line)
                if "error" in ev:
                    raise ProviderError(ev["error"])
                total, done = ev.get("total"), ev.get("completed")
                on_progress(ev.get("status", ""), done / total if total and done is not None else None)
    except urllib.error.URLError as e:
        raise ProviderError(f"Download failed: {e}") from None


def list_models(cfg: dict) -> list[str]:
    """Best-effort model list for the settings dropdown."""
    base = cfg["base_url"].rstrip("/")
    key = config.api_key(cfg)
    try:
        if cfg["kind"] == "ollama":
            ensure_ollama(cfg)
            with urllib.request.urlopen(f"{base}/api/tags", timeout=3) as r:
                return [m["name"] for m in json.load(r)["models"]]
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        if cfg["kind"] == "anthropic":
            headers = {"x-api-key": key, "anthropic-version": "2023-06-01"}
            url = f"{base}/v1/models"
        else:
            url = f"{base}/models"
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=5) as r:
            return sorted(m["id"] for m in json.load(r)["data"])
    except Exception:
        return []
