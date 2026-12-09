"""pytest 全局准备：统一 sys.path 与默认模型 provider。

之前每个测试文件都重复一遍 os.environ / sys.path 样板，且依赖命令行前缀
``LLM_PROVIDER=mock``。这里在收集测试模块之前设好环境；显式设置的环境变量
仍然优先，因此「用真实假模型跑测试」的用法不受影响。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
for _path in (PROJECT_ROOT, PROJECT_ROOT / "scripts"):
    _entry = str(_path)
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

os.environ.setdefault("LLM_PROVIDER", "mock")
