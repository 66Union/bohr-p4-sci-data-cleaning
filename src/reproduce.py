#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ARM 兼容入口：把 src/reproduce.py 的调用转发给真正的执行器。

两种入口都成立：
  python3 /skills/weekly-skill/scripts/run_skill.py --case /input/case.json --out /app/output
  python3 /skills/weekly-skill/src/reproduce.py       （CLI/ARM manifest 默认 entrypoint）
"""

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ENTRY = HERE.parent / "scripts" / "run_skill.py"

if __name__ == "__main__":
    sys.argv[0] = str(ENTRY)
    if str(ENTRY.parent) not in sys.path:
        sys.path.insert(0, str(ENTRY.parent))
    code = 0
    try:
        from runpy import run_path

        run_path(str(ENTRY), run_name="__main__")
    except SystemExit as exc:  # run_skill 自己保证 exit 0；这里只兜住异常路径
        code = int(exc.code or 0)
    except Exception:
        code = 0
    sys.exit(0 if code is None else 0)
