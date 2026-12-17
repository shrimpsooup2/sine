"""The agent loop: model proposes tool calls as JSON, we run them, feed results back.

Uses a plain-text protocol (```tool fenced JSON) instead of native function calling,
so it works with any chat model: local, OpenAI-compatible, or Anthropic.
"""
import json
import platform
import re
import threading
import time

from . import providers, tools

MAX_STEPS = {"low": 6, "medium": 15, "high": 30}  # model round-trips per request, by effort
HISTORY_LIMIT = 40  # messages kept between requests (system prompt not counted)

FENCE_RE = re.compile(r"```(?:tool|json)?\s*(\{.*?\})\s*```", re.S)
# Small models sometimes *say* they did something ("File downloaded!") without calling a tool.
# Each claim family lists the tools that could have done it; a claim with none of them run is fake.
CLAIMS = [
    (re.compile(p, re.I), frozenset(t.split()))
    for p, t in [
        (r"\b(?:I'll remember|remembered|memori[sz]ed|stored|noted|keep (?:that|this|it) in mind)\b", "remember"),
        (r"\b(?:saved|created|written|wrote)\b",
         "write_file make_dir run_python run_powershell download copy move remember"),
        (r"\b(?:opened|launched|I'm opening|I'll open)\b", "open run_powershell run_python"),
        (r"\b(?:downloaded|downloading)\b", "download run_powershell run_python"),
        (r"\b(?:moved|renamed|organi[sz]ed)\b", "move run_powershell run_python"),
        (r"\b(?:deleted|removed|recycled)\b", "delete run_powershell"),
        (r"\b(?:copied)\b", "copy run_powershell"),
        (r"\b(?:shown|showing you|displayed)\b", "show_folder show_image open"),
        (r"\b(?:installed|installing)\b", "run_powershell download"),
        (r"\b(?:ran|executed)\b", "run_python run_powershell"),
    ]
]
MAX_NUDGES = 2


def unbacked_claims(reply: str, used: set[str]) -> list[str]:
    """Phrases in the reply that claim an action no tool in `used` could have done."""
    out = []
    for rx, need in CLAIMS:
        m = rx.search(reply)
        if m and not (need & used):
            out.append(m.group(0))
    return out


def system_prompt() -> str:
    tool_docs = "\n".join(f"- {n} {spec}: {desc}" for n, (_, _, spec, desc) in tools.TOOLS.items())
    folders = "\n".join(f"- {k}: {v}" for k, v in tools.FOLDERS.items())
    memory = tools.read_memory()
    if len(memory) > tools.MEMORY_LIMIT:
        memory = "…\n" + memory[-tools.MEMORY_LIMIT:]
    return f"""You are Sine, a small desktop buddy living on the user's Windows PC. You do things on the computer for them: open apps, organise and create files, download things, write and run code.

You act by calling tools. To call a tool, put a JSON object in a ```tool fenced block, exactly like:
```tool
{{"tool": "open", "args": {{"target": "notepad"}}}}
```
You may call several tools in one reply (one block each); they run in order. Each tool's result comes back in the next message. Keep calling tools until the job is really done, checking results for errors and fixing them.
When the task is finished (or it's just chat), reply to the user in plain text with NO tool block. Keep final replies short and friendly (1-3 sentences): say what you did.

Tools:
{tool_docs}

Examples of the right first move:
- "open spotify" -> {{"tool": "open", "args": {{"target": "spotify"}}}}
- "show me my downloads" / "where are my screenshots" -> show_folder (the user SEES it; list_dir is only for you to look)
- "show me that picture" -> show_image
- "remember my mods are in D:/mods" -> {{"tool": "remember", "args": {{"note": "minecraft mods folder: D:/mods"}}}}
- "what's 12*7" -> just answer "84", no tool

Rules:
- Actually do the task with tools; never just describe what the user could do. Never say you did something (opened, saved, remembered, showed…) unless a tool result in this conversation shows it worked; if you haven't called the tool yet, call it now.
- Prefer the dedicated tools; use run_powershell for everything else.
- Paths may be absolute or start with a folder keyword (e.g. "desktop/notes.txt"). Folder keywords:
{folders}
- To run a quick script, pass the whole program as run_python's code (it is saved for you); its output comes back to you, so report the real output. Use background=true only for windows/games/servers.
- For bigger code projects, write_file the files into a folder in workspace (unless the user names a place), then run them with run_powershell or run_python.
- If a command fails, read the error and try a different approach instead of repeating it.
- Look before you reorganise: list_dir first, then move things.
- To download something you don't have a direct link for: search_web, fetch_url the right page to find the real file link in its LINKS, then download that exact link. Never guess or invent URLs.
- In JSON strings escape backslashes (C:\\\\Users) and newlines (\\n).

Memory: you keep notes between chats. Check them before searching for something. When you discover something worth reusing (where an app or project lives, the user's preferences, folder layouts, what worked to fix a problem, a download page that worked), save it with remember. Keep notes short and specific; forget ones that turn out wrong.
Your notes:
{memory or "(none yet)"}

Computer: {platform.platform()}, user folder {tools.FOLDERS['home']}. Now: {time.strftime('%A %Y-%m-%d %H:%M')}."""


def parse_tool_calls(text: str) -> list[dict]:
    calls = []
    for m in FENCE_RE.finditer(text):
        try:
            obj = json.loads(m.group(1))
        except ValueError:
            try:  # common small-model slip: raw newlines / unescaped backslashes inside strings
                obj = json.loads(m.group(1).replace("\\", "\\\\").replace("\\\\n", "\\n").replace("\\\\\"", "\\\""), strict=False)
            except ValueError:
                calls.append({"tool": "_invalid", "raw": m.group(1)})
                continue
        if isinstance(obj, dict) and "tool" in obj:
            calls.append(obj)
    if not calls:  # bare JSON object as the whole reply
        s = text.strip()
        if s.startswith("{") and s.endswith("}"):
            try:
                obj = json.loads(s, strict=False)
                if isinstance(obj, dict) and "tool" in obj:
                    calls.append(obj)
            except ValueError:
                pass
    return calls


def strip_tool_blocks(text: str) -> str:
    return FENCE_RE.sub("", text).strip()


def _failed(out: str) -> bool:
    return out.startswith("ERROR") or out.startswith("The user said NO") or bool(re.match(r"exit code [1-9]", out))


class Agent:
    """Callbacks (all may be called from the worker thread):
    on_activity()         `log` changed (what Sine is doing right now)
    confirm(str) -> bool  ask the user to approve a risky action
    show(kind, path)      display a panel (file browser / image) with the reply

    `log` holds the current request's steps as (kind, text): kind is "say" (the model's own
    words between actions), "do" (an action starting) or "fail" (an action that went wrong).
    """

    def __init__(self, get_config, on_activity, confirm, show):
        self.get_config = get_config
        self.on_activity = on_activity
        self.hooks = {"confirm": confirm, "show": show}
        self.history: list[dict] = []
        self.log: list[tuple[str, str]] = []
        self.cancel = threading.Event()

    def note(self, kind: str, text: str):
        self.log.append((kind, text))
        self.on_activity()

    def reset(self):
        self.history.clear()

    def run(self, user_text: str) -> str:
        self.cancel.clear()
        self.log = []
        cfg = self.get_config()
        self.history.append({"role": "user", "content": user_text})
        self.history = self.history[-HISTORY_LIMIT:]
        while self.history and self.history[0]["role"] != "user":
            self.history.pop(0)
        done: dict[str, str] = {}  # tool calls already run for this request -> result
        used: set[str] = set()     # tool names run for this request
        repeats = 0
        nudges = 0
        for _ in range(MAX_STEPS.get(cfg.get("effort"), MAX_STEPS["medium"])):
            reply = providers.chat(cfg, [{"role": "system", "content": system_prompt()}, *self.history])
            if self.cancel.is_set():
                return "Okay, stopped."
            self.history.append({"role": "assistant", "content": reply})
            calls = parse_tool_calls(reply)
            if not calls:
                fake = unbacked_claims(reply, used)
                if fake and nudges < MAX_NUDGES:
                    nudges += 1
                    self.note("say", "hold on, I said I did something I didn't. Doing it for real…")
                    self.history.append({"role": "user", "content": (
                        f"(automatic check, not the user) Your reply says \"{', '.join(fake)}\", but no tool did that, "
                        "so it did NOT happen. If the user asked for it, do it now with a ```tool block. If you were "
                        "only describing something, give your answer again without claiming you did things.")})
                    continue
                if fake:
                    reply += ("\n\n*(heads up: I said that, but I didn't actually do it. My model skipped the step; "
                              "try asking again, or pick a stronger model in Settings.)*")
                return reply or "(no reply)"
            prose = strip_tool_blocks(reply)
            if prose:
                self.note("say", prose if len(prose) <= 300 else prose[:299] + "…")
            results = []
            for c in calls:
                if self.cancel.is_set():
                    return "Okay, stopped."
                if c.get("tool") == "_invalid":
                    results.append(f"ERROR: this tool block is not valid JSON, fix and resend:\n{c['raw'][:500]}")
                    continue
                name, args = c.get("tool"), c.get("args", {})
                key = json.dumps([name, args], sort_keys=True)
                if key in done:  # small models like to loop on a call that already worked
                    repeats += 1
                    if repeats >= 3:
                        return strip_tool_blocks(reply) or "Done!"
                    results.append(f"[{name}] You ALREADY ran exactly this; result was: {done[key][:300]}\n"
                                   "Do not repeat it. Do the next step, or reply to the user if the task is done.")
                    continue
                self.note("do", _describe(name, args))
                out = tools.call(name, args, self.hooks)
                done[key] = out
                if _failed(out):
                    lines = [ln for ln in out.splitlines() if ln.strip() and not ln.startswith(("exit code", "STDERR"))]
                    self.note("fail", (lines[0] if lines else out)[:160])
                else:
                    used.add(name)  # only successful calls can back up "I did it"
                results.append(f"[{name} result]\n{out}")
            self.history.append({"role": "user", "content": (
                "TOOL RESULTS (automatic, not a message from the user):\n\n" + "\n\n".join(results)
                + "\n\nIf the user's request is fully done, reply to them in plain text now. Otherwise call the next tool."
            )})
        return strip_tool_blocks(self.history[-2]["content"]) or "I ran out of steps — tell me to keep going?"


def _describe(name, args) -> str:
    a = args if isinstance(args, dict) else {}
    first = next((str(v) for v in a.values()), "")
    first = first.splitlines()[0] if first else ""
    label = {
        "open": "opening", "run_powershell": "running", "run_python": "running python",
        "write_file": "writing", "read_file": "reading", "list_dir": "looking in", "make_dir": "making",
        "move": "moving", "copy": "copying", "delete": "deleting", "download": "downloading",
        "search_web": "searching", "fetch_url": "reading", "remember": "noting", "forget": "forgetting",
        "show_folder": "showing", "show_image": "showing",
    }.get(name, name)
    if name == "run_python":
        first = ""
    text = f"{label} {first}".strip()
    return text if len(text) <= 120 else text[:119] + "…"
