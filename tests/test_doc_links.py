"""仓库 Markdown 文档里的相对链接必须指向存在的文件或目录。

只查相对路径链接（http(s) / mailto / 纯锚点跳过），锚点部分忽略。
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from urllib.parse import unquote

import pytest

ROOT = Path(__file__).resolve().parent.parent
_LINK = re.compile(r"\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
_FENCE = re.compile(r"^(```|~~~)")


def _tracked_markdown() -> list[Path]:
    out = subprocess.run(
        ["git", "ls-files", "*.md"], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout
    return [ROOT / p for p in out.splitlines() if p]


def _relative_links(path: Path) -> list[tuple[int, str]]:
    links: list[tuple[int, str]] = []
    in_fence = False
    for no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if _FENCE.match(line.lstrip()):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        line = re.sub(r"`[^`]*`", "", line)  # 行内代码里的 ](…) 不是链接
        for m in _LINK.finditer(line):
            target = m.group(1)
            if re.match(r"^[a-z][a-z0-9+.-]*:", target, re.I) or target.startswith("#"):
                continue
            links.append((no, target))
    return links


def test_markdown_relative_links_resolve():
    files = _tracked_markdown()
    if not files:
        pytest.skip("不在 git 检出中")
    broken = []
    for md in files:
        for no, target in _relative_links(md):
            rel = unquote(target.split("#", 1)[0])
            if not rel:
                continue
            if not (md.parent / rel).exists():
                broken.append(f"{md.relative_to(ROOT)}:{no} → {target}")
    assert not broken, "失效的相对链接：\n" + "\n".join(broken)
