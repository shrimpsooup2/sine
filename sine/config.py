"""Persistent settings stored in %APPDATA%/sine/config.json."""
import json
import os
from pathlib import Path

CONFIG_DIR = Path(os.environ.get("APPDATA", Path.home())) / "sine"
CONFIG_PATH = CONFIG_DIR / "config.json"
WORKSPACE = Path.home() / "sine-workspace"

# Presets shown in the settings window. "kind" picks the wire protocol.
CHATGPT = "ChatGPT (your plan)"
PRESETS = {
    "Ollama (local)": {"kind": "ollama", "base_url": "http://localhost:11434", "model": "deepseek-r1:8b"},
    CHATGPT: {"kind": "chatgpt", "base_url": "https://api.openai.com/v1", "model": ""},
    "OpenAI": {"kind": "openai", "base_url": "https://api.openai.com/v1", "model": "gpt-4o-mini"},
    "DeepSeek API": {"kind": "openai", "base_url": "https://api.deepseek.com/v1", "model": "deepseek-chat"},
    "Anthropic": {"kind": "anthropic", "base_url": "https://api.anthropic.com", "model": "claude-sonnet-4-5"},
    "OpenRouter": {"kind": "openai", "base_url": "https://openrouter.ai/api/v1", "model": "deepseek/deepseek-chat"},
    "Groq": {"kind": "openai", "base_url": "https://api.groq.com/openai/v1", "model": "llama-3.3-70b-versatile"},
    "Google Gemini": {"kind": "openai", "base_url": "https://generativelanguage.googleapis.com/v1beta/openai", "model": "gemini-2.5-flash"},
    "LM Studio (local)": {"kind": "openai", "base_url": "http://localhost:1234/v1", "model": ""},
    "Custom (OpenAI-compatible)": {"kind": "openai", "base_url": "", "model": ""},
}

DEFAULTS = {
    "preset": "Ollama (local)",
    "kind": "ollama",
    "base_url": "http://localhost:11434",
    "model": "deepseek-r1:8b",
    "api_keys": {},          # preset name -> key, so switching presets keeps keys
    "models": {},            # preset name -> last model used with it
    "effort": "medium",      # low / medium / high: step budget + reasoning (see providers.chat)
    "num_ctx": 16384,        # ollama context window
    # Env for the `ollama serve` Sine starts when Ollama isn't running. Vulkan because this
    # PC's NVIDIA driver (560.94) is too old for Ollama's CUDA build; remove after a driver update.
    "ollama_env": {"OLLAMA_VULKAN": "1", "OLLAMA_LLM_LIBRARY": "vulkan"},
    "confirm_risky": True,   # ask before deleting / risky shell commands
    "hotword": "@sine",
    "x": None,
    "y": None,
}


def load() -> dict:
    cfg = dict(DEFAULTS)
    try:
        cfg.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        pass
    cfg.pop("think", None)  # replaced by "effort"
    return cfg


def save(cfg: dict) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    os.replace(tmp, CONFIG_PATH)


def api_key(cfg: dict) -> str:
    return cfg.get("api_keys", {}).get(cfg.get("preset", ""), "")
