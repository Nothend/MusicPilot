"""MusicPilot HTTP API 的薄客户端（只用到 MCP 需要的 5 个接口）。

错误统一成 MusicPilotError(kind, message)：kind 让上层区分「音乐平台没登录 / 被限流 / 正忙 / 参数错 / 找不到 / 上游错 /
Web 密码错 / 连不上」。错误信息里绝不带地址、用户名、密码。
"""
from typing import Any, Dict, List, Optional

import requests

PAN_SEARCH_TIMEOUT = 170.0

_HINT = {
    "need_login": "MusicPilot 尚未登录音乐平台，请到 MusicPilot 页面扫码登录后再试",
    "auth": "MusicPilot 页面认证失败（用户名或密码不对），请检查 MCP 的配置",
    "rate_limited": "音乐平台搜索被限流，请稍等几分钟再试（这不代表没有这首歌）",
    "busy": "MusicPilot 正忙（有任务在运行），请稍后再试",
    "bad_request": "请求参数有误",
    "not_found": "未找到",
    "upstream": "音乐平台接口出错",
    "server": "MusicPilot 内部错误",
    "unreachable": "无法连接 MusicPilot，请确认它在运行",
    "protocol": "MusicPilot 返回了无法识别的内容",
}


class MusicPilotError(Exception):
    def __init__(self, kind: str, detail: str = ""):
        self.kind, self.detail = kind, detail
        msg = _HINT.get(kind, "MusicPilot 请求失败")
        super().__init__(f"{msg}：{detail}" if detail else msg)


class MusicPilotClient:
    def __init__(self, base_url: str, user: str, password: str, timeout: float = 60.0,
                 session: Optional[requests.Session] = None):
        self._base = base_url.rstrip("/")
        self._auth = (user, password)
        self._timeout = timeout
        self._s = session or requests.Session()

    # ---- 通用
    def _request(self, method: str, path: str, *, params: Optional[dict] = None, body: Optional[dict] = None,
                 timeout: Optional[float] = None) -> Any:
        try:
            r = self._s.request(method, self._base + path, params=params, json=body, auth=self._auth,
                                timeout=timeout or self._timeout)
        except requests.RequestException:
            raise MusicPilotError("unreachable") from None          # 不带原异常：里面有地址
        try:
            data = r.json()
        except ValueError:
            data = None
        err = (data.get("error") if isinstance(data, dict) else None) or ""
        s = r.status_code
        if s == 200:
            if data is None:
                raise MusicPilotError("protocol")
            return data
        if s == 401:
            raise MusicPilotError("need_login" if isinstance(data, dict) and data.get("need_login") else "auth", err if data else "")
        kind = {429: "rate_limited", 409: "busy", 400: "bad_request", 404: "not_found", 502: "upstream"}.get(s)
        raise MusicPilotError(kind or ("server" if s >= 500 else "bad_request"), err)

    # ---- 业务
    def search(self, query: str, limit: int) -> List[Dict[str, Any]]:
        return self._request("GET", "/api/search", params={"q": query, "limit": limit}).get("results") or []

    def download_songs(self, ids: List[int], name: str = "") -> Dict[str, Any]:
        return self._request("POST", "/api/download",
                             body={"source": {"type": "songs", "ids": ids, "name": name}, "subdir": ""})

    def job(self, job_id: str) -> Dict[str, Any]:
        return self._request("GET", "/api/job", params={"id": job_id})

    def jobs(self, limit: int = 50) -> List[Dict[str, Any]]:
        return self._request("GET", "/api/jobs", params={"limit": limit}).get("jobs") or []

    def cancel(self, job_id: str) -> bool:
        return bool(self._request("POST", "/api/job/cancel", body={"id": job_id}).get("ok"))

    # ---- 网盘（手动点播，MusicPilot 的 /api/pan/*）
    def pan_search(self, query: str, limit: int) -> List[Dict[str, Any]]:
        # 真机上网盘（OpenList）对「没有结果」的查询要 ~70 秒，所以单独放宽超时
        return self._request("GET", "/api/pan/search", params={"q": query, "limit": limit}, timeout=PAN_SEARCH_TIMEOUT).get("results") or []

    def pan_download(self, candidate_id: str, artist: str, title: str, album: str = "", force: bool = False) -> Dict[str, Any]:
        body = {"candidate_id": candidate_id, "artist": artist, "title": title, "album": album}
        if force:
            body["force"] = True
        return self._request("POST", "/api/pan/download", body=body)

    def pan_task(self, task_id: str) -> Dict[str, Any]:
        return self._request("GET", "/api/pan/task", params={"id": task_id})

    def pan_tasks(self, limit: int = 30) -> List[Dict[str, Any]]:
        return self._request("GET", "/api/pan/tasks", params={"limit": limit}).get("tasks") or []

    def pan_review(self, task_id: str, choice: str) -> Dict[str, Any]:
        return self._request("POST", "/api/pan/review", body={"id": task_id, "choice": choice})

    # ---- 音乐库（MusicPilot 里配置的 Navidrome）
    def library_search(self, query: str, limit: int) -> List[Dict[str, Any]]:
        return self._request("GET", "/api/library/search", params={"q": query, "limit": limit}).get("results") or []
