"""Sandbox entrypoint for predicted-perps-week-01 (Python 3.13, stdlib only).

The make.fun sandbox is offline and takes no secrets. Its only job here is to
copy the bind receipt PREDICTED.json from the repository root (/bot) to
/output/PREDICTED.json, byte for byte. The live perps bot is python/main.py
and runs on the entrant's own machine against https://api.predicted.gg.
"""

from __future__ import annotations

import os
from pathlib import Path
import sys


def main() -> int:
    bot_dir = Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot"))
    output_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    src = bot_dir / "PREDICTED.json"
    dst = output_dir / "PREDICTED.json"
    try:
        payload = src.read_bytes()
    except OSError as exc:
        print(f"cannot read {src}: {exc}", file=sys.stderr)
        return 1
    if not payload:
        print(f"{src} is empty", file=sys.stderr)
        return 1
    try:
        output_dir.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(payload)
    except OSError as exc:
        print(f"cannot write {dst}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
