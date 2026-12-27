"""Thin launcher for the flograph visual programming environment.

Dispatches through `flograph.cli`, so `python main.py run flow.flograph`
runs a flow headless just as `flograph run flow.flograph` does.

It starts the flograph that lies beside it, whether or not one is installed: a
desktop shortcut or a schedule made from a checkout names this file.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from flograph.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
