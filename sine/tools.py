"""Things Sine can do on this computer. Each tool returns a string for the model."""
import ctypes
import difflib
import html
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import uuid
from ctypes import wintypes
from pathlib import Path

from .config import CONFIG_DIR, WORKSPACE

MEMORY_PATH = CONFIG_DIR / "memory.md"
MEMORY_LIMIT = 6000  # chars of memory injected into every prompt

NO_WINDOW = subprocess.CREATE_NO_WINDOW
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131 Safari/537.36"
RISKY_PS = re.compile(
    r"\b(Remove-Item|rm|del|erase|rd|rmdir|ri|Format-Volume|Clear-Content|Clear-Disk|Stop-Computer|"
    r"Restart-Computer|shutdown|reg\s+delete|Remove-ItemProperty|Set-ExecutionPolicy|Uninstall-\w+)\b",
    re.I,
)


# ---------------------------------------------------------------- folders
def _known_folder(guid: str) -> Path | None:
    class GUID(ctypes.Structure):
        _fields_ = [("d1", wintypes.DWORD), ("d2", wintypes.WORD), ("d3", wintypes.WORD), ("d4", ctypes.c_ubyte * 8)]

    u = uuid.UUID(guid)
    g = GUID(u.fields[0], u.fields[1], u.fields[2], (ctypes.c_ubyte * 8)(*u.bytes[8:]))
    out = ctypes.c_wchar_p()
    if ctypes.windll.shell32.SHGetKnownFolderPath(ctypes.byref(g), 0, None, ctypes.byref(out)) != 0:
        return None
    path = Path(out.value)
    ctypes.windll.ole32.CoTaskMemFree(out)
    return path


FOLDERS = {
    "home": Path.home(),
    "desktop": _known_folder("B4BFCC3A-DB2C-424C-B029-7FE99A87C641") or Path.home() / "Desktop",
    "documents": _known_folder("FDD39AD0-238F-46AF-ADB4-6C85480369C7") or Path.home() / "Documents",
    "downloads": _known_folder("374DE290-123F-4565-9164-39C4925E467B") or Path.home() / "Downloads",
    "pictures": _known_folder("33E28130-4E1E-4676-835A-98395C3BC3BB") or Path.home() / "Pictures",
    "music": _known_folder("4BD8D571-6D19-48D3-BE97-422220080E43") or Path.home() / "Music",
    "videos": _known_folder("18989B1D-99B5-455B-841C-AB7C74E4DDFC") or Path.home() / "Videos",
    "workspace": WORKSPACE,
}


def resolve(p: str) -> Path:
    p = os.path.expandvars(os.path.expanduser(str(p).strip().strip('"')))
    path = Path(p)
    if not path.is_absolute():
        first, *rest = path.parts or ("",)
        base = FOLDERS.get(first.lower())
        path = base.joinpath(*rest) if base else WORKSPACE / path
    return path


def _clip(text: str, n: int = 6000) -> str:
    text = text.strip()
    return text if len(text) <= n else text[: n // 2] + f"\n…[{len(text) - n} chars cut]…\n" + text[-n // 2 :]


class Denied(Exception):
    pass


# ---------------------------------------------------------------- tools
_start_apps: list[dict] | None = None


def _get_start_apps() -> list[dict]:
    global _start_apps
    if _start_apps is None:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "[Console]::OutputEncoding=[Text.Encoding]::UTF8; Get-StartApps | ConvertTo-Json -Compress"],
            capture_output=True, text=True, encoding="utf-8", creationflags=NO_WINDOW, timeout=30,
        ).stdout
        try:
            data = json.loads(out)
            _start_apps = data if isinstance(data, list) else [data]
        except ValueError:
            _start_apps = []
    return _start_apps


def open_target(target: str) -> str:
    """Open an app by name, a file/folder path, or a URL."""
    t = target.strip().strip('"')
    if re.match(r"^[a-z][a-z0-9+.-]*:(//|[^\\])", t, re.I) and not re.match(r"^[a-z]:\\", t, re.I):
        os.startfile(t)
        return f"opened {t}"
    path = resolve(t)
    if path.exists():
        os.startfile(str(path))
        return f"opened {path}"
    apps = _get_start_apps()
    names = {a["Name"].lower(): a for a in apps}
    low = t.lower().removesuffix(".exe")
    hit = names.get(low)
    if not hit:
        starts = [a for n, a in names.items() if n.startswith(low)]
        contains = [a for n, a in names.items() if low in n]
        close = difflib.get_close_matches(low, names, n=1, cutoff=0.75)
        hit = (starts or contains or [names[c] for c in close] or [None])[0]
    if hit:
        subprocess.Popen(["explorer.exe", f"shell:AppsFolder\\{hit['AppID']}"], creationflags=NO_WINDOW)
        return f"launched app '{hit['Name']}'"
    try:
        os.startfile(t)  # things on PATH / App Paths (notepad, calc, chrome...)
        return f"launched {t}"
    except OSError:
        near = difflib.get_close_matches(low, names, n=5, cutoff=0.4)
        return f"ERROR: no app or file called '{t}'. Similar apps: {', '.join(near) or 'none'}"


def run_powershell(command: str, timeout: int = 120, *, confirm) -> str:
    if RISKY_PS.search(command) and not confirm(f"Run this PowerShell?\n\n{command}"):
        raise Denied
    WORKSPACE.mkdir(parents=True, exist_ok=True)
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command",
             "[Console]::OutputEncoding=[Text.Encoding]::UTF8; $ProgressPreference='SilentlyContinue'; " + command],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            cwd=WORKSPACE, timeout=int(timeout), creationflags=NO_WINDOW,
        )
    except subprocess.TimeoutExpired:
        return f"ERROR: timed out after {timeout}s"
    out = (r.stdout or "") + (("\nSTDERR:\n" + r.stderr) if r.stderr.strip() else "")
    return _clip(f"exit code {r.returncode}\n{out}")


def _python_exe() -> str:
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe":
        exe = exe.with_name("python.exe")
    return str(exe)


def run_python(code: str, background: bool = False, timeout: int = 120) -> str:
    scripts = WORKSPACE / "scripts"
    scripts.mkdir(parents=True, exist_ok=True)
    path = scripts / time.strftime("script_%Y%m%d_%H%M%S.py")
    path.write_text(code, encoding="utf-8")
    if background:  # GUI apps / games / servers: own console window, don't wait
        subprocess.Popen(
            ["cmd", "/k", _python_exe(), str(path)],
            cwd=scripts, creationflags=subprocess.CREATE_NEW_CONSOLE,
        )
        return f"started {path} in its own window"
    try:
        r = subprocess.run(
            [_python_exe(), str(path)], capture_output=True, text=True, encoding="utf-8", errors="replace",
            cwd=scripts, timeout=int(timeout), creationflags=NO_WINDOW,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        )
    except subprocess.TimeoutExpired:
        return f"ERROR: timed out after {timeout}s (saved at {path}; use background=true for long-running programs)"
    out = r.stdout + (("\nSTDERR:\n" + r.stderr) if r.stderr.strip() else "")
    return _clip(f"saved {path}\nexit code {r.returncode}\n{out}")


def write_file(path: str, content: str, *, confirm) -> str:
    p = resolve(path)
    if p.exists() and not confirm(f"Overwrite this file?\n\n{p}"):
        raise Denied
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    return f"wrote {len(content)} chars to {p}"


def read_file(path: str) -> str:
    p = resolve(path)
    data = p.read_bytes()
    if b"\0" in data[:4096]:
        return f"{p} is a binary file ({len(data)} bytes)"
    return _clip(data.decode("utf-8", "replace"), 12000)


def list_dir(path: str = "home") -> str:
    p = resolve(path)
    rows = []
    for e in sorted(p.iterdir(), key=lambda e: (not e.is_dir(), e.name.lower()))[:300]:
        try:
            rows.append(f"{e.name}/" if e.is_dir() else f"{e.name}  ({e.stat().st_size:,} B)")
        except OSError:
            rows.append(e.name)
    return f"{p}:\n" + ("\n".join(rows) or "(empty)")


def make_dir(path: str) -> str:
    p = resolve(path)
    p.mkdir(parents=True, exist_ok=True)
    return f"created {p}"


def move(src: str, dst: str) -> str:
    s, d = resolve(src), resolve(dst)
    d.parent.mkdir(parents=True, exist_ok=True)
    return f"moved to {shutil.move(str(s), str(d))}"


def copy(src: str, dst: str) -> str:
    s, d = resolve(src), resolve(dst)
    d.parent.mkdir(parents=True, exist_ok=True)
    out = shutil.copytree(s, d, dirs_exist_ok=True) if s.is_dir() else shutil.copy2(s, d)
    return f"copied to {out}"


class _SHFILEOPSTRUCTW(ctypes.Structure):
    _fields_ = [
        ("hwnd", wintypes.HWND), ("wFunc", wintypes.UINT), ("pFrom", wintypes.LPCWSTR),
        ("pTo", wintypes.LPCWSTR), ("fFlags", ctypes.c_ushort), ("fAnyOperationsAborted", wintypes.BOOL),
        ("hNameMappings", ctypes.c_void_p), ("lpszProgressTitle", wintypes.LPCWSTR),
    ]


def delete(path: str, *, confirm) -> str:
    """Send to the Recycle Bin (recoverable)."""
    p = resolve(path)
    if not p.exists():
        return f"ERROR: {p} does not exist"
    if not confirm(f"Move to Recycle Bin?\n\n{p}"):
        raise Denied
    FO_DELETE, FOF_ALLOWUNDO, FOF_NOCONFIRMATION, FOF_SILENT, FOF_NOERRORUI = 3, 0x40, 0x10, 0x4, 0x400
    op = _SHFILEOPSTRUCTW(None, FO_DELETE, str(p) + "\0", None,
                          FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT | FOF_NOERRORUI)
    rc = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
    return f"moved {p} to the Recycle Bin" if rc == 0 else f"ERROR: delete failed (code {rc})"


def download(url: str, path: str = "") -> str:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=60) as r:
        name = ""
        cd = r.headers.get("Content-Disposition", "")
        m = re.search(r"filename\*?=(?:UTF-8'')?\"?([^\";]+)", cd)
        if m:
            name = urllib.parse.unquote(m.group(1))
        name = name or Path(urllib.parse.urlparse(r.url).path).name or "download"
        dest = resolve(path) if path else FOLDERS["downloads"] / name
        if dest.is_dir():
            dest = dest / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        with open(dest, "wb") as f:
            shutil.copyfileobj(r, f, 1 << 20)
    return f"downloaded {dest.stat().st_size:,} bytes to {dest}"


def _strip_html(s: str) -> str:
    s = re.sub(r"(?is)<(script|style|noscript|svg)[^>]*>.*?</\1>", " ", s)
    s = re.sub(r"(?s)<[^>]+>", " ", s)
    return re.sub(r"\s+", " ", html.unescape(s)).strip()


def search_web(query: str) -> str:
    req = urllib.request.Request(
        "https://lite.duckduckgo.com/lite/",
        data=urllib.parse.urlencode({"q": query}).encode(),
        headers={"User-Agent": UA, "Content-Type": "application/x-www-form-urlencoded"},
    )
    with urllib.request.urlopen(req, timeout=20) as r:
        page = r.read().decode("utf-8", "replace")
    results = []
    for m in re.finditer(r"""href="([^"]+)"\s+class=['"]result-link['"]>(.*?)</a>(?:.*?class=['"]result-snippet['"]>(.*?)</td>)?""",
                         page, re.S):
        href = html.unescape(m.group(1))
        q = urllib.parse.parse_qs(urllib.parse.urlparse(href).query)
        href = q.get("uddg", [href])[0]
        results.append(f"- {_strip_html(m.group(2))}\n  {href}\n  {_strip_html(m.group(3) or '')}")
        if len(results) == 8:
            break
    return "\n".join(results) or "no results"


def fetch_url(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=30) as r:
        ctype = r.headers.get("Content-Type", "")
        raw = r.read(3_000_000)
        final = r.url
    if "html" not in ctype and "text" not in ctype and "json" not in ctype:
        return f"{final} is {ctype} ({len(raw):,}+ bytes) — use download to save it"
    page = raw.decode("utf-8", "replace")
    if "html" not in ctype:
        return _clip(page)
    links = []
    for m in re.finditer(r'<a\s[^>]*href="([^"#][^"]*)"[^>]*>(.*?)</a>', page, re.S | re.I):
        text = _strip_html(m.group(2))[:80]
        link = urllib.parse.urljoin(final, html.unescape(m.group(1)))
        if link.startswith("http") and text:
            links.append(f"[{text}]({link})")
        if len(links) == 60:
            break
    return _clip(_strip_html(page), 5000) + "\n\nLINKS:\n" + "\n".join(links)


def read_memory() -> str:
    try:
        return MEMORY_PATH.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def remember(note: str) -> str:
    note = " ".join(note.split())
    if not note:
        return "ERROR: empty note"
    if note in read_memory():
        return "already remembered"
    MEMORY_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(MEMORY_PATH, "a", encoding="utf-8") as f:
        f.write(f"- {note}\n")
    size = len(read_memory())
    warn = f" Memory is {size} chars (limit {MEMORY_LIMIT}); forget stale notes." if size > MEMORY_LIMIT * 0.8 else ""
    return "remembered." + warn


def forget(text: str) -> str:
    lines = read_memory().splitlines()
    keep = [l for l in lines if text.lower() not in l.lower()]
    if len(keep) == len(lines):
        return f"no note contains '{text}'"
    MEMORY_PATH.write_text("\n".join(keep) + ("\n" if keep else ""), encoding="utf-8")
    return f"forgot {len(lines) - len(keep)} note(s)"


IMAGE_EXT = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".ico", ".svg"}


def show_folder(path: str = "home", *, show) -> str:
    p = resolve(path)
    if not p.is_dir():
        return f"ERROR: {p} is not a folder"
    show("folder", str(p))
    return f"showing {p} to the user in a file browser"


def show_image(path: str, *, show) -> str:
    p = resolve(path)
    if not p.is_file() or p.suffix.lower() not in IMAGE_EXT:
        return f"ERROR: {p} is not an image file"
    show("image", str(p))
    return f"showing {p} to the user"


# name -> (function, hooks it needs, arg spec, description)
TOOLS = {
    "open": (open_target, (), '{"target": str}',
             "Open an app by name (e.g. \"spotify\", \"notepad\"), a file or folder path, or a URL in the browser."),
    "run_powershell": (run_powershell, ("confirm",), '{"command": str, "timeout"?: int}',
                       "Run a PowerShell command and get its output. Use for anything without a dedicated tool "
                       "(installing with winget/pip, system info, bulk file ops, searching files)."),
    "run_python": (run_python, (), '{"code": str, "background"?: bool}',
                   "Save Python code to a script and run it, returning output. background=true for GUIs, games, "
                   "servers or anything long-running (opens its own window)."),
    "write_file": (write_file, ("confirm",), '{"path": str, "content": str}', "Create or overwrite a text file."),
    "read_file": (read_file, (), '{"path": str}', "Read a text file."),
    "list_dir": (list_dir, (), '{"path": str}', "List a folder."),
    "make_dir": (make_dir, (), '{"path": str}', "Create a folder (and parents)."),
    "move": (move, (), '{"src": str, "dst": str}', "Move or rename a file/folder."),
    "copy": (copy, (), '{"src": str, "dst": str}', "Copy a file/folder."),
    "delete": (delete, ("confirm",), '{"path": str}', "Send a file/folder to the Recycle Bin."),
    "download": (download, (), '{"url": str, "path"?: str}',
                 "Download a URL to a file (default: the Downloads folder)."),
    "search_web": (search_web, (), '{"query": str}', "Search the web; returns titles, URLs and snippets."),
    "fetch_url": (fetch_url, (), '{"url": str}', "Read a web page's text and links."),
    "remember": (remember, (), '{"note": str}',
                 "Save a short fact to your long-term memory (shown to you in every future chat)."),
    "forget": (forget, (), '{"text": str}', "Delete memory notes containing this text."),
    "show_folder": (show_folder, ("show",), '{"path": str}',
                    "Show the user a folder as a little file browser inside you (they can open, browse and drag "
                    "files out). Use when they want to see/find files, or after making/organising files."),
    "show_image": (show_image, ("show",), '{"path": str}', "Show the user an image file inside you."),
}


def call(name: str, args: dict, hooks: dict) -> str:
    """hooks: {"confirm": (message) -> bool, "show": (kind, path) -> None} supplied by the UI."""
    if name not in TOOLS:
        return f"ERROR: unknown tool '{name}'. Tools: {', '.join(TOOLS)}"
    fn, needs, _, _ = TOOLS[name]
    if not isinstance(args, dict):
        return "ERROR: args must be a JSON object"
    try:
        return fn(**args, **{h: hooks[h] for h in needs})
    except Denied:
        return "The user said NO to this action. Do not retry it; ask what they want instead."
    except TypeError as e:
        return f"ERROR: bad arguments for {name}: {e}. Expected {TOOLS[name][2]}"
    except Exception as e:
        return f"ERROR: {type(e).__name__}: {e}"
