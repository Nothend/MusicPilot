"""MusicPilot MCP 服务：6 个业务工具，通过 MusicPilot 的 HTTP API 工作，不 import 它的内部模块。

运行：mcp_server/.venv/bin/python mcp_server/server.py   （配置全部来自环境变量，见 Config）
传输：streamable HTTP，路径 /mcp，要求 `Authorization: Bearer <MUSICPILOT_MCP_TOKEN>`。
"""
import functools
import hmac
import os
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings

from musicpilot_client import MusicPilotClient, MusicPilotError

ACTIVE = ("queued", "running")
MAX_IDS = 20
_PATH = re.compile(r"(?:/[\w.\-@+]+){2,}")      # 不含空格：否则会吞掉路径后面的正常文字


def _clean(text: Any) -> str:
    """去掉文本里的服务器路径，Hermes/用户不需要看到。"""
    return _PATH.sub("<路径>", str(text or ""))


def _summary(j: Dict[str, Any]) -> Dict[str, Any]:
    status = j.get("status", "")
    return {"task_id": j.get("id"), "title": j.get("title", ""), "status": status,
            "finished": status not in ACTIVE, "message": _clean(j.get("message")), "total": j.get("total", 0),
            "processed": j.get("processed", 0), "current": _clean(j.get("current")),
            "counts": j.get("counts") or {}, "fail_kinds": j.get("fail_kinds") or {},
            "created": j.get("created"), "started": j.get("started"), "finished_at": j.get("finished")}


_PAN_STATUS = {"downloading": "running", "review": "review", "done": "done", "failed": "failed", "rejected": "cancelled"}
_SUGGEST_PAN_KINDS = ("no_copyright", "vip_only", "need_purchase", "no_url")     # 平台这边下不了，网盘里也许有
_REVIEW_NEXT = ("把 review.original（文件原有标签，注意看有没有广告）和 review.proposed（将写入的标签）展示给用户，"
                "让用户在 use_proposed（清空原标签只写推荐的）/ keep_original（保留原样）/ reject（放弃）里选一个，"
                "再调用 review_pan_download。用户确认之前不要代选。")


def _is_pan(task_id: str) -> bool:
    return str(task_id or "").startswith("pan-")


def _pan_summary(t: Dict[str, Any]) -> Dict[str, Any]:
    status = _PAN_STATUS.get(t.get("state", ""), t.get("state", ""))
    out = {"task_id": t.get("task_id"), "kind": "pan", "title": f"{t.get('artist', '')} - {t.get('title', '')}",
           "status": status, "finished": status in ("done", "failed", "cancelled"), "needs_review": status == "review", "skipped": bool(t.get("skipped")),
           "message": _clean(t.get("message")), "created": t.get("created_at"), "finished_at": None}
    if t.get("final_name"):
        out["file_name"] = t["final_name"]
    return out


def _guard(fn):
    """把客户端错误转成工具错误（isError），其余异常原样抛出。"""
    @functools.wraps(fn)          # 保留签名：MCPServer 靠它生成工具的参数 schema
    def wrap(*a, **k):
        try:
            return fn(*a, **k)
        except MusicPilotError as e:
            raise ToolError(str(e)) from None
    return wrap


def build_server(mp: MusicPilotClient) -> MCPServer:
    mcp = MCPServer("musicpilot", instructions=(
        "音乐下载（MusicPilot）。流程：search_music 得到候选 → 让用户选 → download_music 提交 → "
        "get_download_task 查进度。candidate_id 是音乐平台的歌曲 ID，只能来自 search_music 的结果。"
        "标 vip_only 的歌需要 VIP 账号才能下无损，可能失败。"))

    @mcp.tool()
    @_guard
    def search_music(query: str, limit: int = 8, source: str = "auto") -> Dict[str, Any]:
        """搜索单曲，返回编号候选（最多 20 条）。source：auto（默认：先搜音乐平台，平台完全没有才去网盘）/ platform（只搜平台）/ pan（只搜网盘）。
        平台被限流时报错，不会去网盘凑数，也不代表没有这首歌。网盘来源的候选下载后要先审核标签才能入库。"""
        query = (query or "").strip()
        if not query:
            raise ToolError("请提供搜索关键词")
        if source not in ("auto", "platform", "pan"):
            raise ToolError("source 只能是 auto / platform / pan")
        limit = max(1, min(20, int(limit)))
        note = ""
        if source in ("auto", "platform"):
            res = mp.search(query[:100], limit)
            if res or source == "platform":
                return {"source": "netease", "count": len(res), "results": [
                    {"index": i, "candidate_id": r["id"], "title": r["name"], "artists": r.get("artists") or [],
                     "album": r.get("album", ""), "duration_s": r.get("duration_s"), "vip_only": bool(r.get("vip"))}
                    for i, r in enumerate(res, 1)]}
            note = "音乐平台没有找到，已改搜网盘。"
        try:
            pan = mp.pan_search(query[:100], limit)
        except MusicPilotError as e:
            if source == "auto":             # 兜底这一步出问题，不该把「平台没有」变成报错：如实说明备选没搜成
                why = "网盘渠道未启用" if (e.kind == "bad_request" and "网盘" in e.detail) else f"网盘搜索没成功（{e}）"
                return {"source": "netease", "count": 0, "results": [], "note": f"音乐平台没有找到；{why}。"}
            raise
        return {"source": "pan", "count": len(pan), "note": note + "网盘文件的标签不可信，下载后需要用户审核标签才会入库。",
                "results": [{"index": i, "candidate_id": r["candidate_id"], "title": r["title"], "artists": [r["artist"]],
                             "folder": r.get("folder", r.get("album", "")), "format": r.get("format", ""),
                             "size_mb": round((r.get("size") or 0) / 1048576, 1), "source": "pan"}
                            for i, r in enumerate(pan, 1)]}

    @mcp.tool()
    @_guard
    def download_music(candidate_ids: List[int], label: str = "") -> Dict[str, Any]:
        """下载用户选定的歌曲（candidate_id 来自 search_music，一次最多 20 首）。返回 task_id；同样的歌正在下载时直接返回已有任务。"""
        ids: List[int] = []
        for v in candidate_ids or []:
            if isinstance(v, bool) or not isinstance(v, int) or v <= 0:
                raise ToolError("candidate_ids 必须是正整数的歌曲 ID")
            if v not in ids:
                ids.append(v)
        if not ids or len(ids) > MAX_IDS:
            raise ToolError(f"candidate_ids 需要 1~{MAX_IDS} 个")
        for j in mp.jobs():
            src = j.get("source") or {}
            if j.get("status") in ACTIVE and src.get("type") == "songs" and set(src.get("ids") or []) == set(ids):
                return {"task_id": j["id"], "status": j["status"], "title": j.get("title", ""), "already_running": True}
        j = mp.download_songs(ids, (label or "").strip()[:60])
        return {"task_id": j["id"], "status": j["status"], "title": j.get("title", ""), "already_running": False}

    @mcp.tool()
    @_guard
    def download_pan_music(candidate_id: str, artist: str, title: str, album: str = "", force: bool = False) -> Dict[str, Any]:
        """下载用户选定的网盘候选（candidate_id 必须来自 search_music 的 source=pan 结果；artist/title 用候选里的，用户改过就用用户的）。
        album 留空即可（候选里的 folder 只是网盘文件夹名，不是专辑名，不要当专辑传）；只有用户明确指定了专辑才传。
        MusicPilot 配置了音乐库（Navidrome）时会自动判重：库里已有就不下载（返回 skipped=true）；用户明确要重新下载才传 force=true。
        没配置音乐库就直接下载。文件先放待审核区，不会直接入库；下载完成后 get_download_task 会显示 needs_review。"""
        if not str(candidate_id or "").startswith("pan:"):
            raise ToolError("candidate_id 必须是 search_music 返回的网盘候选（以 pan: 开头）")
        artist, title = (artist or "").strip(), (title or "").strip()
        if not artist or not title:
            raise ToolError("需要 artist 和 title")
        out = _pan_summary(mp.pan_download(candidate_id, artist[:100], title[:100], (album or "").strip()[:100], bool(force)))
        res = {"task_id": out["task_id"], "status": out["status"], "title": out["title"], "needs_review": out["needs_review"],
               "skipped": out["skipped"]}
        if out["skipped"]:
            res["note"] = "音乐库里已经有这首歌，没有下载。如果用户明确要重新下载，再用 force=true 调用一次。"
        return res

    @mcp.tool()
    @_guard
    def review_pan_download(task_id: str, choice: str) -> Dict[str, Any]:
        """审核一个下载好的网盘文件。choice：use_proposed（清空文件原有标签，只写推荐的，推荐）/ keep_original（保留原标签，仅补缺）/ reject（放弃，删除文件）。
        必须由用户亲自选择，不要替用户决定。成功后文件进入下载目录（由后续整理流程处理）。"""
        if not _is_pan(task_id):
            raise ToolError("task_id 必须是网盘任务（pan-开头）")
        if choice not in ("use_proposed", "keep_original", "reject"):
            raise ToolError("choice 只能是 use_proposed / keep_original / reject")
        return _pan_summary(mp.pan_review(task_id, choice))

    @mcp.tool()
    @_guard
    def get_download_task(task_id: str) -> Dict[str, Any]:
        """查询一个下载任务（平台任务或 pan- 开头的网盘任务）的状态、进度和结果。平台任务逐首给出 success/failed/skipped/library/local 与失败原因分类；
        网盘任务下载完会处于 review 状态，里面带原标签与推荐标签供用户审核。"""
        if _is_pan(task_id):
            t = mp.pan_task(task_id)
            out = _pan_summary(t)
            if out["needs_review"]:
                rv = t.get("review") or {}
                out["review"] = {"original": rv.get("original") or {}, "proposed": rv.get("proposed") or {}}
                out["next_step"] = _REVIEW_NEXT
            return out
        j = mp.job(task_id)
        out = _summary(j)
        out["kind"] = "platform"
        out["items"] = [{"candidate_id": i.get("id"), "title": i.get("name", ""), "artists": i.get("artists") or [],
                         "status": i.get("status", ""), "kind": i.get("kind", ""), "reason": _clean(i.get("reason"))}
                        for i in j.get("items") or []]
        if any(i["kind"] in _SUGGEST_PAN_KINDS for i in out["items"] if i["status"] == "failed"):
            out["suggest_pan"] = True
            out["hint"] = "有歌曲在音乐平台下不了（无版权/需 VIP 等），可以问用户是否改去网盘找：search_music(query, source=\"pan\")"
        return out

    @mcp.tool()
    @_guard
    def list_download_tasks(status: str = "all", limit: int = 10) -> Dict[str, Any]:
        """列出最近的下载任务（新的在前，含平台任务和网盘任务）。status：all / active（排队、进行中或待审核）/ done / failed / cancelled。"""
        if status not in ("all", "active", "done", "failed", "cancelled"):
            raise ToolError("status 只能是 all / active / done / failed / cancelled")
        limit = max(1, min(30, int(limit)))
        tasks = []
        for j in mp.jobs(50):
            t = _summary(j)
            t["kind"] = "platform"
            tasks.append(t)
        try:
            tasks += [_pan_summary(t) for t in mp.pan_tasks(30)]
        except MusicPilotError:
            pass                                  # 网盘这一半出问题不该拖垮整个列表
        tasks.sort(key=lambda t: t.get("created") or "", reverse=True)
        if status == "active":
            tasks = [t for t in tasks if t["status"] in ACTIVE + ("running", "review")]
        elif status != "all":
            tasks = [t for t in tasks if t["status"] == status]
        return {"tasks": tasks[:limit]}

    @mcp.tool()
    @_guard
    def cancel_download_task(task_id: str) -> Dict[str, Any]:
        """取消排队中或进行中的下载任务（只取消任务，不删除已下载的文件）。"""
        if _is_pan(task_id):
            return {"task_id": task_id, "cancelled": False,
                    "note": "网盘任务不能取消；下载好待审核的，用 review_pan_download 选 reject 放弃（会删除文件）"}
        ok = mp.cancel(task_id)
        out: Dict[str, Any] = {"task_id": task_id, "cancelled": ok}
        if not ok:
            out["note"] = "任务已结束或不存在，无法取消"
        return out

    @mcp.tool()
    @_guard
    def search_library(query: str, limit: int = 10) -> Dict[str, Any]:
        """在已入库的音乐库里搜歌，回答「我有没有这首歌」。用的是 MusicPilot 里配置的 Navidrome；MusicPilot 没配置音乐库时会报错说明（歌会直接下载到下载目录）。"""
        query = (query or "").strip()
        if not query:
            raise ToolError("请提供搜索关键词")
        res = mp.library_search(query[:100], max(1, min(30, int(limit))))
        return {"count": len(res), "results": res}

    return mcp


# ---------------------------------------------------------------- 鉴权 / 配置 / 启动
def with_bearer(app, token: str):
    """ASGI 外壳：除 lifespan 外，所有请求必须带 `Authorization: Bearer <token>`（常量时间比较）。"""
    if not token:
        raise ValueError("MUSICPILOT_MCP_TOKEN 不能为空")
    want = f"Bearer {token}".encode()

    async def guarded(scope, receive, send):
        if scope["type"] in ("http", "websocket"):
            got = dict(scope.get("headers") or []).get(b"authorization", b"")
            if not hmac.compare_digest(got, want):
                if scope["type"] == "http":
                    body = b'{"error":"unauthorized"}'
                    await send({"type": "http.response.start", "status": 401, "headers": [
                        (b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()),
                        (b"www-authenticate", b"Bearer")]})
                    await send({"type": "http.response.body", "body": body})
                return
        await app(scope, receive, send)
    return guarded


@dataclass
class Config:
    musicpilot_url: str
    musicpilot_user: str = field(repr=False)
    musicpilot_password: str = field(repr=False)
    token: str = field(repr=False)
    host: str = "0.0.0.0"
    port: int = 8765
    allowed_hosts: List[str] = field(default_factory=list)

    @classmethod
    def from_env(cls) -> "Config":
        e = os.environ
        for k in ("MUSICPILOT_URL", "MUSICPILOT_USER", "MUSICPILOT_PASSWORD", "MUSICPILOT_MCP_TOKEN"):
            if not (e.get(k) or "").strip():
                raise ValueError(f"缺少环境变量 {k}")
        hosts = [h.strip() for h in (e.get("MCP_ALLOWED_HOSTS") or "").split(",") if h.strip()]
        return cls(e["MUSICPILOT_URL"].strip(), e["MUSICPILOT_USER"].strip(), e["MUSICPILOT_PASSWORD"],
                   e["MUSICPILOT_MCP_TOKEN"].strip(),
                   e.get("MCP_HOST") or "0.0.0.0", int(e.get("MCP_PORT") or 8765), hosts)


def build_app(cfg: Config):
    mcp = build_server(MusicPilotClient(cfg.musicpilot_url, cfg.musicpilot_user, cfg.musicpilot_password))
    ts = None
    if cfg.allowed_hosts:      # DNS rebinding 防护：只接受列出的 Host（经 Bearer token 之外的第二道门）
        ts = TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=cfg.allowed_hosts,
                                       allowed_origins=[])
    return with_bearer(mcp.streamable_http_app(transport_security=ts, host=cfg.host), cfg.token)


def main() -> None:
    import uvicorn
    cfg = Config.from_env()
    uvicorn.run(build_app(cfg), host=cfg.host, port=cfg.port, log_level="warning")


if __name__ == "__main__":
    main()
