"""LINE 用 .env が読めているかだけ確認する（秘密は表示しない）。"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from dotenv import load_dotenv

_ROOT = Path(__file__).resolve().parent
load_dotenv(_ROOT / ".env")


def main() -> None:
    p = _ROOT / ".env"
    tok = os.environ.get("LINE_CHANNEL_ACCESS_TOKEN", "").strip()
    sec = os.environ.get("LINE_CHANNEL_SECRET", "").strip()
    print("folder:", _ROOT)
    print(".env file exists:", p.is_file())
    print("LINE_CHANNEL_SECRET:", "OK" if sec else "MISSING")
    print("LINE_CHANNEL_ACCESS_TOKEN:", "OK" if tok else "MISSING")
    if not tok or not sec:
        sys.exit(1)


if __name__ == "__main__":
    main()
