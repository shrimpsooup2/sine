"""Launch Sine (pythonw sine.pyw: no console window)."""
import sys
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from sine import config  # noqa: E402

config.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
if sys.stderr is None or sys.executable.lower().endswith("pythonw.exe"):
    sys.stdout = sys.stderr = open(config.CONFIG_DIR / "sine.log", "a", encoding="utf-8", buffering=1)

try:
    from sine.app import main

    sys.exit(main())
except Exception:
    traceback.print_exc()
    raise
