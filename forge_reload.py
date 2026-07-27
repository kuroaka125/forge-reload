#!/usr/bin/env python3
"""Forge-Reload — context surgery for long-running Claude Code sessions.

Instead of letting auto-compact squash your session's voice into a summary,
this tool cuts the transcript at a point you choose, optionally strips
tool bulk / system noise, verifies the result, and respawns the session
in place — the conversation continues with its memory and tone intact.

  --dry-run     estimate only: show what would be kept (writes nothing)
  --no-restart  cut and write the new jsonl, but do not respawn
  default       detached: wait for the current turn to settle -> cut -> tmux respawn
"""
import argparse
import copy
import json
import re
import os
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path




def read_transcript(path):
    """Load a Claude Code .jsonl transcript into a list of event dicts.
    Split on \n only: JSON strings may legally contain U+2028 and friends,
    which splitlines() would treat as line breaks and shred valid long lines."""
    events = []
    for n, raw in enumerate(Path(path).read_text(encoding="utf-8").split("\n"), 1):
        raw = raw.strip()
        if not raw:
            continue
        try:
            obj = json.loads(raw)
        except Exception as exc:
            raise SystemExit(f"bad jsonl at {path} line {n}: {exc}")
        if isinstance(obj, dict):
            events.append(obj)
    return events


def is_human_turn(ev):
    """True if this event is a message the human actually typed
    (excludes tool_result carrier rows and injected meta parts)."""
    if ev.get("type") != "user":
        return False
    msg = ev.get("message") or {}
    if msg.get("role") != "user":
        return False
    content = msg.get("content")
    if isinstance(content, str):
        return bool(content.strip())
    if not isinstance(content, list):
        return False
    for part in content:
        if not isinstance(part, dict):
            if str(part).strip():
                return True
            continue
        if part.get("isMeta") or part.get("type") in ("tool_result", "server_tool_result"):
            continue
        return True
    return False


def relink_chain(kept, new_sid):
    """Deep-copy the kept events, issue fresh uuids, re-link parentUuid in
    order and stamp the new session id. Source events are never mutated."""
    out, prev = [], None
    for src_ev in kept:
        ev = copy.deepcopy(src_ev)
        ev["uuid"] = str(uuid.uuid4())
        ev["parentUuid"] = prev
        ev["sessionId"] = new_sid
        if ev.get("type") == "user" and "promptId" in ev:
            ev["promptId"] = str(uuid.uuid4())
        prev = ev["uuid"]
        out.append(ev)
    return out


def orphan_indices(evs):
    """切片里"配对 tool_use 已被切走"的孤儿 tool_result 下标。"""
    uses, out = set(), []
    for i, ev in enumerate(evs):
        c = (ev.get("message") or {}).get("content")
        if isinstance(c, list):
            for b in c:
                if isinstance(b, dict):
                    if b.get("type") == "tool_use":
                        uses.add(b.get("id"))
                    if b.get("type") in ("tool_result", "server_tool_result") and b.get("tool_use_id") not in uses:
                        out.append(i)
    return out


def orphan_tool_use_ids(evs):
    """tool_use 调了没结果的孤儿 id（API error 掐断留下，洞②；orphan_indices 只管反向的 tool_result）。"""
    uses, results = {}, set()
    for i, ev in enumerate(evs):
        c = (ev.get("message") or {}).get("content")
        if isinstance(c, list):
            for b in c:
                if isinstance(b, dict):
                    if b.get("type") == "tool_use":
                        uses[b.get("id")] = i
                    elif b.get("type") in ("tool_result", "server_tool_result"):
                        results.add(b.get("tool_use_id"))
    return {uid: i for uid, i in uses.items() if uid not in results}


def _est_tokens(o):
    return len(json.dumps(o, ensure_ascii=False)) // 3


def active_chain_within_retain(events, retain_tokens):
    """在「完整事件」上、从活动叶子沿 parentUuid 回溯，累加 token 到 retain 即停。
    回溯走的是活动链 = 自动去 fork（编辑/倒带废弃分支不在链上）；到 retain 即停、不回根 = 不撞 compact 坎。
    必须用完整事件（parentUuid 才连续）——绝不能在滤过的 user/assistant 切片上回溯（那链被 tool/meta 打断）。"""
    by_uuid = {e.get("uuid"): e for e in events if e.get("uuid")}
    leaf = next((e.get("uuid") for e in reversed(events) if e.get("type") in ("user", "assistant")), None)
    chain, cur, acc, seen = [], leaf, 0, set()
    while cur and cur in by_uuid and cur not in seen:
        seen.add(cur)
        o = by_uuid[cur]
        chain.append(o)
        acc += _est_tokens(o)
        if acc >= retain_tokens:
            break
        cur = o.get("parentUuid")
    chain.reverse()
    return chain


def _event_text(ev):
    """取事件的用户可见文本（str content 或 list 里 text 块拼接）。"""
    c = (ev.get("message") or {}).get("content")
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        return "\n".join(b.get("text", "") for b in c if isinstance(b, dict) and b.get("type") == "text")
    return ""


def active_chain_to_head(events, head_text, head_pick=None):
    """从活动叶子沿 parentUuid 回溯到「文本含 head_text 的真 user 消息」为止（含它）。
    头钉死在消息上、不按 token 数——dry-run 之后尾巴再涨多少轮，切点都不漂移（治六连切少的落盘漂移）。
    同句在链上出现多次（如后来讨论切点时引用过原话）：不猜，列全让人挑 --head-pick（1=最近）。"""
    by_uuid = {e.get("uuid"): e for e in events if e.get("uuid")}
    leaf = next((e.get("uuid") for e in reversed(events) if e.get("type") in ("user", "assistant")), None)
    chain, cur, seen = [], leaf, set()
    matches = []  # (chain 下标, 事件)
    while cur and cur in by_uuid and cur not in seen:
        seen.add(cur)
        o = by_uuid[cur]
        chain.append(o)
        if is_human_turn(o) and head_text in _event_text(o):
            matches.append((len(chain) - 1, o))
        cur = o.get("parentUuid")
    if not matches:
        raise SystemExit(f"--head 没在活动链上找到含「{head_text}」的真 user 消息（在废弃 fork 支上？打错字？）——中止")
    if len(matches) > 1 and not head_pick:
        lines = [f"--head「{head_text}」在活动链上命中 {len(matches)} 条，用 --head-pick N 指定（1=最近）："]
        for n, (_, ev) in enumerate(matches, 1):
            ts = (ev.get("timestamp") or "")[:16]
            lines.append(f"  {n}. [{ts}] {_event_text(ev)[:60]!r}")
        raise SystemExit("\n".join(lines))
    idx = matches[(head_pick or 1) - 1][0] if head_pick else matches[0][0]
    chain = chain[:idx + 1]
    chain.reverse()
    return chain


def active_chain_to_uuid(events, target_uuid):
    """面板点选消息用:回溯到 uuid==target 的事件为止(含它)。uuid 唯一,零歧义。"""
    by_uuid = {e.get("uuid"): e for e in events if e.get("uuid")}
    leaf = next((e.get("uuid") for e in reversed(events) if e.get("type") in ("user", "assistant")), None)
    chain, cur, seen = [], leaf, set()
    found = False
    while cur and cur in by_uuid and cur not in seen:
        seen.add(cur)
        chain.append(by_uuid[cur])
        if cur == target_uuid:
            found = True
            break
        cur = by_uuid[cur].get("parentUuid")
    if not found:
        raise SystemExit(f"--head-uuid {target_uuid[:8]}… 不在活动链上——中止")
    chain.reverse()
    return chain


def orphan_avoid(kept):
    """切点挪到最后一个孤儿之后的第一个真 user。"""
    o = orphan_indices(kept)
    if not o:
        return kept, 0
    last = max(o)
    ks = next((i for i in range(last + 1, len(kept)) if is_human_turn(kept[i])), len(kept))
    return kept[ks:], ks


def rescue_orphan_results(conv, events):
    """并行 tool_use 的 result 可能落在活动链旁支、被单链回溯漏掉（假孤儿）——从完整
    事件里按原文件顺序捞回切片（实测踩过：同一消息 3 个并行 Edit，2 个
    result 掉旁支、洞②误拦）。只捞含缺失 tool_result 的 user 事件、不动链结构；
    全文件都找不到 result 的才是真孤儿（API error 掐断），继续留给洞②拦。"""
    missing = set(orphan_tool_use_ids(conv))
    if not missing:
        return conv, 0
    idx = {id(e): i for i, e in enumerate(events)}
    have = {id(e) for e in conv}
    rescued = []
    for ev in events:
        if id(ev) in have or ev.get("type") != "user":
            continue
        c = (ev.get("message") or {}).get("content")
        if isinstance(c, list) and any(
                isinstance(b, dict) and b.get("type") in ("tool_result", "server_tool_result")
                and b.get("tool_use_id") in missing for b in c):
            rescued.append(ev)
    if rescued:
        conv = sorted(conv + rescued, key=lambda e: idx[id(e)])
    return conv, len(rescued)


def cut_transcript(events, retain_tokens, head=None, head_pick=None):
    """完整链回溯（fork-drop ＋ 不撞坎）→ 滤 user/assistant → 孤儿避让 → 从真 user 起 → 旁支 result 捞回。
    head 给了就按消息锚切（active_chain_to_head）、retain_tokens 不用；否则按 token 回溯。"""
    if head and head.startswith("uuid:"):
        chain = active_chain_to_uuid(events, head[5:])
    elif head:
        chain = active_chain_to_head(events, head, head_pick)
    else:
        chain = active_chain_within_retain(events, retain_tokens)
    conv = [o for o in chain if o.get("type") in ("user", "assistant")]
    conv, n_skip = orphan_avoid(conv)
    ks = next((i for i in range(len(conv)) if is_human_turn(conv[i])), 0)
    conv = conv[ks:]
    conv, n_rescued = rescue_orphan_results(conv, events)
    return conv, {"chain_full": len(chain), "head_skipped_for_orphan": n_skip + ks,
                  "rescued_side_branch_results": n_rescued,
                  "final_orphans": len(orphan_indices(conv)),
                  "orphan_tool_uses": len(orphan_tool_use_ids(conv)), "kept": len(conv),
                  "est_tokens": sum(_est_tokens(o) for o in conv)}



# ══════════ Forge-Reload:剥离/温度/校验/结构化试算 ══════════
# 默认全关——不传新参数时,切窗行为与旧版完全一致(已有调用方零影响)。

TEMP_MARKS_PATH = Path.home() / ".forge" / "temperature_marks.json"

# 噪音 user 的判定前缀(系统自动注入,不是人说的话)。整轮删除的依据。
# 噪音名单只有一份:NOISE_KIND(下方)。曾有个 NOISE_PREFIXES 死常量躺在这儿,
# 零使用却长得像生效配置,2026-07-27 排查时差点被它骗出一个假 bug——已删,别再立第二份名单。

# 留痕规则(写入连内容一起带走,读/搜/命令留动作痕):
# label=注记里显示的动作名;name=哪个参数当名字(file_path 会取文件名);
# content=哪个参数是正文(None=不带正文,只留动作);max=正文截断上限(防大文件爆行李)。
NOTE_RULES = {
    # Add your own MCP write tools here so they classify as "write", e.g.:
    #   "mcp__myserver__save_note": {"label": "写入", "name": "title", "content": "content"},
    "Write": {"label": "写入", "name": "file_path", "content": "content"},
    "Edit":  {"label": "修改", "name": "file_path", "content": "new_string"},
    "Read":      {"label": "读",    "name": "file_path", "content": None},
    "Grep":      {"label": "搜",    "name": "pattern",   "content": None},
    "Glob":      {"label": "找文件", "name": "pattern",  "content": None},
    "Bash":      {"label": "命令",  "name": "description", "content": None},
    "WebFetch":  {"label": "抓网页", "name": "url",      "content": None},
    "WebSearch": {"label": "搜网",  "name": "query",    "content": None},
}


# Bash 命令里的写文件特征:重定向(>>、>,排除 2>&1/>&/>=/->)、tee、
# python 的 open(...,'w'/'a'/'x') 与 .write(、sed -i 就地改文件。
# 宁可误判成写入(多留一行痕/多带一块,无害),不可漏判(写入被当命令无痕蒸发——
# 实案:整段笔记用 Bash heredoc 灌进文件,被「命令剥离」整块吞掉)。
_BASH_WRITE_RE = re.compile(
    r"(?:>>"
    r"|(?<![-0-9&<>])>(?![&>=])"
    r"|\btee\b"
    r"|open\([^)]*['\"][wax]\+?b?['\"]"
    r"|\.write\s*\("
    r"|\bsed\s+(-[a-zA-Z]*\s+)*-i\b)"
)


def _bash_is_write(cmd):
    return bool(_BASH_WRITE_RE.search(cmd or ""))


def _tool_kind(name, inp=None):
    """工具三分类:Bash=命令(command);NOTE_RULES 带 content 字段的=写入(write);
    其余含不认识的=读入(read)。命令剥离时不留痕(设计取舍:命令不值得留痕)。
    例外(2026-07-27 乱剥案后加):Bash 里带写文件特征的按「写入」走——
    保留写入时它们完整留下,剥写入时留〔命令写入〕痕,只有纯跑的命令才无痕。"""
    if name == "Bash":
        if _bash_is_write(((inp or {}).get("command") or "")):
            return "write"
        return "command"
    r = NOTE_RULES.get(name or "")
    return "write" if (r and r.get("content")) else "read"


def make_note(block):
    """按 NOTE_RULES 把一个工具调用块变成注记文本;不认识的工具返回 None(直接剥不留痕)。
    全程模板抽字段,机械拼接,零现场创作。"""
    rule = NOTE_RULES.get(block.get("name") or "")
    if not rule:
        return f"〔动作 {block.get('name', '?')}〕"   # 不认识的工具:至少留下干过这件事
    inp = block.get("input") or {}
    if block.get("name") == "Bash" and _bash_is_write(inp.get("command") or ""):
        desc = str(inp.get("description") or "")[:80]
        return f"〔命令写入{(' ' + desc) if desc else ''}〕"
    name = inp.get(rule["name"], "") if rule["name"] else ""
    if rule["name"] == "file_path" and name:
        name = Path(name).name
    head = f"〔{rule['label']}{(' ' + str(name)[:80]) if name else ''}〕"
    return head   # 纯动作痕,不附正文(设计定稿:要完整内容就不点开关、
                  # 原始工具块整个带走;留痕和完整带走是二选一,不是混合体)


def load_temp_marks(stem):
    """读温度名单:{jsonl文件名(不带后缀): [被勾选轮首条user消息的uuid, ...]}。
    没有文件/没有这个窗的记录 → 空集合(没有任何轮被保护)。"""
    try:
        data = json.loads(TEMP_MARKS_PATH.read_text())
        return set(data.get(stem, []))
    except Exception:
        return set()


def save_temp_marks(stem, uuids):
    """写温度名单(面板经守门服务调用)。整文件读-改-写,单用户本地无并发问题。"""
    try:
        data = json.loads(TEMP_MARKS_PATH.read_text())
    except Exception:
        data = {}
    data[stem] = sorted(uuids)
    TEMP_MARKS_PATH.parent.mkdir(exist_ok=True)
    TEMP_MARKS_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=1))


def _split_turns(conv):
    """把事件序列按"真 user 消息"划成轮:返回每个事件所属的轮号数组,以及
    {轮号: 轮首user事件uuid}。轮 = 一条真user + 它后面直到下一条真user之前的全部事件。
    开头若有不属于任何真user的事件(孤儿避让后一般没有),归轮号-1(不受温度保护)。"""
    turn_of, leaders, cur = [], {}, -1
    for ev in conv:
        if is_human_turn(ev):
            cur += 1
            leaders[cur] = ev.get("uuid")
        turn_of.append(cur)
    return turn_of, leaders


# Add your own keepalive/bot message prefixes here if you use any.
NOISE_KIND = {"[Image:": "图片附注",
              "[Request interrupted": "中断标记", "<system-reminder>": "系统提醒", "<task-notification>": "任务通知",
              "<command-name>": "命令", "<local-command-stdout>": "命令输出",
              "[SYSTEM NOTIFICATION": "系统通知"}


def _is_noise_user(ev):
    """是噪音返回类别名(给结算页明细),不是返回 None。"""
    if ev.get("type") != "user":
        return None
    if ev.get("isMeta"):
        return "系统注入"
    text = _event_text(ev).lstrip()
    for p, kind in NOISE_KIND.items():
        if text.startswith(p):
            return kind
    return None


def strip_events(conv, opts, protected_turns=None):
    """剥离引擎。conv=切好的事件列表;opts 是四个开关(True=执行该项剥离):
       tools     剥工具:assistant 行里摘掉 tool_use 块(同事件的 thinking 按教程一并删,
                 因为那是伺候工具的技术思考);纯 tool_result 的 user 行整行删;
                 写入类工具按 NOTE_TOOLS 白名单换成一行注记(opts["notes"]控制)
       reminders 剥系统提醒:噪音 user 开头的整轮删掉(轮=到下一条真user之前)
       thinking  剥思考链:assistant 行里的 thinking 块整块删(带签名一起,教程铁律:
                 要么整块删要么原样留,绝不改写)
       notes     写入类转注记的总开关(依赖 tools 开着才有意义)
    protected_turns=温度保护的轮号集合:这些轮完全跳过一切剥离,原样保留。
    正文 text 块永远一个字不动——这是去重指纹不变的前提,铁律。
    返回 (新事件列表, 统计dict)。"""
    protected_turns = protected_turns or set()
    turn_of, _ = _split_turns(conv)
    stats = {"read_blocks": 0, "write_blocks": 0, "kept_read_blocks": 0, "kept_write_blocks": 0,
             "tool_result_rows": 0, "reminder_turns": 0,
             "thinking_blocks": 0, "notes_written": 0, "rows_dropped": 0}
    # 预扫:tool_use 的 id → 读/写归类,让 tool_result(只带id)能跟着自己的调用走同一开关
    kind_of_id = {}
    for ev in conv:
        c = (ev.get("message") or {}).get("content")
        if isinstance(c, list):
            for b in c:
                if isinstance(b, dict) and b.get("type") == "tool_use":
                    kind_of_id[b.get("id")] = _tool_kind(b.get("name"), b.get("input"))
    def _strip_on(kind):
        if opts.get("all_tools"):
            return True          # 总闸:一键全剥(且无痕,由 _leave_note 判定)
        return {"read": opts.get("reads"), "write": opts.get("writes"),
                "command": opts.get("commands")}.get(kind, opts.get("reads"))
    def _leave_note(kind):
        if opts.get("all_tools"):
            return False         # 总闸剥的,不留任何痕
        return kind in ("read", "write")   # 命令剥了也不留痕
    # 先标出要整轮删的噪音轮
    noise_turns, noise_detail = set(), {}
    if opts.get("reminders"):
        for i, ev in enumerate(conv):
            kind = _is_noise_user(ev)
            if kind and turn_of[i] not in protected_turns:
                if turn_of[i] not in noise_turns:
                    noise_detail[kind] = noise_detail.get(kind, 0) + 1
                noise_turns.add(turn_of[i])
    stats["noise_detail"] = noise_detail
    out = []
    counted_noise = set()
    for i, ev in enumerate(conv):
        t = turn_of[i]
        if t in noise_turns:
            if t not in counted_noise:
                stats["reminder_turns"] += 1
                counted_noise.add(t)
            stats["rows_dropped"] += 1
            continue
        if t in protected_turns:
            out.append(ev)
            continue
        c = (ev.get("message") or {}).get("content")
        if not isinstance(c, list):
            out.append(ev)
            continue
        # 本行有没有"会被剥掉的 tool_use"——有的话,同行伺候它的思考也一起走(教程8.1)
        has_stripped_use = any(isinstance(b, dict) and b.get("type") == "tool_use"
                               and _strip_on(_tool_kind(b.get("name"), b.get("input"))) for b in c)
        new_blocks = []
        for b in c:
            if not isinstance(b, dict):
                new_blocks.append(b)
                continue
            k = b.get("type")
            if k == "tool_use":
                kind = _tool_kind(b.get("name"), b.get("input"))
                if _strip_on(kind):
                    stats[f"{kind}_blocks"] = stats.get(f"{kind}_blocks", 0) + 1
                    if _leave_note(kind):
                        note = make_note(b)
                        if note:
                            new_blocks.append({"type": "text", "text": note})
                            stats["notes_written"] += 1
                    continue
                stats[f"kept_{kind}_blocks"] = stats.get(f"kept_{kind}_blocks", 0) + 1
                new_blocks.append(b)
                continue
            if k in ("tool_result", "server_tool_result"):
                kind = kind_of_id.get(b.get("tool_use_id"), "read")
                if _strip_on(kind):
                    continue
                new_blocks.append(b)
                continue
            if k == "thinking" and has_stripped_use:
                stats["thinking_blocks"] += 1   # 伺候被剥工具的技术思考,随工具走(教程8.1)
                continue
            if k == "thinking" and opts.get("thinking"):
                stats["thinking_blocks"] += 1
                continue
            new_blocks.append(b)
        if not new_blocks:
            stats["rows_dropped"] += 1
            if ev.get("type") == "user":
                stats["tool_result_rows"] += 1
            continue
        if new_blocks != c:   # 内容对比,不是数量对比——"1块换1块"的替换也要生效
            ev = {**ev, "message": {**ev["message"], "content": new_blocks}}
        out.append(ev)
    return out, stats


def drop_out_of_order_thinking(evs):
    """剥离的伴生修复(教程§8.1末段):剥掉工具块后,原本隔着工具的两条 assistant 相邻了,
    后一条的 thinking 在合并视角下会排到前一条正文之后 = 非法(resume 首次请求被拒)。
    标准解法:只删越位的 thinking 块,两边正文一字不动,计数留痕。返回 (新列表, 删了几块)。"""
    out, n = [], 0
    prev_was_asst, asst_seen_non_thinking = False, False
    for ev in evs:
        c = (ev.get("message") or {}).get("content")
        is_asst = ev.get("type") == "assistant"
        if not isinstance(c, list):
            out.append(ev)
            prev_was_asst, asst_seen_non_thinking = is_asst, is_asst
            continue
        seen = asst_seen_non_thinking if (is_asst and prev_was_asst) else False
        blocks = []
        for b in c:
            if isinstance(b, dict) and b.get("type") in ("thinking", "redacted_thinking"):
                if seen:
                    n += 1          # 越位,只能删(改写=签名作废,更非法)
                    continue
                blocks.append(b)
            else:
                blocks.append(b)
                seen = True
        if blocks:
            if blocks != c:
                ev = {**ev, "message": {**ev["message"], "content": blocks}}
            out.append(ev)
        prev_was_asst = is_asst
        asst_seen_non_thinking = seen if is_asst else False
    return out, n


def fetch_protected_turns_before_cut(events, kept, marks):
    """温度名单里被勾选、但落在切点之前(不在 kept 里)的轮,从完整事件里按原文件顺序
    捞出整轮,拼在 kept 前面带走——这就是"温度轮不管多靠前,原文必带"的实现。
    返回 (新kept, 捞回的轮数)。"""
    if not marks:
        return kept, 0, 0
    kept_uuids = {e.get("uuid") for e in kept}
    missing = [u for u in marks if u not in kept_uuids]
    if not missing:
        return kept, 0, 0
    rescued, n = [], 0
    i = 0
    evs = [e for e in events if e.get("type") in ("user", "assistant")]
    while i < len(evs):
        if evs[i].get("uuid") in missing:
            n += 1
            rescued.append(evs[i])
            j = i + 1
            while j < len(evs) and not is_human_turn(evs[j]):
                rescued.append(evs[j])
                j += 1
            i = j
        else:
            i += 1
    return rescued + kept, n, len(rescued)


def preview_snippets(conv, n=2, skip_marked=None):
    """首尾各一轮对话的预览:用户与助手一对一对给(设计要求:
    不是随便抓头尾两条,是"你说的+你说的"那种图有问题,正确格式=你一句我一句)。"""
    def turn_pair(start, direction):
        # 从 start 往 direction 找一条真user,再从它往后找第一条有正文的 assistant
        rng = range(start, len(conv)) if direction > 0 else range(start, -1, -1)
        for i in rng:
            if direction > 0 and skip_marked and conv[i].get("uuid") in skip_marked:
                continue   # 温度轮是额外带走的珍藏,不冒充"首"(首=切点那轮)
            if is_human_turn(conv[i]) and _event_text(conv[i]).strip():
                pair = [{"who": "user", "text": _event_text(conv[i]).strip()[:60]}]
                for j in range(i + 1, len(conv)):
                    if is_human_turn(conv[j]):
                        break
                    if conv[j].get("type") == "assistant" and _event_text(conv[j]).strip():
                        pair.append({"who": "assistant", "text": _event_text(conv[j]).strip()[:60]})
                        break
                return pair, i
        return [], -1
    head, hi = turn_pair(0, +1)
    # 尾轮:从最后往前找真user(注意别和首轮重叠)
    tail = []
    for i in range(len(conv) - 1, hi, -1):
        if is_human_turn(conv[i]) and _event_text(conv[i]).strip():
            tail, _ = turn_pair(i, +1)
            break
    return head, tail


def validate_events(evs):
    """切后体检(照衔尾狗教程的体检清单):任何一条不过,就不许拿去 resume。
    查:非空/uuid唯一/parentUuid链连续/thinking非空带签名/无越位thinking/工具双向配对/至少一条真user。"""
    if not evs:
        return False, "空文件"
    seen, prev = set(), None
    uses, results = set(), set()
    prev_was_asst, asst_seen_non_thinking = False, False
    for ev in evs:
        u = ev.get("uuid")
        if not u or u in seen:
            return False, "uuid 缺失或重复"
        if ev.get("parentUuid") != prev:
            return False, "parentUuid 链断裂"
        seen.add(u); prev = u
        c = (ev.get("message") or {}).get("content")
        is_asst = ev.get("type") == "assistant"
        if not isinstance(c, list):
            prev_was_asst, asst_seen_non_thinking = is_asst, is_asst
            continue
        seen_non_thinking = asst_seen_non_thinking if (is_asst and prev_was_asst) else False
        for b in c:
            if not isinstance(b, dict):
                seen_non_thinking = True
                continue
            k = b.get("type")
            if k in ("thinking", "redacted_thinking"):
                if seen_non_thinking:
                    return False, "thinking 越位(出现在正文/工具之后)"
                if k == "thinking" and not (b.get("thinking") or "").strip():
                    return False, "空 thinking"
                if k == "thinking" and not b.get("signature"):
                    return False, "thinking 缺签名"
                if k == "redacted_thinking" and not b.get("data"):
                    return False, "redacted_thinking 空 data"
            elif k == "tool_use":
                seen_non_thinking = True
                uses.add(b.get("id"))
            elif k in ("tool_result", "server_tool_result"):
                seen_non_thinking = True
                results.add(b.get("tool_use_id"))
            else:
                seen_non_thinking = True
        prev_was_asst = is_asst
        asst_seen_non_thinking = seen_non_thinking if is_asst else False
    if uses != results:
        return False, f"工具不配对(调用{len(uses)}/回执{len(results)})"
    if not any(is_human_turn(e) for e in evs):
        return False, "没有任何真 user 轮"
    return True, "ok"


def strip_opts_from_args(a):
    """CLI 参数 → 剥离开关。全没传 = 全关 = 老行为。--strip-tools 是 reads+writes 双开的别名。"""
    return {"all_tools": a.strip_all_tools,
            "reads": a.strip_reads or a.strip_tools, "writes": a.strip_writes or a.strip_tools,
            "commands": a.strip_commands or a.strip_tools,
            "reminders": a.strip_reminders, "thinking": a.strip_thinking}

def tail_turn_state(transcript):
    """读 jsonl 尾部,判定最后一轮是否已收完(为堵"落了一半就切"):
    实测案例:工具回执落盘后文件增长+静默 8 秒即判 SETTLED 动刀,而慢速模型的收尾正文
    晚 2 秒才落盘 → 那段正文被切在门外。教训:size 静默 ≠ 轮结束,必须看尾部内容形态。
    返回 (state, why):
      complete          尾是 assistant 正文——真收完,可切
      thinking_only     尾是纯思考——可能空回(4.8 病)也可能正文在路上,多等一倍静默再放行
      awaiting_response 尾是 user 发话/tool_result——回复未落,绝不切
      awaiting_tool     assistant 的 tool_use 还没等到 result——轮没走完,绝不切
    ⚠️ API error 掐死的孤儿轮会一直 awaiting_* → timeout 中止不切(旧窗原样,与"宁可不切"同精神)。"""
    try:
        lines = open(transcript, encoding="utf-8").read().split("\n")  # 不用 splitlines(U+2028 老坑)
    except OSError:
        return "awaiting_response", "transcript 读不到"
    msgs = []
    for ln in lines[-400:]:
        if not ln.strip():
            continue
        try:
            o = json.loads(ln)
        except Exception:
            continue  # 尾行可能正被写一半,略过
        if o.get("type") not in ("user", "assistant"):
            continue
        m = o.get("message") or {}
        if m.get("role") in ("user", "assistant"):
            msgs.append(m)
    if not msgs:
        return "awaiting_response", "尾部无消息事件"
    pending = set()
    for m in msgs:
        c = m.get("content")
        if isinstance(c, list):
            for b in c:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "tool_use":
                    pending.add(b.get("id"))
                elif b.get("type") == "tool_result":
                    pending.discard(b.get("tool_use_id"))
    last = msgs[-1]
    c = last.get("content")
    blocks = c if isinstance(c, list) else ([{"type": "text", "text": c}] if isinstance(c, str) else [])
    kinds = {b.get("type") for b in blocks if isinstance(b, dict)}
    if last.get("role") == "user":
        return "awaiting_response", ("尾是tool_result,回复正文未落" if "tool_result" in kinds else "尾是user发话,回复未落")
    if pending:
        return "awaiting_tool", f"{len(pending)}个tool_use还没等到result"
    if any(isinstance(b, dict) and b.get("type") == "text" and (b.get("text") or "").strip() for b in blocks):
        return "complete", "正文已落"
    if "thinking" in kinds:
        return "thinking_only", "尾是纯思考(空回或正文在路上)"
    return "complete", "尾是assistant非文本块"


def _cc_card(session):
    """那个 tmux 窗里 CC 进程的状态卡片(~/.claude/sessions/<pid>.json):
    含 sessionId(此刻真正在跑哪个会话) 和 status(busy/idle)。拿不到返回 None。"""
    if not session:
        return None
    try:
        pane = subprocess.run(["tmux", "list-panes", "-t", f"{session}:0", "-F", "#{pane_pid}"],
                              capture_output=True, text=True, timeout=5).stdout.strip().split("\n")[0]
        if not pane:
            return None
        pids = [pane] + subprocess.run(["pgrep", "-P", pane], capture_output=True,
                                       text=True, timeout=5).stdout.split()
        for p in pids:
            f = Path.home() / ".claude" / "sessions" / f"{p}.json"
            if f.exists():
                return json.loads(f.read_text())
    except Exception:
        return None
    return None


def assert_right_window(session, transcript):
    """切之前对一次现场事实:这个 tmux 窗此刻真正在跑的会话,必须就是我们要切的那个文件。

    调用方给的窗名要经人工维护的对照环节——会话档案、
    还有一张手写的「窗名→tmux名」对照表。任一环节过期或写错,就会「切 A 的内容、
    却把 B 窗重启掉」,两个窗一起坏。这道闸绕开那两样,直接问 tmux 现在跑的是谁。
    拿不到状态卡片时只告警不阻断(这道校验尽力而为;真落盘那道闸另有 _tmux_busy 兜)。"""
    card = _cc_card(session)
    if card is None:
        print(f"[窗校验] 读不到 {session} 的状态,这道校验跳过(不阻断)", flush=True)
        return
    actual, want = card.get("sessionId"), Path(transcript).stem
    if actual and actual != want:
        raise SystemExit(
            f"窗对不上——中止,一个字都没切。\n"
            f"  tmux 窗「{session}」此刻跑的是 {actual}\n"
            f"  而要切的文件是         {want}\n"
            f"  (多半是窗名对照表过期了。"
            f"照切会变成:切了这个窗的内容,却把另一个窗重启掉。)")


def _tmux_busy(session):
    """那个 tmux 窗里的 CC 此刻是不是正在干活。两个信号,任一说忙就当忙:
      ① ~/.claude/sessions/<pid>.json 的 status 字段——CC 自己维护的,权威
      ② 屏上有 esc to interrupt——2026-07-27 实测新版界面抓不到(屏底只剩状态栏),
         已降级为补充信号,绝不单独采信。当初只用它,把正在干活的窗判成了闲。
    任何一步拿不准(找不到窗/读不到状态/异常)一律当「忙」:判忙最坏是多等一会儿,
    判闲错了会切在落盘前、把那一轮回复整个切没。宁可多等,不可切早。"""
    if not session:
        return True
    card = _cc_card(session)
    if card is None or card.get("status") != "idle":
        return True
    try:
        out = subprocess.run(["tmux", "capture-pane", "-t", f"{session}:0", "-p"],
                             capture_output=True, text=True, timeout=5).stdout
        if "esc to interrupt" in out:
            return True
    except Exception:
        return True
    return False


def wait_settle(transcript, quiet=8.0, timeout=600.0, session=None):
    """等 jsonl 写盘稳：先等 size 涨过 start（grown=本轮真落了盘）、再等连续 quiet 秒不变，才返回。堵"砍那轮消失"。
    ⚠️ CC 是【整轮结束才一次性落盘】：wait_settle 启动时本轮还没落、size 纹丝不动；只凭"静默 quiet 秒"就切，会把"还没落盘的不动"误判成"落盘完的不动"、切在落盘前（2026-06-28 实测：本轮拖 13s 才落盘 > 5s 静默→连续切失败、回复没保住）。故必须先见 grown、再凭静默切。
    用字节大小、不用行数：最后一行还在写时行数已 +1、但字节仍在涨，字节级才抓得准"真写完"。
    观测 log：只在真切(detached)时跑→写进 /tmp/forge_reload_<session>.log("w"覆盖、不累积)；
    只在 start / 字节每变 / 返回 三处各记一行（不是每 0.5s 一行），十几行封顶。诊断"为什么这轮回复没落盘"。"""
    t0, last, since, last_state = time.time(), -1, time.time(), None
    start = os.path.getsize(transcript) if os.path.exists(transcript) else -1
    grown = False  # 已见 size 涨过 start = 本轮真落了盘；没 grown 前,绝不凭静默切（CC 整轮才一次性落盘）
    print(f"[wait_settle] start size={start}", flush=True)
    # 2026-07-27 加：面板切窗带来的新场景——窗子静置多时(实测:静置 27 分钟的窗)，压根没有
    # 「待落盘的一轮」，而原逻辑死等 size 涨、必然熬到 600s 超时中止，表现为「按了切、毫无动静」。
    # 放行需三个条件同时成立，少一个都可能切在落盘前：
    #   ①文件静置远超静默阈值 ②尾轮是收完的 assistant 正文 ③那个 tmux 窗确实不在干活
    # ①单独不够：深度思考轮可以 8 分钟不写盘；②③正是用来区分「没落盘的不动」和「落完了的不动」。
    if start >= 0:
        age = time.time() - os.path.getmtime(transcript)
        if age >= max(quiet * 2, 30):
            state, why = tail_turn_state(transcript)
            if state == "complete" and not _tmux_busy(session):
                print(f"[wait_settle] 静置 {age:.0f}s + 尾轮完整 + {session or 'tmux'} 未在干活 "
                      f"→ 无待落盘轮,直接放行 size={start}", flush=True)
                return start
            print(f"[wait_settle] 静置 {age:.0f}s 但尾轮={state}({why})或窗在忙 → 走常规等待", flush=True)
    while time.time() - t0 < timeout:
        try:
            n = os.path.getsize(transcript)
        except OSError:
            n = -1
        if n != last:
            if last != -1:
                tag = "GROWN" if n > start else "shrunk"
                print(f"[wait_settle] +{time.time()-t0:.1f}s  size {last}→{n}  ({tag} vs start {start})", flush=True)
            if n > start:
                grown = True
            last, since = n, time.time()
        elif grown and time.time() - since >= quiet:
            state, why = tail_turn_state(transcript)  # 07-23 加牙:静默≠轮结束,尾轮没收完绝不切
            settled = state == "complete" or (state == "thinking_only" and time.time() - since >= quiet * 2)
            if settled:
                print(f"[wait_settle] +{time.time()-t0:.1f}s  SETTLED 返回 size={n}  (静默{quiet}s; 尾轮={state}; vs start {'涨了' if n > start else '没涨——这轮回复没落盘!'})", flush=True)
                return n
            if state != last_state:
                print(f"[wait_settle] +{time.time()-t0:.1f}s  静默{quiet}s但尾轮未收完({why}),继续等", flush=True)
                last_state = state
        time.sleep(0.5)
    # timeout 一律中止不切(教训加固):此前 TIMEOUT 只打警告照样切,若本轮
    # 一直没落盘(深度思考轮实证可达 8m20s,远超旧默认 90s),会带着丢失的最后一轮切窗——
    # "砍那轮消失"换个门进来。宁可不切:旧窗原样还在,等落盘后重跑零损失。与洞②同精神。
    print(f"[wait_settle] +{time.time()-t0:.1f}s  TIMEOUT——中止不切!size={last} (vs start "
          f"{'涨过但没等到静默,文件仍在被写?' if grown else '没涨——本轮回复没落盘(可能还在思考/生成)'});"
          f"旧窗未动,等本轮真落盘后重跑即可", flush=True)
    raise SystemExit(1)


def cut_and_write(transcript, retain, proj_dir, head=None, head_pick=None, strip_opts=None):
    events = read_transcript(Path(transcript))
    kept, stats = cut_transcript(events, retain, head, head_pick)
    if not kept:
        raise SystemExit("切完为空，中止")
    if stats["final_orphans"]:
        raise SystemExit(f"切完仍有孤儿 {stats['final_orphans']}，中止（绝不砍出起不来的 session）")
    if stats.get("orphan_tool_uses"):
        raise SystemExit(f"切片含孤儿 tool_use {stats['orphan_tool_uses']} 个（调了没结果、API error 留下）——中止，绝不带病切窗（洞②）")
    # Forge-Reload:温度轮捞回(切点之前被勾的轮拼到行李最前)→剥离→(下面 rewrite 后)体检
    marks = load_temp_marks(Path(transcript).stem)
    kept, n_rescued_temp, _n_ev = fetch_protected_turns_before_cut(events, kept, marks)
    stats["temp_turns_rescued"] = n_rescued_temp
    if strip_opts and any(strip_opts.get(k) for k in ("all_tools", "reads", "writes", "commands", "reminders", "thinking")):
        turn_of, leaders = _split_turns(kept)
        protected = {t for t, u in leaders.items() if u in marks}
        kept, s_stats = strip_events(kept, strip_opts, protected)
        kept, n_ooo = drop_out_of_order_thinking(kept)
        s_stats["out_of_order_thinking_dropped"] = n_ooo
        stats.update({f"stripped_{k}": v for k, v in s_stats.items()})
        stats["est_tokens"] = sum(_est_tokens(o) for o in kept)
        stats["kept"] = len(kept)
        if not kept:
            raise SystemExit("剥离后为空,中止")
    new_sid = str(uuid.uuid4())
    rew = relink_chain(kept, new_sid)
    # 行李剥 usage:行李里 assistant 行的 usage 是旧窗切点前的水位(如 705K),
    # 新窗的 context_warn hook 和 /context 都按"最新 assistant usage"读,会被行李冒充
    # 到第一条新回复才恢复——剥掉后新窗水位从零起算;下游消费不应依赖行李里的旧 usage
    for e in rew:
        if e.get("type") == "assistant" and isinstance(e.get("message"), dict):
            e["message"].pop("usage", None)
    ok, why = validate_events(rew)   # 切后体检:不过不许写盘,更不许 resume(教程§11)
    if not ok:
        raise SystemExit(f"切后体检不通过:{why}——中止,旧窗原样未动")
    out = Path(proj_dir) / f"{new_sid}.jsonl"
    out.write_text("".join(json.dumps(e, ensure_ascii=False) + "\n" for e in rew), encoding="utf-8")
    hist = Path(os.path.expanduser("~/.forge/forge_reload_history.json"))
    hist.parent.mkdir(exist_ok=True)
    h = json.loads(hist.read_text()) if hist.exists() else []
    h.append({"ts": datetime.now().isoformat(), "old": Path(transcript).stem, "new": new_sid, **stats})
    hist.write_text(json.dumps(h, ensure_ascii=False, indent=2))
    return new_sid, out, stats


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--transcript", required=True, help="当前 session 的 jsonl 路径")
    ap.add_argument("--session", help="tmux session 名（respawn 用）")
    ap.add_argument("--retain", type=int, default=150000)
    ap.add_argument("--head", help="按消息锚切：切点=活动链上文本含此串的真 user 消息（头钉死不漂移，给了就不看 --retain）")
    ap.add_argument("--head-pick", type=int, help="--head 命中多条时选第几条（1=最近）")
    ap.add_argument("--proj-dir", help="新 jsonl 写哪，默认 transcript 同目录")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--json", action="store_true", help="dry-run 输出结构化 JSON(面板用)")
    ap.add_argument("--strip-tools", action="store_true", help="=同时开 --strip-reads --strip-writes(兼容老用法)")
    ap.add_argument("--strip-all-tools", action="store_true", help="总闸:全部工具一键剥掉且不留痕")
    ap.add_argument("--strip-commands", action="store_true", help="命令(Bash)剥掉且不留痕")
    ap.add_argument("--strip-reads", action="store_true", help="读入内容剥成一行动作痕(读/搜/抓网页)")
    ap.add_argument("--strip-writes", action="store_true", help="写入内容剥成动作痕+完整正文(写笔记/写记忆等)")
    ap.add_argument("--strip-reminders", action="store_true", help="剥系统提醒(噪音轮整轮删)")
    ap.add_argument("--strip-thinking", action="store_true", help="剥思考链(整块删,默认保留)")
    ap.add_argument("--no-notes", action="store_true", help="关掉写入类转注记")
    ap.add_argument("--no-restart", action="store_true")
    ap.add_argument("--_detached", action="store_true", help=argparse.SUPPRESS)
    a = ap.parse_args()
    proj_dir = a.proj_dir or str(Path(a.transcript).parent)

    if a.dry_run:
        events = read_transcript(Path(a.transcript))
        kept, stats = cut_transcript(events, a.retain, a.head, a.head_pick)
        # 试算和真切必须共用同一条管线(教程§4),温度捞回+剥离照做,只是不写盘
        marks = load_temp_marks(Path(a.transcript).stem)
        kept, stats["temp_turns_rescued"], _n_ev = fetch_protected_turns_before_cut(events, kept, marks)
        so = strip_opts_from_args(a)
        if any(so.get(k) for k in ("all_tools", "reads", "writes", "commands", "reminders", "thinking")):
            turn_of, leaders = _split_turns(kept)
            protected = {t for t, u in leaders.items() if u in marks}
            kept, s_stats = strip_events(kept, so, protected)
            kept, n_ooo = drop_out_of_order_thinking(kept)
            s_stats["out_of_order_thinking_dropped"] = n_ooo
            stats.update({f"stripped_{k}": v for k, v in s_stats.items()})
            stats["est_tokens"] = sum(_est_tokens(o) for o in kept)
            stats["kept"] = len(kept)
        head_prev, tail_prev = preview_snippets(kept, skip_marked=marks)
        rounds = sum(1 for e in kept if is_human_turn(e))
        result = {"events_total": len(events), **stats,
                  "kept_rounds": rounds,
                  "est_tokens_k": f"≈{stats['est_tokens'] // 1000}K",
                  "temp_protected": len(marks),
                  "head_preview": head_prev, "tail_preview": tail_prev}
        if a.json:
            print(json.dumps(result, ensure_ascii=False))
        else:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if a._detached:  # detached 分支：等落盘稳 → 切 → respawn
        wait_settle(a.transcript, session=a.session)
        # 等落盘可能等了好几分钟,这期间那个窗有可能已经换了会话——真动刀前再对一次现场
        assert_right_window(a.session, a.transcript)
        new_sid, out, stats = cut_and_write(a.transcript, a.retain, proj_dir, a.head, a.head_pick,
                                            strip_opts=strip_opts_from_args(a))
        cwd = proj_dir
        try:
            r = subprocess.run(["tmux", "display-message", "-p", "-t", a.session, "#{pane_current_path}"],
                               capture_output=True, text=True, timeout=5)
            cwd = r.stdout.strip() or proj_dir
        except Exception:
            pass
        # 凭证透传：respawn-pane 起的新 shell 不继承发起窗的环境、也不会去跑 claude-yw
        # 这类 alias，会裸奔没凭证 → 弹 login。这里把当前渠道的 ANTHROPIC_* 打进 tmux
        # session 环境，respawn 起的新 claude 就能继承。有则 set（自动跟随当前渠道 yw/or），
        # 无则 unset（切回订阅/官方号时清掉残留，中转号与订阅号互不污染）。
        for _k in ("ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY"):
            _v = os.environ.get(_k)
            if _v:
                subprocess.run(["tmux", "set-environment", "-t", a.session, _k, _v])
            else:
                subprocess.run(["tmux", "set-environment", "-u", "-t", a.session, _k])
        subprocess.run(["tmux", "respawn-pane", "-k", "-t", a.session, "-c", cwd,
                        f"claude --resume {new_sid} --dangerously-skip-permissions"])
        return 0

    if a.no_restart:
        new_sid, out, stats = cut_and_write(a.transcript, a.retain, proj_dir, a.head, a.head_pick,
                                            strip_opts=strip_opts_from_args(a))
        print(json.dumps({"new_sid": new_sid, "out": str(out), **stats}, ensure_ascii=False, indent=2))
        return 0

    # 默认：起 detached（等落盘稳→切→respawn），主进程立刻返回
    if not a.session:
        raise SystemExit("respawn 模式需 --session")
    assert_right_window(a.session, a.transcript)  # 按下切的当场就验,错了立刻回面板上报人看
    if a.head:  # 预检：head 找不到/命中多条要当场报人看，不能等 detached 后烂在 log 里
        # 2026-07-27 修:面板点选的切点是 uuid: 前缀,这里原先没分流、整串丢进按文字搜的函数,
        # 于是试算(走 cut_transcript,分流是对的)永远过、一点"确认换窗"必炸。两条路要认同一套规矩。
        _ev = read_transcript(Path(a.transcript))
        if a.head.startswith("uuid:"):
            active_chain_to_uuid(_ev, a.head[5:])
        else:
            active_chain_to_head(_ev, a.head, a.head_pick)
    log = f"/tmp/forge_reload_{a.session}.log"   # 带 session 名:claude/arch 各写各的、俩窗同切不串
    subprocess.Popen(
        [sys.executable, __file__, "--transcript", a.transcript, "--session", a.session,
         "--retain", str(a.retain), "--proj-dir", proj_dir, "--_detached"]
        + (["--head", a.head] + (["--head-pick", str(a.head_pick)] if a.head_pick else []) if a.head else [])
        # 2026-07-27 修:原先漏传 --strip-all-tools 和 --strip-commands。面板上「一键全剥」「命令」
        # 两个开关点亮后,试算照实显示剥掉了,真切却没把开关递给后台进程 → 那些东西原样进新窗。
        # 所见非所得,而且是往"多带了本该扔的"方向错。这里必须和 strip_opts_from_args 一字对齐。
        + [f for f, on in (("--strip-all-tools", a.strip_all_tools),
                           ("--strip-commands", a.strip_commands or a.strip_tools),
                           ("--strip-reads", a.strip_reads or a.strip_tools),
                           ("--strip-writes", a.strip_writes or a.strip_tools),
                           ("--strip-reminders", a.strip_reminders),
                           ("--strip-thinking", a.strip_thinking), ("--no-notes", a.no_notes)) if on],
        stdout=open(log, "w"), stderr=subprocess.STDOUT, start_new_session=True,
        env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parent)},
    )
    print(f"已布置 detached forge：等本轮落盘稳 → 切 → respawn。log: {log}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
