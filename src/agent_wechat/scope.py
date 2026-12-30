"""读取范围：这次读取不许看哪些会话（`AGENT_WECHAT_DENY`）。

读会话内容的接口收 `scope: ReadScope | None`，**没传 = 按环境变量限制**（`or_env`），只有显式
传 `UNRESTRICTED` 才不限——忘传不会绕过。这是本地配置，**不是安全边界**：数据仍在本机索引里，
它只约束本工具的读取结果。
"""
from __future__ import annotations

import functools
import os
from dataclasses import dataclass

from . import errors, messages

ENV = "AGENT_WECHAT_DENY"


@dataclass(frozen=True)
class ReadScope:
    """`entries` 是用户写的条目（去空白、去空项、保序、不去重——诊断按序号报）。

    **判据恒为 `chat_md5`**：同一会话在索引里可能同时有真名与退化 id `md5:<hex>` 两种
    `chat_id`，两者共享同一个 `chat_md5`；只比字面时退化那一批照常返回，读取范围就静默漏掉
    半个会话。
    """

    entries: tuple[str, ...] = ()

    @functools.cached_property
    def denied_md5(self) -> frozenset[str]:
        return frozenset(messages.chat_md5(e) for e in self.entries)

    def allows(self, chat_id: str | None) -> bool:
        """`None` / 空串（没点名会话）算放行。"""
        return not chat_id or not self.entries or messages.chat_md5(chat_id) not in self.denied_md5

    def ensure(self, chat_id: str | None, *, shown: str | None = None) -> None:
        """不许读就抛 `ScopeDenied`。`shown` 是文案里回显的会话标识（传用户原样输入，避免把
        解析后的规范 username 写进错误）。"""
        if not self.allows(chat_id):
            raise errors.ScopeDenied(
                f"会话 {shown or chat_id} 不在读取范围内（{ENV}）",
                hint=f"从 {ENV} 里去掉它，或改用其它会话")

    def sql(self, column: str) -> tuple[str, tuple[str, ...]]:
        """`(条件片段, 参数)`，`column` 是存 `chat_md5` 的列表达式；片段不带前导 `AND`，不限时
        是 `("", ())`。读取范围要下推进取数 SQL：取回后再滤，被拒会话的行会先占满 `LIMIT`。"""
        if not self.entries:
            return "", ()
        params = tuple(sorted(self.denied_md5))
        return f"{column} NOT IN ({','.join('?' * len(params))})", params


UNRESTRICTED = ReadScope()


def from_env() -> ReadScope:
    """每次现读环境变量，不缓存。"""
    raw = os.environ.get(ENV, "")
    return ReadScope(tuple(x.strip() for x in raw.split(",") if x.strip()))


def or_env(scope: ReadScope | None) -> ReadScope:
    """`None` = 调用方没说 → 按环境变量限制。"""
    return from_env() if scope is None else scope
