"""Model backends. Every backend takes OpenAI-style messages and returns plain text.

kinds:
  ollama     native Ollama /api/chat (lets us set context size + thinking)
  openai     any OpenAI-compatible /chat/completions endpoint
             (OpenAI, DeepSeek API, OpenRouter, Groq, Gemini, LM Studio, ...)
  anthropic  Anthropic /v1/messages
  chatgpt    the user's ChatGPT plan via Sign in with ChatGPT + the Responses API (see chatgpt.py)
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

from . import chatgpt, config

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


EFFORTS = ("low", "medium", "high")
# Anthropic extended-thinking budget per effort (None = off)
ANTHROPIC_THINKING = {"low": None, "medium": 2048, "high": 8192}

_unsupported: set[tuple[str, str, str]] = set()  # (base, model, param) the server rejected


def _post_with_optional(url: str, body: dict, headers: dict, param: str, base: str, model: str) -> dict:
    """POST, dropping an optional `param` if this server/model rejects it (and remembering that)."""
    tag = (base, model, param)
    if tag in _unsupported:
        body.pop(param, None)
    if param not in body:
        return _post(url, body, headers)
    try:
        return _post(url, body, headers)
    except ProviderError as e:
        msg = str(e).lower()
        if "http 4" not in msg or not (param.split("_")[0] in msg or "unsupported" in msg or "unknown" in msg
                                       or "unrecognized" in msg or "extra" in msg):
            raise
        _unsupported.add(tag)
        body.pop(param)
        return _post(url, body, headers)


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
    effort = cfg.get("effort", "medium")
    if not model:
        raise ProviderError("No model set. Right-click Sine → Model.")

    if kind == "ollama":
        ensure_ollama(cfg)
        think = effort == "high"  # local reasoning can take minutes per step, so only on high
        body = {
            "model": model,
            "messages": messages,
            "stream": False,
            "options": {"num_ctx": int(cfg.get("num_ctx", 16384)), "temperature": 0.3},
            "think": think,
        }
        if not think and _ollama_can_think(base, model):
            # Some reasoning models (deepseek-r1) ignore think=false; an empty think block
            # as the start of the reply skips the reasoning.
            body["messages"] = [*messages, {"role": "assistant", "content": "<think>\n\n</think>\n\n"}]
        data = _post_with_optional(f"{base}/api/chat", body, {}, "think", base, model)
        return _clean(data["message"]["content"])

    if kind == "openai":
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        body = {"model": model, "messages": messages, "reasoning_effort": effort}
        data = _post_with_optional(f"{base}/chat/completions", body, headers, "reasoning_effort", base, model)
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
        body = {"model": model, "system": system, "messages": convo, "max_tokens": 4096}
        budget = ANTHROPIC_THINKING.get(effort)
        if budget:
            body["thinking"] = {"type": "enabled", "budget_tokens": budget}
            body["max_tokens"] = budget + 4096
        data = _post_with_optional(f"{base}/v1/messages", body,
                                   {"x-api-key": key, "anthropic-version": "2023-06-01"}, "thinking", base, model)
        return _clean("".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text"))

    if kind == "chatgpt":
        system = "\n\n".join(m["content"] for m in messages if m["role"] == "system")
        body = {
            "model": model,
            "instructions": system,
            "input": [{"role": m["role"], "content": m["content"]} for m in messages if m["role"] != "system"],
            "store": False,
            "stream": True,
            "reasoning": {"effort": effort},
        }
        if (base, model, "reasoning") in _unsupported:
            body.pop("reasoning")
        try:
            return _clean(_chatgpt_responses(f"{base}/responses", body))
        except _Unsupported as e:
            if e.param != "reasoning" or "reasoning" not in body:
                raise ProviderError(str(e)) from None
            _unsupported.add((base, model, "reasoning"))
            body.pop("reasoning")
            return _clean(_chatgpt_responses(f"{base}/responses", body))

    raise ProviderError(f"Unknown provider kind: {kind}")


class _Unsupported(ProviderError):
    def __init__(self, msg: str, param: str | None):
        super().__init__(msg)
        self.param = param


CHATGPT_ERRORS = {
    "subscription_sharing_usage_limit_exceeded":
        f"You've hit your ChatGPT usage limit for Sine. Check {chatgpt.USAGE_URL}",
    "subscription_sharing_user_not_eligible":
        "Your ChatGPT plan can't be used in apps (it needs Go, Plus, Pro or Business, and your workspace may block it).",
    "subscription_sharing_usage_unavailable": "ChatGPT couldn't check your usage right now. Try again in a bit.",
    "subscription_sharing_user_unavailable": "ChatGPT is temporarily unavailable. Try again in a bit.",
    "subscription_sharing_invalid_user": "ChatGPT didn't accept the sign-in. Sign in again in Settings.",
}


def _chatgpt_error(status: int | None, err: dict) -> ProviderError:
    code, param = err.get("code"), err.get("param")
    detail = err.get("message") or err.get("detail") or ""
    if code == "subscription_sharing_unsupported_capability":
        return _Unsupported(f"ChatGPT doesn't support {param or 'part of this request'}: {detail}", param)
    if code in CHATGPT_ERRORS:
        return ProviderError(CHATGPT_ERRORS[code])
    if status == 401:
        return ProviderError("ChatGPT didn't accept the sign-in. Sign in again in Settings.")
    return ProviderError(f"ChatGPT error{f' {status}' if status else ''}: {code or ''} {detail}".strip())


def _chatgpt_responses(url: str, body: dict) -> str:
    """POST a streaming Responses request with the ChatGPT access token; returns the output text."""
    try:
        token = chatgpt.access_token()
    except (chatgpt.NotSignedIn, ConnectionError) as e:
        raise ProviderError(str(e)) from None
    req = urllib.request.Request(url, json.dumps(body).encode(), {
        "Authorization": f"Bearer {token}", "Content-Type": "application/json", "Accept": "text/event-stream",
    })
    try:
        resp = urllib.request.urlopen(req, timeout=900)
    except urllib.error.HTTPError as e:
        try:
            data = json.loads(e.read())
        except ValueError:
            data = {}
        raise _chatgpt_error(e.code, data.get("error") if isinstance(data.get("error"), dict) else data) from None
    except urllib.error.URLError as e:
        raise ProviderError(f"Can't reach ChatGPT: {e.reason}") from None
    text: list[str] = []
    with resp:
        for raw in resp:
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if payload == "[DONE]":
                break
            ev = json.loads(payload)
            kind = ev.get("type")
            if kind == "response.output_text.delta":
                text.append(ev.get("delta", ""))
            elif kind == "response.completed":
                return "".join(text)
            elif kind in ("response.failed", "response.incomplete", "error"):
                err = (ev.get("response") or {}).get("error") or ev.get("error") or ev
                if kind == "response.incomplete":
                    reason = ((ev.get("response") or {}).get("incomplete_details") or {}).get("reason")
                    err = {"code": "incomplete", "message": reason or ""}
                raise _chatgpt_error(None, err if isinstance(err, dict) else {"message": str(err)})
    raise ProviderError("ChatGPT stopped before finishing the reply.")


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
        if cfg["kind"] == "chatgpt":  # the account's own catalog, in the server's order
            req = urllib.request.Request(f"{base}/models", headers={"Authorization": f"Bearer {chatgpt.access_token()}"})
            with urllib.request.urlopen(req, timeout=10) as r:
                return [m["slug"] for m in json.load(r)["models"] if m.get("visibility") == "list"]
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
