"""导出产物的账号级定位规则——**唯一来源**（ADR-0004）。

此前会话产物落 `{out}/{chat_md5}/…`，朋友圈落 `moments/…`，两者都没有账号维度：同一台机器上
两个账号里有同一个联系人时，`chat_md5` 相同，后导出的覆盖前一个。现在全部产物落在
**账号目录**之下：

    {out}/{ns}/index.html                         会话总目录页（`chat index`）
    {out}/{ns}/{chat_md5}/chat/index.{html,md}    会话时间线
    {out}/{ns}/{chat_md5}/{kind}/{YYYY-MM}/…      图片 / 视频 / 语音 / 贴纸
    {moments}/{ns}/index.html + media/…           朋友圈

`ns = account_namespace(account)`。**不得**在别处再拼 `{out}/{chat_md5}`：purge 的清单、
`chat index` 的枚举、媒体状态探测、各用例的输出根都经本模块——第二份来源会静默分叉
（与 `chatview.write` 的「两套路径推导 = 静默 404」同一类问题）。

旧布局（`{out}/{32 位 hex}/`、`{out}/index.html`）归属不明：本模块只负责**识别并提示**
（`legacy_chat_dirs` / `legacy_notice`），从不读取其内容、不迁移、不删除。
"""
from __future__ import annotations

import hashlib
import os
import pathlib
import re
from collections.abc import Iterable

from . import errors, private

NS_PREFIX = "acct-"
INDEX_PAGE = "index.html"          # 账号根下的页面名：会话总目录页与朋友圈页同名
MOMENTS_MEDIA_DIR = "media"        # 朋友圈账号根下的媒体子目录（`{moments}/{ns}/media/…`）
_NS_DOMAIN = b"agent-wechat/artifact-account/v1\0"
_NS_HEX = 16                      # 64 bit：同一台机器上的账号数远小于碰撞量级
_NS_RE = re.compile(rf"{NS_PREFIX}[0-9a-f]{{{_NS_HEX}}}")
# 账号根下两种 `index.html` 的页面标题：渲染与「别盖掉另一种」的检查共用
CHAT_INDEX_TITLE = "会话导出索引"
MOMENTS_TITLE = "朋友圈导出"
_TITLE_PEEK = 4096                 # `<title>` 在页面开头，认页面只读这么多
_LEGACY_CHAT_DIR = re.compile(r"[0-9a-f]{32}")  # 旧布局的会话目录名（会话 md5）；比 chat_index.is_chat_dir 严：`2024/`、`cafe/` 不算


def account_namespace(account: str) -> str:
    """账号 → 目录名 `acct-<16 位 hex>`。稳定（只取决于账号目录名）、不含 wxid 明文、路径安全。"""
    if not account or not isinstance(account, str):
        raise errors.MediaOutputError(
            "导出产物需要明确的账号，收到空账号",
            hint="用 --account 指定账号，或先登录微信")
    digest = hashlib.sha256(_NS_DOMAIN + account.encode("utf-8", "surrogatepass")).hexdigest()
    return NS_PREFIX + digest[:_NS_HEX]


def is_namespace_dir(name: str) -> bool:
    """目录名是不是账号命名空间（`acct-` + 16 位小写 hex）。"""
    return bool(_NS_RE.fullmatch(name))


def account_root(out_root: pathlib.Path, account: str) -> pathlib.Path:
    """`{out_root}/{ns}`：该账号全部产物的根。**纯计算**，不建目录、不 stat。"""
    return pathlib.Path(out_root) / account_namespace(account)


def ensure_account_root(out_root: pathlib.Path, account: str) -> pathlib.Path:
    """建出（逐级收紧到 0700）并返回账号根 `{out_root}/{ns}`；`out_root` 本身须已由调用方放行。
    与 `account_root` 同一路径、同一翻译，只是多建目录——写产物的入口用它，别自己拼 `ns`。"""
    return private.ensure_tree(pathlib.Path(out_root), account_namespace(account))


def chat_dir(out_root: pathlib.Path, account: str, chat_md5: str) -> pathlib.Path:
    """`{out_root}/{ns}/{chat_md5}`：该账号下某会话的产物根（`chat/` 与各媒体 kind 的父目录）。"""
    return account_root(out_root, account) / private.safe_part(chat_md5)


def index_page(out_root: pathlib.Path, account: str) -> pathlib.Path:
    """`{out_root}/{ns}/index.html`：该账号的会话总目录页。"""
    return index_page_in(account_root(out_root, account))


def index_page_in(root: pathlib.Path) -> pathlib.Path:
    """账号根 `root` 下的总目录页 / 朋友圈页 `index.html`（调用方手里已是账号根，例如 `ensure_account_root` 的返回值）。"""
    return pathlib.Path(root) / INDEX_PAGE


def refuse_other_page(page: pathlib.Path, title: str) -> None:
    """`page` 已经是**另一种**页面时拒绝覆盖（`title` 是这次要写的那种）。

    会话总目录页与朋友圈页同名，两个导出用同一个 `--out` 时后跑的会无声盖掉先跑的。
    文件不在、读不了、认不出来时照旧写。
    """
    try:
        with open(page, "rb") as f:
            head = f.read(_TITLE_PEEK)
    except OSError:
        return
    for other in (CHAT_INDEX_TITLE, MOMENTS_TITLE):
        if other != title and f"<title>{other}</title>".encode() in head:
            raise errors.MediaOutputError(
                f"这里已经有另一种页面（{other}），没有覆盖：{page}",
                hint="换一个 --out；或确认不要那一页了，先删掉该文件再重跑")


# ---------- 旧布局（只识别、不碰） ----------

def legacy_chat_dir(out_root: pathlib.Path, chat_md5: str) -> pathlib.Path:
    """旧布局的会话目录 `{out_root}/{chat_md5}`（归属不明）。"""
    return pathlib.Path(out_root) / private.safe_part(chat_md5)


def legacy_index_page(out_root: pathlib.Path) -> pathlib.Path:
    """旧布局的总目录页 `{out_root}/index.html`（归属不明，可能列着多个账号的会话）。"""
    return pathlib.Path(out_root) / INDEX_PAGE


def _name_there(p: pathlib.Path) -> bool:
    """名字还在吗（不跟随符号链接；读不了按「在」报——提示多一句比漏一句安全）。"""
    try:
        p.lstat()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return True


def legacy_chat_dirs(out_root: pathlib.Path, chat_md5s: Iterable[str] | None = None
                     ) -> list[pathlib.Path]:
    """`out_root` 下的旧布局会话目录，排序、去重。

    给了 `chat_md5s` 只看这些会话；省略时枚举 `out_root` 的直接子目录里名字全是小写 hex 的
    （账号目录 `acct-…` 含 `-`、`t`，永不匹配）。读不了目录时返回空表——这是提示，不是闸门。
    """
    root = pathlib.Path(out_root)
    if chat_md5s is not None:
        found = []
        for md5 in dict.fromkeys(chat_md5s):
            try:
                p = legacy_chat_dir(root, md5)
            except errors.MediaOutputError:
                continue
            if _name_there(p):
                found.append(p)
        return sorted(found)
    try:
        return sorted(p for p in root.iterdir()
                      if _LEGACY_CHAT_DIR.fullmatch(p.name) and os.path.isdir(p))
    except OSError:
        return []


def legacy_notice(out_root: pathlib.Path, account: str | None,
                  chat_md5s: Iterable[str] | None = None, *, index: bool = False) -> str | None:
    """有旧布局产物时的一句话提示；没有返回 `None`。

    只列目录**名**（md5，不带绝对路径：这句话会进 MCP 信封）。给了 `chat_md5s` 只看这些会话；
    `index=True` 额外看旧总目录页 `{out}/index.html`。
    """
    dirs = legacy_chat_dirs(out_root, chat_md5s)
    page = index and _name_there(legacy_index_page(out_root))
    if not dirs and not page:
        return None
    names = [p.name for p in dirs[:3]]
    more = len(dirs) - len(names)
    what = "、".join(names) + (f" 等 {len(dirs)} 个会话目录" if more > 0 else "")
    if page:
        what = (what + "、" if what else "") + "index.html（旧总目录页）"
    move = (f"确认它们属于当前账号后可手工移入该账号目录：`mv <导出根>/<md5> <导出根>/{account_namespace(account)}/`"
            "（目录名由账号名算出，不含账号明文）；"
            if account else "确认它们属于哪个账号后可手工移入该账号目录（用 --account 指定账号再看提示里的目录名）；")
    return ("导出根下有旧版布局的产物（" + what + "）：旧布局按会话 md5 共享、不分账号，归属不明——"
            "本次未读取、未修改、未删除，其中的文件也不会被判为「已导出」。" + move
            + "归属不明时不要合并。")


_LEGACY_MOMENTS = (INDEX_PAGE, MOMENTS_MEDIA_DIR)      # 朋友圈根下旧布局的两个顶层名字


def legacy_moments_notice(moments_root: pathlib.Path, account: str) -> str | None:
    """朋友圈根下旧布局产物（`{root}/index.html`、`{root}/media/`）的提示；没有返回 `None`。
    旧页是哪个账号导出的无从判断：不读、不改、不删，由用户确认后手工移入账号目录。"""
    root = pathlib.Path(moments_root)
    names = [n for n in _LEGACY_MOMENTS if _name_there(root / n)]
    if not names:
        return None
    return (f"朋友圈导出根下有旧版布局的产物（{'、'.join(names)}）：旧布局不分账号，归属不明——"
            "本次未读取、未修改、未删除。确认它们属于当前账号后可手工移入该账号目录："
            f"`mv <导出根>/index.html <导出根>/media <导出根>/{account_namespace(account)}/`；"
            "归属不明时不要合并。")


def legacy_artifact_count(out_root: pathlib.Path, moments_root: pathlib.Path) -> int:
    """两个导出根下旧布局产物的处数（会话目录 + 旧总目录页 + 朋友圈根下的旧页 / media）。
    **只数名字**（识别同上面几个函数），不读内容；`status` 用，不带账号。"""
    return (len(legacy_chat_dirs(out_root))
            + int(_name_there(legacy_index_page(out_root)))
            + sum(_name_there(pathlib.Path(moments_root) / n) for n in _LEGACY_MOMENTS))


def legacy_status_notice(out_root: pathlib.Path, moments_root: pathlib.Path) -> str | None:
    """`status` / `get_account_status` 的一句话：有旧布局产物就报处数与手工迁移的出处，没有返回 `None`。
    不列目录名、不带路径（这句话会进 MCP 信封）；做法见 ADR-0004 与 USAGE.md。"""
    n = legacy_artifact_count(out_root, moments_root)
    if not n:
        return None
    return (f"发现旧布局产物 {n} 处（导出根下的会话目录 / 总目录页，朋友圈根下的旧页）：归属不明，"
            "本工具不读不改不删，导出时也只在 degraded 里提示；手工迁移见 ADR-0004"
            "（docs/adr/0004-account-scoped-artifacts.md）与 docs/USAGE.md「旧布局不会被猜归属」")
