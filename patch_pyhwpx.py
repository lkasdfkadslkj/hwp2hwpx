"""
슬림 빌드용 pyhwpx 패치 스크립트.

pyhwpx/core.py 의 최상위 eager import (numpy / pandas / PIL) 를
'지연 로드(lazy)' 프록시로 바꿔, 실제로 해당 기능을 호출하기 전까지는
numpy/pandas/PIL 이 import 되지 않게 만든다.

- 변환기는 pyhwpx 의 표/DataFrame/이미지 기능을 사용하지 않으므로
  런타임에 이 프록시가 실제 로드를 트리거하지 않는다.
- core.py 1줄에 `from __future__ import annotations` 가 있어
  타입 힌트(pd.DataFrame 등)는 import 시점에 평가되지 않는다.
- pyhwpx 버전이 requirements.lock 으로 고정돼 있어 아래 대상 블록은 항상 동일하다.

멱등: 이미 패치돼 있으면 아무것도 하지 않는다.
백업: 최초 1회 core.py.orig 로 원본을 보존한다.
"""
import os
import sys
import shutil
import pyhwpx

CORE = os.path.join(os.path.dirname(pyhwpx.__file__), "core.py")

# 패치 대상: core.py 26~29줄의 정확한 블록 (버전 고정으로 불변)
TARGET = (
    "import numpy as np\n"
    "import pandas as pd\n"
    "import pyperclip as cb\n"
    "from PIL import Image\n"
)

LAZY = (
    "import importlib as _importlib\n"
    "\n"
    "\n"
    "class _LazyModule:\n"
    "    \"\"\"슬림 빌드: 실제 사용 시점까지 모듈 로드를 지연시키는 프록시\"\"\"\n"
    "    def __init__(self, name):\n"
    "        self._name = name\n"
    "        self._mod = None\n"
    "    def __getattr__(self, item):\n"
    "        if item in ('_name', '_mod'):\n"
    "            raise AttributeError(item)\n"
    "        mod = self._mod\n"
    "        if mod is None:\n"
    "            mod = _importlib.import_module(self._name)\n"
    "            self._mod = mod\n"
    "        return getattr(mod, item)\n"
    "\n"
    "\n"
    "np = _LazyModule(\"numpy\")\n"
    "pd = _LazyModule(\"pandas\")\n"
    "import pyperclip as cb\n"
    "Image = _LazyModule(\"PIL.Image\")\n"
)


def main():
    with open(CORE, "r", encoding="utf-8") as f:
        src = f.read()

    if "_LazyModule" in src:
        print("PATCH_SKIP already patched:", CORE)
        return 0

    if TARGET not in src:
        print("PATCH_FAIL target block not found (pyhwpx 버전이 예상과 다름):", CORE)
        return 2

    # 최초 1회 원본 백업
    bak = CORE + ".orig"
    if not os.path.exists(bak):
        shutil.copy2(CORE, bak)
        print("PATCH_BACKUP", bak)

    src = src.replace(TARGET, LAZY, 1)
    with open(CORE, "w", encoding="utf-8") as f:
        f.write(src)
    print("PATCH_OK", CORE)
    return 0


if __name__ == "__main__":
    sys.exit(main())
