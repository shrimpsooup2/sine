# Sine

A little hand-drawn desktop buddy for Windows that does things on your computer: opens apps, creates and
reorganises files, downloads things, writes and runs code, and shows you folders and pictures.

Works with any model: a local one through [Ollama](https://ollama.com) (default: `deepseek-r1:8b`), your
ChatGPT plan, or a cloud API (OpenAI, DeepSeek, Anthropic, Gemini, OpenRouter, Groq, LM Studio, or any
OpenAI-compatible endpoint).

## Install

```powershell
git clone https://github.com/shrimpsooup2/sine
cd sine
powershell -ExecutionPolicy Bypass -File install.ps1
```

Needs Python 3.10+. The first launch opens a setup wizard that helps you pick and download a local model
(it shows which ones fit your GPU) or connect a cloud provider.

To connect a cloud provider, pick it in the wizard or in Settings:

- **ChatGPT (your plan):** click **Continue with ChatGPT**, sign in in your browser and allow Sine to use your
  plan ([Sign in with ChatGPT](https://help.openai.com/en/articles/20001542-using-your-chatgpt-plan-in-other-apps-and-sites)).
  Needs a Go, Plus, Pro or Business plan; usage counts toward your plan's limits, and you can cap or disconnect
  Sine in ChatGPT's settings. Sine keeps the sign-in in `%APPDATA%\sine\chatgpt.json`.
- **OpenRouter:** click **Log in…**, sign in in your browser and click Authorize, and Sine gets a key for your
  account automatically.
- **OpenAI, DeepSeek, Anthropic, Gemini, Groq:** click **Log in…** and Sine opens your provider's API-keys page.
  Create a key and copy it, and Sine picks it up from the clipboard and tests it. (Anthropic doesn't allow
  other apps to sign in with a Claude Pro/Max plan, so Claude needs an API key.)

## Using it

| Do this | It does |
| --- | --- |
| Click Sine | an ear pops out with a speech bubble; type, press Enter (Shift+Enter for a new line) |
| Type `@sine` anywhere | same, from any app (the `@sine` you typed is erased) |
| Drag Sine | moves it; the speech bubble opens toward whichever side of the screen has room |
| Click while it's working | its wavy mouth opens to show what it's doing right now; click again to close |
| Double-click while it's working | stop |
| Right-click / tray icon | browse files, new chat, settings, setup wizard, memory, workspace, start with Windows, quit |
| Esc | close the bubble or reply |

Faces: idle (flat mouth), thinking (wavy sine mouth, which opens up to show its steps when you click it),
replying (mouth opens into a box holding the answer, and any folder or picture Sine shows you), listening
(ear + speech bubble).

## What it can do

`open` apps / files / URLs · `run_powershell` · `run_python` · `write_file` / `read_file` / `list_dir` /
`make_dir` / `move` / `copy` · `delete` (to the Recycle Bin) · `download` · `search_web` / `fetch_url` ·
`show_folder` (a file browser in its mouth; double-click to open, drag files out) · `show_image` ·
`remember` / `forget`.

With "ask before risky actions" on (default), deleting, overwriting files and risky PowerShell commands
(`Remove-Item`, `shutdown`, `reg delete`, …) ask you first.

## Memory

Sine keeps short notes between chats in `%APPDATA%\sine\memory.md` (where things live, your preferences, what
worked) and reads them before every request, so it doesn't have to go looking again. Edit the file from the
right-click menu (Open memory).

## Files

- `%APPDATA%\sine\config.json`: settings and API keys (stored only on this PC)
- `%APPDATA%\sine\memory.md`: memory notes
- `%APPDATA%\sine\sine.log`: errors
- `~\sine-workspace`: scripts and code projects Sine makes

## Notes on local models

- Sine skips the long "thinking" phase of reasoning models (like DeepSeek R1) by default because it can take
  minutes per step. Turn it on in Settings if you want slower but more careful answers.
- Small local models sometimes claim they did something without doing it. Sine checks replies against the
  tools that actually ran, asks the model to really do it, and tells you if it still didn't.
- If Ollama isn't running, Sine starts `ollama serve` itself. On older NVIDIA drivers Ollama's CUDA backend
  can crash ("PTX was compiled with an unsupported toolchain"), so by default Sine starts it with the Vulkan
  backend (`ollama_env` in `config.json`). After updating your GPU driver you can delete `ollama_env` to use CUDA.
