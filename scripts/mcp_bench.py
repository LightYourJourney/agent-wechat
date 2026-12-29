"""MCP 开销基准：工具定义体积、server 冷启动、各工具的延迟与返回体积。

全程合成数据（不碰真机微信与 ~/.agent-wechat）：在临时目录里用测试夹具造一份加密的
微信库，跑一遍导出建索引，再经 SDK 的 `call_tool` 逐个调用。用法：

    uv run --frozen python scripts/mcp_bench.py [--json out.json] [--chats 20 --per-chat 1500]
        [--groups 230 --contacts 12800]   # 名册与联系人表接近真机规模

token 数是估算：CJK 字符按 1 个、其余字符按 `ASCII_CHARS_PER_TOKEN` 个折 1 个
（用 Claude Code `/context` 对工具定义的实测值标定过，见 docs/MCP_EFFICIENCY.md）。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import pathlib
import resource
import statistics
import sys
import tempfile
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))          # 复用测试夹具（加密合成库）

ASCII_CHARS_PER_TOKEN = 3.0   # 历轮对比用的老口径（est_tokens），偏低约三成；标定过的见 text_tokens


def est_tokens(text: str) -> int:
    cjk = sum(1 for c in text if "　" <= c <= "鿿" or "＀" <= c <= "￯")
    return round(cjk + (len(text) - cjk) / ASCII_CHARS_PER_TOKEN)


def _median_ms(samples: list[float]) -> float:
    return round(statistics.median(samples) * 1000, 1)


def _p95_ms(samples: list[float]) -> float:
    """最近秩法的 p95（样本少于 20 个时就是最大值，所以验收用 `--runs 30` 以上）。"""
    ordered = sorted(samples)
    return round(ordered[max(0, math.ceil(0.95 * len(ordered)) - 1)] * 1000, 1)


def _peak_rss_mb(who: int = resource.RUSAGE_SELF) -> float:
    """本进程（或已结束的子进程）的峰值常驻内存，MB。macOS 的 `ru_maxrss` 单位是字节，Linux 是 KiB。"""
    peak = resource.getrusage(who).ru_maxrss
    return round(peak / (1 << 20 if sys.platform == "darwin" else 1 << 10), 1)


# ---------- 1. 工具定义 ----------

async def definitions() -> dict:
    from agent_wechat import mcp_server
    tools = await mcp_server.server.list_tools()
    rows = []
    wire_bytes = 0
    for t in tools:
        d = t.model_dump(mode="json", by_alias=True, exclude_none=True)
        wire_bytes += len(json.dumps(d, ensure_ascii=False, separators=(",", ":")).encode())
        schema = json.dumps(d.get("inputSchema", {}), ensure_ascii=False)
        out = json.dumps(d.get("outputSchema", {}), ensure_ascii=False) if "outputSchema" in d else ""
        desc = d.get("description", "")
        rows.append({"name": t.name, "desc_chars": len(desc), "schema_chars": len(schema),
                     "output_schema_chars": len(out),
                     "est_tokens": est_tokens(t.name + desc + schema)})
    instr = mcp_server.server.instructions or ""
    return {"tools": rows, "definition_bytes": wire_bytes,
            "total_desc_chars": sum(r["desc_chars"] for r in rows),
            "total_schema_chars": sum(r["schema_chars"] for r in rows),
            "total_est_tokens": sum(r["est_tokens"] for r in rows),
            "instructions_est_tokens": est_tokens(instr)}


# ---------- 2. 冷启动 ----------

async def _one_startup(home: pathlib.Path) -> tuple[float, float]:
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client
    exe = pathlib.Path(sys.executable).with_name("agent-wechat-mcp")
    params = StdioServerParameters(command=str(exe), args=[],
                                   env={**os.environ, "AGENT_WECHAT_HOME": str(home)})
    t0 = time.perf_counter()
    async with stdio_client(params, errlog=open(os.devnull, "w")) as (rd, wr):
        async with ClientSession(rd, wr) as s:
            await s.initialize()
            t1 = time.perf_counter()
            await s.list_tools()
            t2 = time.perf_counter()
    return t1 - t0, t2 - t1


async def startup(home: pathlib.Path, runs: int = 5) -> dict:
    init, lst = [], []
    for _ in range(runs):
        a, b = await _one_startup(home)
        init.append(a)
        lst.append(b)
    # 子进程峰值：启动的每个 server 都已结束并被回收，`RUSAGE_CHILDREN` 取的是其中最大的一个
    return {"initialize_ms": _median_ms(init), "initialize_p95_ms": _p95_ms(init),
            "list_tools_ms": _median_ms(lst), "runs": runs,
            "server_peak_rss_mb": _peak_rss_mb(resource.RUSAGE_CHILDREN)}


# ---------- 3. 合成数据上的工具调用 ----------

SENTENCES = [
    "明天下午三点开项目进度会议，记得带上周报。", "报销单我已经提交了，麻烦你帮忙审批一下。",
    "周末去爬山吗？天气预报说是晴天。", "客户那边又改需求了，上线时间可能要往后推。",
    "机票订好了，周三早上八点的航班。", "酒店在会场附近，步行十分钟就到。",
    "合同的第三条还要再和法务确认一下。", "测试环境今晚升级，大概停机两个小时。",
    "晚上一起吃饭吧，我知道一家新开的川菜馆。", "预算表我更新过了，你看看有没有问题。",
    "评审会改到下周一了，地点不变。", "刚看完那部电影，结局有点出乎意料。",
    "今天又要加班，估计十点才能走。", "出差的行程单发你邮箱了。",
    "这个需求的优先级能不能先降一降？", "好的，收到，我晚点回复你。",
]


def _text(i: int) -> str:
    return SENTENCES[i % len(SENTENCES)]


def build_env(tmp: pathlib.Path, chats: int, per_chat: int, groups: int = 0,
              contacts: int = 0, members: int = 50, shards: int = 1) -> tuple[str, list[str]]:
    """`groups` / `contacts`：再造这么多个群（各 `members` 人）与联系人，让名册与联系人表
    接近真机规模（读名册、取显示名的耗时与它们成正比）。默认 0 = 与早先的基准一致。
    `shards`：消息按时间均分进这么多个分片（真机 6 个；每开一个库都要派生一次密钥）。"""
    from helpers import ext_buffer, member  # pyright: ignore[reportMissingImports]
    from test_reader_export_pipeline import (  # pyright: ignore[reportMissingImports]
        ACCT, PW, SELF, T0, build_shard, enc_db)

    from agent_wechat import account, keys, private, store
    root, home = tmp / "xwechat_files", pathlib.Path(os.environ["AGENT_WECHAT_HOME"])
    friends = [f"bench_friend{i:02d}" for i in range(chats)]
    ds = root / ACCT / "db_storage"
    enc_db(ds / "session" / "session.db", {
        "SessionTable": ("CREATE TABLE SessionTable (username TEXT)",
                         [(f,) for f in friends] + [(SELF,)])})
    others = [f"bench_contact{i:05d}" for i in range(contacts)]
    rooms = [f"{9000 + g}@chatroom" for g in range(groups)]
    pool = others or friends
    enc_db(ds / "contact" / "contact.db", {
        "name2id": ("CREATE TABLE name2id (username TEXT)", [(u,) for u in friends + rooms]),
        "contact": ("CREATE TABLE contact (username TEXT, alias TEXT, remark TEXT, "
                    "nick_name TEXT, delete_flag INTEGER)",
                    [(f, None, ("张三" if i == 0 else f"同事{i}"), f"nick{i}", None)
                     for i, f in enumerate(friends)]
                    + [(u, None, None, f"联系人{i}", None) for i, u in enumerate(others)]
                    + [(r, None, f"群{g}", None, None) for g, r in enumerate(rooms)]),
        # chat_room.id 对上 name2id 的 rowid（群排在 friends 之后）
        "chat_room": ("CREATE TABLE chat_room (id INTEGER PRIMARY KEY, username TEXT, "
                      "owner TEXT, ext_buffer BLOB)",
                      [(len(friends) + g + 1, r, SELF, ext_buffer(*(
                          member(pool[(g * members + j) % len(pool)], f"群名片{j}" if j % 3 else None)
                          for j in range(members))))
                       for g, r in enumerate(rooms)]),
    })
    users = friends + [SELF]
    for s in range(shards):
        lids = range(s * per_chat // shards + 1, (s + 1) * per_chat // shards + 1)
        build_shard(root, ACCT, f"message_{s}.db",
                    {f: [(lid, 1, (len(users) if lid % 2 else ci + 1), T0 + lid * 60 + ci,
                          _text(lid * 7 + ci * 3), 0)
                         for lid in lids]
                     for ci, f in enumerate(friends)}, users)
    private.XWECHAT_FILES = root
    private.HOME_DIR = home
    keys.CACHE_FILE = home / "passphrase.json"
    store.DB_PATH = home / "index.db"
    keys.save_cached_hex(SELF, PW.encode().hex())
    account.wechat_pids = lambda: (4242,)
    account.current_account = lambda pids, known=None: ACCT
    return ACCT, friends


def _result_sizes(r) -> dict:
    text = "".join(getattr(c, "text", "") for c in r.content)
    try:
        data = json.loads(text) if len(r.content) == 1 else None
    except ValueError:
        data = None
    extra = ({k: data[k] for k in ("truncated", "next_before_ts", "total") if k in data}
             if isinstance(data, dict) else {})
    structured = (json.dumps(r.structured_content, ensure_ascii=False)
                  if r.structured_content is not None else "")
    from agent_wechat.mcp_budget import est_tokens as _est_tokens   # 按字符类别标定过的估算（服务端预算用的那个）
    return {"blocks": len(r.content), "text_chars": len(text), "text_est_tokens": est_tokens(text),
            "text_tokens": _est_tokens(text),
            "text_bytes": len(text.encode()), "structured_chars": len(structured), **extra}


async def calls(tmp: pathlib.Path, chats: int, per_chat: int, runs: int = 5,
                **scale: int) -> dict:
    """每个用例调 `runs` 次，给 first / 中位数（p50）/ p95。"""
    from agent_wechat import export, mcp_server
    acct, friends = build_env(tmp, chats, per_chat, **scale)
    t0 = time.perf_counter()
    n = export.run_export(acct).rows
    export_s = time.perf_counter() - t0
    srv = mcp_server.server

    first = json.loads((await srv.call_tool("search_messages", {
        "query": "会议", "mode": "keyword", "limit": 1, "contact": "张三"})).content[0].text)
    key = first["hits"][0]["msg_key"]
    cases = [
        ("get_account_status", {}),
        ("list_contacts", {"query": "同事"}),
        ("get_recent_messages", {"contact": "张三"}),
        ("search_history", {"query": "会议"}),
        ("search_messages", {"query": "会议", "mode": "keyword"}),
        ("search_messages#overview", {"query": "会议", "mode": "keyword", "limit": 1}),
        # 默认 mode=hybrid：合成环境没有向量索引，只有 keyword 一路（默认态），第八轮省掉 sources/ranks
        ("search_messages#hybrid", {"query": "会议"}),
        # 「同事」命中 19 个联系人（> MAX_CANDIDATES）：第八轮起不静默截断，带 total/truncated/hint
        ("get_recent_messages#ambiguous", {"contact": "同事"}),
        ("get_recent_messages#15", {"contact": "张三", "limit": 15}),
        ("get_message_context", {"contact": "张三", "msg_key": key}),
        ("get_message_context#at", {"contact": "张三", "at": first["hits"][0]["when"]}),
        ("get_message_media", {"contact": "张三"}),
        ("get_message_parts", {"contact": "张三", "keys": key}),
        ("get_task_status", {}),
        # 大结果：limit 远超预算时应截断并给出续读位置（客户端单个结果上限：25k token / 5 万字符）
        ("get_recent_messages#500", {"contact": "张三", "limit": 500}),
        ("search_history#300", {"query": "会议", "limit": 300}),
    ]
    out = {"messages_indexed": n, "export_s": round(export_s, 2), "tools": {}}
    for label, args in cases:
        name = label.split("#")[0]
        lat = []
        r = None
        for _ in range(runs):
            t = time.perf_counter()
            r = await srv.call_tool(name, args)
            lat.append(time.perf_counter() - t)
        out["tools"][label] = {"first_ms": round(lat[0] * 1000, 1), "median_ms": _median_ms(lat),
                              "p95_ms": _p95_ms(lat), **_result_sizes(r)}
    out["flows"] = await _flows(srv, first["hits"][0])
    out["long_task"] = await _long_task(srv)
    out["first_call"] = await _first_call(srv)
    out["process_peak_rss_mb"] = _peak_rss_mb()     # 含造库与导出的开销，只用来前后对比
    return out


# 典型任务的**脚本化**调用序列（离线，不调模型）：只量「照这个流程走要几次调用、返回合计多少字符 / 估算 token」。
# 真实 Agent 走哪条路由模型决定，这里不预测；用 `scripts/mcp_agent_eval.py`（会调收费模型）才能量。
# `$next` = 上一次结果的 next_before_ts；`$key` / `$when` = 样本命中的 msg_key / when。
FLOWS = {
    # wechat-reply 0.6.1：一上来读 50 条
    "reply_simple@skill-0.6.1": [("get_recent_messages", {"contact": "张三", "limit": 50})],
    # 新流程：先读 15 条，够用就停
    "reply_simple@skill-05": [("get_recent_messages", {"contact": "张三", "limit": 15})],
    # 需要背景：旧流程 50 条 + 检索 + 取上下文
    "reply_background@skill-0.6.1": [
        ("get_recent_messages", {"contact": "张三", "limit": 50}),
        ("search_messages", {"query": "会议", "contact": "张三", "limit": 5}),
        ("get_message_context", {"contact": "张三", "msg_key": "$key"})],
    # 新流程：15 条 → 再往前 30 条 → 检索 → 小范围上下文
    "reply_background@skill-05": [
        ("get_recent_messages", {"contact": "张三", "limit": 15}),
        ("get_recent_messages", {"contact": "张三", "limit": 30, "before_ts": "$next"}),
        ("search_messages", {"query": "会议", "contact": "张三", "limit": 5}),
        ("get_message_context", {"contact": "张三", "msg_key": "$key", "before": 3, "after": 3})],
    # 限定会话的关键词检索（形态瘦身的收益在这里最直接）
    "keyword_lookup": [("search_messages", {"query": "会议", "contact": "张三", "limit": 20, "mode": "keyword"})],
}


async def _flows(srv, sample_hit: dict) -> dict:
    out = {}
    for name, steps in FLOWS.items():
        calls_n = chars = tokens = 0
        nxt = None
        for tool, args in steps:
            args = {k: (sample_hit["msg_key"] if v == "$key" else nxt if v == "$next" else v)
                    for k, v in args.items()}
            r = await srv.call_tool(tool, args)
            text = "".join(getattr(c, "text", "") for c in r.content)
            try:
                nxt = json.loads(text).get("next_before_ts", nxt)
            except (ValueError, AttributeError):
                pass
            from agent_wechat.mcp_budget import est_tokens as _est_tokens
            calls_n, chars, tokens = calls_n + 1, chars + len(text), tokens + _est_tokens(text)
        out[name] = {"calls": calls_n, "chars": chars, "tokens": tokens}
    return out


async def semantic_calls(tmp: pathlib.Path, cache: pathlib.Path, chats: int, per_chat: int,
                         runs: int = 5, **scale: int) -> dict:
    """真实离线模型 + 合成索引。计时排除模型加载和建库，分别测联系人冷、热缓存。"""
    import hashlib
    from unittest.mock import patch

    from agent_wechat import export, mcp_server, reader, vector
    if not cache.is_dir():
        raise ValueError("请给出已准备好的离线模型缓存目录")
    acct, _ = build_env(tmp, chats, per_chat, **scale)
    export.run_export(acct)
    # warm_up 只读现有模型，缺缓存立即失败。后续构建与查询复用同一模型实例。
    with patch.object(vector, "MODEL_CACHE_DIR", cache.resolve()):
        vector.default_embedder().warm_up()
    vector.build_index(accounts=[acct])
    call = mcp_server.server.call_tool
    args = {"query": "出差机票", "limit": 50, "max_distance": 2}
    warm = await call("semantic_search", args)
    reference = warm.content[0].text
    hits = json.loads(reference)["hits"]
    if not hits:
        raise RuntimeError("语义基准没有命中")
    out = {"hits": len(hits), "chats": len({h["chat_id"] for h in hits}),
           "sha256": hashlib.sha256(reference.encode()).hexdigest(), **_result_sizes(warm)}
    original = reader.MessageReader._open
    opens = 0

    def counted(self, rel):
        nonlocal opens
        if rel == "contact/contact.db":
            opens += 1
        return original(self, rel)

    with patch.object(reader.MessageReader, "_open", counted):
        for key in ("cold_names", "warm_names"):
            samples, counts = [], []
            for _ in range(runs):
                if key == "cold_names":
                    reader._contact_cache.update(sig=None, items={})
                opens = 0
                start = time.perf_counter()
                result = await call("semantic_search", args)
                samples.append(time.perf_counter() - start)
                counts.append(opens)
                if result.content[0].text != reference:
                    raise RuntimeError("重复查询结果变化，请检查降级和排序")
            out[key] = {"median_ms": _median_ms(samples), "contact_opens": counts}
    return out


async def _first_call(srv) -> dict:
    """常驻进程里第一次读微信库的调用：清掉进程内的密钥与联系人缓存后计时；warmed 先跑一遍
    后台预热（`usecases.warm_up`，没有它的旧版两项相同）。"""
    from agent_wechat import decrypt, reader, usecases
    out = {}
    for mode in ("cold", "warmed"):
        decrypt._derive_cached.cache_clear()
        reader._contact_cache.update(sig=None, items={})
        if mode == "warmed" and hasattr(usecases, "warm_up"):
            usecases.warm_up()
        t = time.perf_counter()
        await srv.call_tool("get_recent_messages", {"contact": "张三"})
        out[f"{mode}_ms"] = round((time.perf_counter() - t) * 1000, 1)
    return out


# 不支持 wait 的旧版按「Agent 每轮约 3 秒查一次」模拟轮询（每次轮询 = 一轮模型往返）
AGENT_TURN_S = 3.0


async def _long_task(srv) -> dict:
    """全量重导出一遍（后台任务），数「查到结束」要调几次 get_task_status。"""
    tools = {t.name: t for t in await srv.list_tools()}
    has_wait = "wait" in tools["get_task_status"].input_schema.get("properties", {})
    t0 = time.perf_counter()
    tid = json.loads((await srv.call_tool("export_full_history", {"full": True})).content[0].text)["task_id"]
    calls = 0
    while True:
        calls += 1
        args = {"task_id": tid, **({"wait": 60} if has_wait else {})}
        st = json.loads((await srv.call_tool("get_task_status", args)).content[0].text)
        if st.get("status") != "running":
            break
        if not has_wait:
            await asyncio.sleep(AGENT_TURN_S)
    return {"mode": "wait=60" if has_wait else f"poll@{AGENT_TURN_S:g}s", "status": st.get("status"),
            "duration_s": round(time.perf_counter() - t0, 2), "status_calls": calls,
            "rows": st.get("rows"), "processed": st.get("processed")}


def _instrument_for_eval() -> None:
    """给端到端评测用的观测与减速（`scripts/mcp_agent_eval.py --slow` 设这些环境变量；默认全不生效）：

    - `AWMCP_CALL_LOG`：每个用例调用的起止时刻（time.time()）逐行追加成 JSON——看客户端是否真的
      **同时执行**了多个调用（只看模型发出的回合分不出来）。
    - `AWMCP_CALL_DELAY`：每个用例调用前多睡这么多秒，让「并行」与「串行」在时间线上一眼可分。
    - `AWMCP_EXPORT_DELAY`：导出时每写一批多睡这么多秒，模拟真机全量导出要几十秒到几分钟。
    """
    import functools
    import inspect
    import threading

    from agent_wechat import store, usecases
    log, delay = os.environ.get("AWMCP_CALL_LOG"), float(os.environ.get("AWMCP_CALL_DELAY", 0))
    lock, depth = threading.Lock(), threading.local()

    def wrap(name, fn):
        @functools.wraps(fn)
        def inner(*a, **k):
            # 用例之间会互相调用（经包级名字）：只记最外层，否则一次调用会被算成两个并发
            if getattr(depth, "n", 0):
                return fn(*a, **k)
            depth.n, t0 = 1, time.time()
            time.sleep(delay)
            try:
                return fn(*a, **k)
            finally:
                depth.n = 0
                with lock, open(log, "a", encoding="utf-8") as f:   # type: ignore[arg-type]
                    f.write(json.dumps({"fn": name, "start": t0, "end": time.time()}) + "\n")
        return inner

    if log:
        for name, fn in vars(usecases).items():
            # task_status 是 get_task_status(wait) 的轮询原语：不记、不减速
            if inspect.isfunction(fn) and not name.startswith("_") and name != "task_status":
                setattr(usecases, name, wrap(name, fn))
    if export_delay := float(os.environ.get("AWMCP_EXPORT_DELAY", 0)):
        upsert = store.upsert_batch_counted

        def slow_upsert(con, rows):
            time.sleep(export_delay)
            return upsert(con, rows)
        store.upsert_batch_counted = slow_upsert


def resolve_bench(contacts: int = 12800, runs: int = 15) -> dict:
    """名字解析的微基准：新 reader 对 `contacts` 个合成联系人解析「同事1」，`runs` 次取中位数（毫秒）。
    联系人读取用替身（不碰库、不需要合成微信目录），所以量的是名字匹配本身；每次都新建 reader，
    跨 reader 的名字索引缓存（`_name_index`）第一次建、之后命中——即工具调用在常驻进程里的常态。"""
    from agent_wechat import reader
    rows = [{"username": f"bench_friend{i:05d}", "display": f"同事{i}", "remark": f"同事{i}",
             "nick_name": f"nick{i}", "alias": None, "kind": "direct"} for i in range(contacts)]
    samples, matched = [], 0
    for _ in range(runs):
        r = reader.MessageReader("bench_self")
        r.contacts = lambda query=None, limit=None: [dict(c) for c in rows]
        t0 = time.perf_counter()
        matched = len(r.resolve_chat("同事1"))
        samples.append(time.perf_counter() - t0)
    return {"contacts": contacts, "runs": runs, "matched": matched,
            "first_ms": round(samples[0] * 1000, 2), "median_ms": round(statistics.median(samples) * 1000, 2)}


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--resolve", action="store_true",
                    help="只跑名字解析微基准（1.28 万个合成联系人，不建合成库）")
    ap.add_argument("--serve", action="store_true",
                    help="造好合成库后以 stdio 跑 MCP server（给 Claude Code 端到端实测用）")
    ap.add_argument("--json", type=pathlib.Path)
    ap.add_argument("--chats", type=int, default=20)
    ap.add_argument("--per-chat", type=int, default=1500)
    ap.add_argument("--groups", type=int, default=0, help="额外造的群数（名册规模）")
    ap.add_argument("--contacts", type=int, default=0, help="额外造的联系人数")
    ap.add_argument("--shards", type=int, default=1, help="消息分片数（真机 6 个）")
    ap.add_argument("--runs", type=int, default=5, help="每个用例与冷启动的重复次数（要 p95 请 ≥30）")
    ap.add_argument("--calls-only", action="store_true", help="只测工具调用（跳过定义与冷启动）")
    ap.add_argument("--semantic-cache", type=pathlib.Path,
                    help="独立测语义检索，用已下载的本地模型，推荐 --chats 50 --per-chat 8")
    args = ap.parse_args()
    if args.serve and args.semantic_cache:
        ap.error("--semantic-cache 仅用于本地基准")
    if args.resolve:
        print(json.dumps(resolve_bench(), ensure_ascii=False))
        return
    scale = {"groups": args.groups, "contacts": args.contacts, "shards": args.shards}
    with tempfile.TemporaryDirectory(prefix="awmcp-bench-") as d:
        tmp = pathlib.Path(d)
        if args.serve:
            from agent_wechat import export, mcp_server
            acct, _ = build_env(tmp, args.chats, args.per_chat, **scale)
            export.run_export(acct)
            _instrument_for_eval()
            await mcp_server.server.run_stdio_async()
            return
        res: dict = {}
        if not args.calls_only:
            (tmp / "starthome").mkdir(mode=0o700)
            res = {"definitions": await definitions(),
                   "startup": await startup(tmp / "starthome", args.runs)}
        if args.semantic_cache:
            res["semantic"] = await semantic_calls(tmp, args.semantic_cache, args.chats,
                                                   args.per_chat, **scale)
        else:
            res["calls"] = await calls(tmp, args.chats, args.per_chat, args.runs, **scale)
    text = json.dumps(res, ensure_ascii=False, indent=1)
    if args.json:
        args.json.write_text(text, encoding="utf-8")
    print(text)


if __name__ == "__main__":
    # 必须在 import agent_wechat 之前：模块级路径（任务注册表、模型缓存等）按它算
    with tempfile.TemporaryDirectory(prefix="awmcp-bench-home-") as _home:
        os.environ["AGENT_WECHAT_HOME"] = _home
        asyncio.run(main())
