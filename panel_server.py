#!/usr/bin/env python3
"""Forge-Reload 面板的守门服务(纯本地,零第三方依赖)。

干什么:给浏览器里的面板页(panel.html)供数据、代跑 forge_reload。
只监听 127.0.0.1——信不出这台电脑,家规。

接口(全部返回 JSON):
  GET  /                    面板页本体(panel.html)
  GET  /api/windows         会话列表:显示名/水位/最后活动(扫 config 的 project_dir 下 recent_days 内的 jsonl)
  GET  /api/messages?sid=   该窗活动链上最近的真 user 消息(供点切点/勾温度)
  POST /api/marks           {"sid":..., "uuids":[...]} 存温度名单(整轮保护,存轮首 user 的 uuid)
  POST /api/dryrun          {"sid":..., "head_uuid":..., "strips":{...}} 试算,回 forge_reload 的结构化结果
  POST /api/forge           同上参数,真切:forge_reload 走 detached(等落盘稳→切→respawn tmux)

跑法:python3 panel_server.py   然后浏览器开 http://127.0.0.1:8798
"""
from __future__ import annotations

import json
import re
import time
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))
import forge_reload as K

HERE = Path(__file__).resolve().parent
# 全部现场配置都在 config.json(照 config.example.json 抄一份改):
#   project_dir  jsonl 所在目录(~/.claude/projects/<你的项目目录名>),必填
#   tmux         {会话id前8位: tmux session 名} —— 真切/respawn 要用,只试算可不配
#   labels       {会话id前8位: 显示名} —— 不配就显示 id 前 8 位
#   port / recent_days  可选,默认 8798 / 7 天
_CFG = json.loads((HERE / "config.json").read_text()) if (HERE / "config.json").exists() else {}
PORT = _CFG.get("port", 8798)
PROJ_DIR = Path(_CFG.get("project_dir", "")).expanduser()
TMUX_OF = _CFG.get("tmux", {})
LABELS = _CFG.get("labels", {})
RECENT_DAYS = _CFG.get("recent_days", 7)


_SID_RE = re.compile(r"^[0-9a-fA-F-]{8,64}$")


def _safe_sid(sid: str) -> str:
    """sid 会被拼进文件路径,必须先验形。只放行 uuid 形状的字符串:
    没有点、没有斜杠,也就不可能拼出 ../ 跑到别的目录去。本地服务风险低,但拼路径的
    参数一律先验形是纪律,不看它现在能不能被利用。"""
    if not sid or not _SID_RE.match(sid):
        raise ValueError(f"sid 形状不对:{sid[:40]!r}")
    return sid


def _ctx_of(jsonl: Path) -> int:
    """读 jsonl 尾部最后一条带用量小票的 assistant,算当前上下文占用(和右下角提示同源)。

    只读文件尾部 512KB,不再整读:长会话的 jsonl 可达几十 MB,
    每次刷新窗列表都把每个窗整读一遍进内存,面板一打开就卡好几秒。
    用量小票在最后一条 assistant 上,尾部足够找到。
    """
    try:
        size = jsonl.stat().st_size
        with jsonl.open("rb") as f:
            if size > 512 * 1024:
                f.seek(size - 512 * 1024)
                f.readline()          # 丢掉可能被切半的那行
            lines = f.read().decode("utf-8", errors="replace").split("\n")
    except OSError:
        return 0
    for ln in reversed(lines[-300:]):
        if '"usage"' not in ln:
            continue
        try:
            o = json.loads(ln)
        except Exception:
            continue
        u = (o.get("message") or {}).get("usage") or {}
        if u and o.get("type") == "assistant":
            return (u.get("input_tokens", 0) + u.get("cache_read_input_tokens", 0)
                    + u.get("cache_creation_input_tokens", 0))
    return 0


def api_windows() -> dict:
    """会话列表 = project_dir 下 recent_days 内的 jsonl。每个:显示名/水位/最后动静。"""
    wins = []
    cutoff = time.time() - RECENT_DAYS * 86400
    for jsonl in PROJ_DIR.glob("*.jsonl"):
        if jsonl.stat().st_mtime < cutoff:
            continue
        sid = jsonl.stem
        if not _SID_RE.match(sid):
            continue
        wins.append({"sid": sid, "name": LABELS.get(sid[:8], sid[:8]),
                     "tmux": TMUX_OF.get(sid[:8], ""),
                     "ctx": _ctx_of(jsonl),
                     "mtime": int(jsonl.stat().st_mtime)})
    wins.sort(key=lambda w: -w["mtime"])
    return {"windows": wins}


def api_messages(sid: str) -> dict:
    """活动链上最近 limit 条真 user 消息(时间正序),带温度勾选状态。"""
    jsonl = PROJ_DIR / f"{_safe_sid(sid)}.jsonl"
    events = K.read_transcript(jsonl)
    by_uuid = {e.get("uuid"): e for e in events if e.get("uuid")}
    leaf = next((e.get("uuid") for e in reversed(events) if e.get("type") in ("user", "assistant")), None)
    chain, cur, seen = [], leaf, set()
    while cur and cur in by_uuid and cur not in seen:
        seen.add(cur)
        chain.append(by_uuid[cur])
        cur = by_uuid[cur].get("parentUuid")
    chain.reverse()
    marks = K.load_temp_marks(sid)
    msgs = [{"uuid": e.get("uuid"), "ts": (e.get("timestamp") or "")[5:16].replace("T", " "),
             "text": K._event_text(e).strip()[:80], "marked": e.get("uuid") in marks}
            for e in chain if K.is_human_turn(e) and K._event_text(e).strip()
            and not K._is_noise_user(e)]
    return {"messages": msgs}   # 全量给,滚不滚动是页面的事


def api_turn(sid: str, uuid_: str) -> dict:
    """展开用:给某条用户消息的uuid,返回那一轮助手的回答正文(text块拼接,不含思考)。"""
    events = K.read_transcript(PROJ_DIR / f"{_safe_sid(sid)}.jsonl")
    texts, in_turn = [], False
    for e in events:
        if e.get("uuid") == uuid_:
            in_turn = True
            continue
        if not in_turn:
            continue
        if K.is_human_turn(e):
            break
        if e.get("type") == "assistant":
            t = K._event_text(e).strip()
            if t:
                texts.append(t)
    return {"reply": "\n\n".join(texts) or "(这一轮没有正文回答)"}


def _run_forge(sid: str, body: dict, real: bool) -> dict:
    """拼 forge_reload 命令跑之。real=False 试算(--dry-run --json);True 真切(detached+respawn)。"""
    jsonl = PROJ_DIR / f"{_safe_sid(sid)}.jsonl"
    cmd = [sys.executable, str(HERE / "forge_reload.py"), "--transcript", str(jsonl)]
    if body.get("head_uuid"):
        cmd += ["--head", f"uuid:{body['head_uuid']}"]
    strips = body.get("strips") or {}
    if strips.get("all_tools"):
        cmd += ["--strip-all-tools"]
    if strips.get("commands"):
        cmd += ["--strip-commands"]
    if strips.get("reads"):
        cmd += ["--strip-reads"]
    if strips.get("writes"):
        cmd += ["--strip-writes"]
    if strips.get("noise"):
        cmd += ["--strip-reminders"]
    if strips.get("thinking"):
        cmd += ["--strip-thinking"]
    if real:
        tmux = TMUX_OF.get(sid[:8], "")
        if not tmux:
            return {"error": f"会话 {sid[:8]} 没配 tmux 名——去 config.json 的 tmux 里加一行(id前8位: tmux名)"}
        cmd += ["--session", tmux]
    else:
        cmd += ["--dry-run", "--json"]
    # HOME 必须给:forge_reload 要读 ~/.forge/temperature_marks.json(温度名单)。缺了它 Path.home()
    # 只能靠系统用户库兜底,macOS 上多半兜得住但那是运气不是设计,不赌。
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=300,
                       env={"PYTHONPATH": str(HERE), "HOME": str(Path.home()),
                            "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin"})
    if r.returncode != 0:
        return {"error": (r.stderr or r.stdout).strip()[-400:]}
    if real:
        return {"ok": True, "note": "已布置:等这一轮落盘稳→切→原地重启新窗。终端那边稍等片刻就会换好。"}
    try:
        return json.loads(r.stdout.strip().splitlines()[-1])
    except Exception:
        return {"error": r.stdout[-400:]}


class H(BaseHTTPRequestHandler):
    def _send(self, obj, code=200, ctype="application/json"):
        body = obj if isinstance(obj, bytes) else json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        p = urlparse(self.path)
        try:
            if p.path == "/":
                self._send((HERE / "panel.html").read_bytes(), ctype="text/html; charset=utf-8")
            elif p.path == "/api/windows":
                self._send(api_windows())
            elif p.path == "/api/messages":
                sid = parse_qs(p.query).get("sid", [""])[0]
                self._send(api_messages(sid))
            elif p.path == "/api/turn":
                q = parse_qs(p.query)
                self._send(api_turn(q.get("sid", [""])[0], q.get("uuid", [""])[0]))
            else:
                self._send({"error": "not found"}, 404)
        except Exception as e:
            self._send({"error": str(e)[:300]}, 500)

    def _origin_ok(self) -> bool:
        """浏览器里任意一个网页都能往 127.0.0.1 发 POST——跨域读不到响应,但请求照样被执行。
        /api/forge 是不可逆的(真切窗),所以校验来源:只认本面板自己发的。
        没有 Origin 头的一律放行:那是 curl / 脚本直连,不是浏览器发起的跨站请求。"""
        o = self.headers.get("Origin")
        return o is None or o in (f"http://127.0.0.1:{PORT}", f"http://localhost:{PORT}")

    def do_POST(self):
        p = urlparse(self.path)
        if not self._origin_ok():
            self._send({"error": "来源不对,拒绝——这个口子只认面板自己发的请求"}, 403)
            return
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
            if p.path == "/api/marks":
                K.save_temp_marks(body["sid"], body.get("uuids", []))
                self._send({"ok": True})
            elif p.path == "/api/dryrun":
                self._send(_run_forge(body["sid"], body, real=False))
            elif p.path == "/api/forge":
                self._send(_run_forge(body["sid"], body, real=True))
            else:
                self._send({"error": "not found"}, 404)
        except Exception as e:
            self._send({"error": str(e)[:300]}, 500)

    def log_message(self, fmt, *args):
        pass


if __name__ == "__main__":
    if not _CFG or not PROJ_DIR.is_dir():
        print("还没配好:把 config.example.json 抄一份改名 config.json,")
        print("把 project_dir 指到你的 ~/.claude/projects/<项目目录>,再来。")
        sys.exit(1)
    print(f"Forge-Reload 面板开张: http://127.0.0.1:{PORT}  (Ctrl+C 打烊)")
    ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
