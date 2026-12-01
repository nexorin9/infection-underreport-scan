"""让 ``pytest`` 在未安装（``pip install -e .``）时也能找到 ``src/infection_scan``。"""

from __future__ import annotations

import sys
from pathlib import Path

SRC = Path(__file__).resolve().parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))
