"""brushctl."""
from __future__ import annotations

import os as _os
from pathlib import Path as _Path

# 便携式浏览器：仓库里的 runtime/playwright-browsers 是随包带的 Chromium，
# 换机器解压即用，不需要联网跑 `playwright install`。
#
# 为什么必须在这里设：Playwright 在 import 时就把 browsers 路径算好并缓存了，
# 之后再改环境变量不生效。本模块是整包的入口，任何 `from playwright...` 都
# 排在它后面，所以这里是唯一能确保生效的位置。
# 显式设过 PLAYWRIGHT_BROWSERS_PATH 的（CI、多版本共存、原生安装）保持原样。
_BUNDLED = _Path(__file__).resolve().parent.parent / "runtime" / "playwright-browsers"
if _BUNDLED.is_dir() and not _os.environ.get("PLAYWRIGHT_BROWSERS_PATH"):
    _os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(_BUNDLED)
