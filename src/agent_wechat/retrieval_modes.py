"""统一检索的模式常量（轻量模块，不 import 任何重依赖）。

单独成文件是为了让 CLI 构造 argparse 时只加载这几个字符串，不连带拉入 `retrieval`
（它依赖 media / cryptography / appmsg / vector 等，CLI 冷启动约多付 99ms CPU）。
`retrieval.MODES` 仍从本模块重导出，保持既有公开面。
"""
from __future__ import annotations

MODES = ("keyword", "semantic", "hybrid")
