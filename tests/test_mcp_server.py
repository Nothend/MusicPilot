"""MusicPilot MCP（mcp_server/）：假 MusicPilot + 假 Navidrome（本机回环 HTTP），不访问真实服务。

需要 `mcp` 包，只在 mcp_server/.venv 里装了；主项目的 venv/镜像里没有，缺包时整个文件跳过：
    mcp_server/.venv/bin/python -m pytest tests/test_mcp_server.py
"""
import asyncio
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

pytest.importorskip("mcp")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "mcp_server"))

import server as mcp_srv                                    # noqa: E402
from musicpilot_client import MusicPilotClient, MusicPilotError   # noqa: E402

TOKEN = "t0ken-for-tests"


class Fake:
    """可编程的假 MusicPilot：routes[(method, path)] = (status, body | callable(query, body))。"""

    def __init__(self):
        self.routes, self.calls = {}, []
        self.auth = ("admin", "pw")

    def start(self):
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _do(self, method):
                import base64
                u = urlparse(self.path)
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}") if n else {}
                want = "Basic " + base64.b64encode(":".join(fake.auth).encode()).decode()
                fake.calls.append((method, u.path, parse_qs(u.query), body, self.headers.get("Authorization")))
                if self.headers.get("Authorization") != want:
                    return self._send(401, {"error": "需要登录"})
                r = fake.routes.get((method, u.path))
                if r is None:
                    return self._send(404, {"error": "Not Found"})
                status, payload = r
                if callable(payload):
                    payload = payload(parse_qs(u.query), body)
                self._send(status, payload)

            def _send(self, status, payload):
                raw = json.dumps(payload, ensure_ascii=False).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                self._do("GET")

            def do_POST(self):
                self._do("POST")

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        return self

    def stop(self):
        self.httpd.shutdown(); self.httpd.server_close()


@pytest.fixture
def mp():
    f = Fake().start()
    yield f
    f.stop()


@pytest.fixture
def client(mp):
    return MusicPilotClient(mp.url, "admin", "pw")


def call(server, name, **args):
    """像 MCP 客户端那样调用工具：返回模型读到的文本内容（JSON）；工具报错（isError）时抛异常，带上错误文字。"""
    res = asyncio.run(server.call_tool(name, args))
    text = res.content[0].text
    if res.is_error:
        raise RuntimeError(text)
    return json.loads(text)


def job(**kw):
    d = {"id": "abc1", "title": "七里香", "status": "running", "message": "", "total": 1, "processed": 0,
         "current": "周杰伦 - 七里香", "counts": {"success": 0, "failed": 0, "library": 0, "local": 0, "skipped": 0},
         "fail_kinds": {}, "created": "2026-12-02 10:00:00", "started": "2026-12-02 10:00:01", "finished": None,
         "source": {"type": "songs", "id": None, "name": "七里香", "ids": [29732992]}, "subdir": "",
         "trigger": "manual", "schedule_id": None, "has_detail": False,
         "log": ["已加入队列", "目标目录：/app/downloads/secret/dir"]}
    d.update(kw)
    return d


# ================================================================ 客户端
def test_client_sends_basic_auth_and_parses_search(mp, client):
    mp.routes[("GET", "/api/search")] = (200, {"results": [{"id": 1, "name": "a"}]})
    assert client.search("周杰伦 七里香", 5) == [{"id": 1, "name": "a"}]
    method, path, query, _, auth = mp.calls[0]
    assert query == {"q": ["周杰伦 七里香"], "limit": ["5"]} and auth.startswith("Basic ")


@pytest.mark.parametrize("status,payload,kind", [
    (401, {"error": "尚未登录，请先扫码登录", "need_login": True}, "need_login"),
    (429, {"error": "搜索被限流", "rate_limited": True}, "rate_limited"),
    (409, {"error": "正忙", "busy": True}, "busy"),
    (400, {"error": "请提供搜索关键词 q"}, "bad_request"),
    (404, {"error": "任务不存在"}, "not_found"),
    (502, {"error": "搜索请求失败"}, "upstream"),
    (500, {"error": "服务器错误: boom"}, "server"),
])
def test_client_maps_http_errors_to_kinds(mp, client, status, payload, kind):
    mp.routes[("GET", "/api/search")] = (status, payload)
    with pytest.raises(MusicPilotError) as e:
        client.search("x", 5)
    assert e.value.kind == kind and payload["error"] in str(e.value)


def test_client_wrong_web_password_is_reported_as_auth_not_need_login(mp):
    c = MusicPilotClient(mp.url, "admin", "WRONG")
    mp.routes[("GET", "/api/search")] = (200, {"results": []})
    with pytest.raises(MusicPilotError) as e:
        c.search("x", 5)
    assert e.value.kind == "auth"                       # Web 密码错 ≠ 音乐平台没登录


def test_client_connection_failure_never_leaks_url_or_password():
    c = MusicPilotClient("http://127.0.0.1:1", "admin", "s3cret-pw", timeout=2)
    with pytest.raises(MusicPilotError) as e:
        c.search("x", 5)
    assert e.value.kind == "unreachable"
    assert "s3cret-pw" not in str(e.value) and "127.0.0.1" not in str(e.value)


# ================================================================ 工具
@pytest.fixture
def srv(mp, client):
    return mcp_srv.build_server(client)


def test_server_exposes_exactly_the_business_tools(srv):
    names = {t.name for t in asyncio.run(srv.list_tools())}
    assert names == {"search_music", "download_music", "download_pan_music", "get_download_task", "list_download_tasks",
                     "cancel_download_task", "review_pan_download", "search_library"}


def test_search_music_returns_numbered_candidates_with_candidate_id(mp, srv):
    mp.routes[("GET", "/api/search")] = (200, {"results": [
        {"id": 29732992, "name": "七里香", "artists": ["周杰伦"], "album": "七里香", "duration_s": 299, "fee": 1,
         "vip": True, "alias": []},
        {"id": 186016, "name": "晴天", "artists": ["周杰伦"], "album": "叶惠美", "duration_s": 269, "fee": 8,
         "vip": False, "alias": []}]})
    r = call(srv, "search_music", query="周杰伦 七里香", limit=2)
    assert r["count"] == 2 and r["source"] == "netease"
    first = r["results"][0]
    assert first == {"index": 1, "candidate_id": 29732992, "title": "七里香", "artists": ["周杰伦"],
                     "album": "七里香", "duration_s": 299, "vip_only": True}


def test_search_music_empty_result_says_not_found_on_platform(mp, srv):
    mp.routes[("GET", "/api/search")] = (200, {"results": []})
    r = call(srv, "search_music", query="不存在的歌")
    assert r["count"] == 0 and r["results"] == []


@pytest.mark.parametrize("query", ["", "   "])
def test_search_music_rejects_blank_query_without_calling_upstream(mp, srv, query):
    with pytest.raises(Exception, match="关键词"):
        call(srv, "search_music", query=query)
    assert mp.calls == []


def test_search_music_rate_limited_is_an_error_not_an_empty_list(mp, srv):
    mp.routes[("GET", "/api/search")] = (429, {"error": "搜索被限流", "rate_limited": True})
    with pytest.raises(Exception, match="限流"):
        call(srv, "search_music", query="x")


def test_search_music_need_login_tells_the_user_to_login_in_musicpilot(mp, srv):
    mp.routes[("GET", "/api/search")] = (401, {"error": "尚未登录，请先扫码登录", "need_login": True})
    with pytest.raises(Exception, match="MusicPilot.*登录"):
        call(srv, "search_music", query="x")


def test_download_music_submits_songs_source_and_returns_task_id(mp, srv):
    mp.routes[("GET", "/api/jobs")] = (200, {"jobs": [], "total": 0, "active": False, "latest": None})
    mp.routes[("POST", "/api/download")] = (200, job(status="queued"))
    r = call(srv, "download_music", candidate_ids=[29732992], label="七里香")
    assert r == {"task_id": "abc1", "status": "queued", "title": "七里香", "already_running": False}
    body = [c for c in mp.calls if c[1] == "/api/download"][0][3]
    assert body == {"source": {"type": "songs", "ids": [29732992], "name": "七里香"}, "subdir": ""}


def test_download_music_is_idempotent_for_the_same_active_candidates(mp, srv):
    mp.routes[("GET", "/api/jobs")] = (200, {"jobs": [job(status="running")], "total": 1, "active": True,
                                             "latest": None})
    mp.routes[("POST", "/api/download")] = (200, job(id="NEW"))
    r = call(srv, "download_music", candidate_ids=[29732992])
    assert r["task_id"] == "abc1" and r["already_running"] is True
    assert not [c for c in mp.calls if c[1] == "/api/download"]


def test_download_music_finished_job_does_not_block_a_new_download(mp, srv):
    mp.routes[("GET", "/api/jobs")] = (200, {"jobs": [job(status="done")], "total": 1, "active": False,
                                             "latest": None})
    mp.routes[("POST", "/api/download")] = (200, job(id="NEW", status="queued"))
    assert call(srv, "download_music", candidate_ids=[29732992])["task_id"] == "NEW"


@pytest.mark.parametrize("ids", [[], [0], [-5], list(range(1, 22))])
def test_download_music_validates_ids_before_calling_upstream(mp, srv, ids):
    with pytest.raises(Exception):
        call(srv, "download_music", candidate_ids=ids)
    assert mp.calls == []


def test_get_download_task_summarizes_without_paths_or_logs(mp, srv):
    items = [{"id": 29732992, "name": "七里香", "artists": ["周杰伦"], "album": "七里香", "status": "success",
              "kind": "", "reason": ""},
             {"id": 5, "name": "某曲", "artists": ["某人"], "album": "", "status": "failed",
              "kind": "vip_only", "reason": "VIP 专享"}]
    mp.routes[("GET", "/api/job")] = (200, job(status="done", total=2, processed=2, finished="2026-12-02 10:01:00",
                                               counts={"success": 1, "failed": 1, "library": 0, "local": 0, "skipped": 0},
                                               fail_kinds={"vip_only": 1}, items=items, message="完成"))
    r = call(srv, "get_download_task", task_id="abc1")
    assert r["task_id"] == "abc1" and r["status"] == "done" and r["finished"] is True
    assert r["counts"]["success"] == 1 and r["fail_kinds"] == {"vip_only": 1}
    assert r["items"][1] == {"candidate_id": 5, "title": "某曲", "artists": ["某人"], "status": "failed",
                             "kind": "vip_only", "reason": "VIP 专享"}
    text = json.dumps(r, ensure_ascii=False)
    assert "/app/downloads" not in text and "secret" not in text and "log" not in r and "subdir" not in r


def test_get_download_task_unknown_id(mp, srv):
    mp.routes[("GET", "/api/job")] = (404, {"error": "任务不存在"})
    with pytest.raises(Exception, match="不存在"):
        call(srv, "get_download_task", task_id="nope")


def test_get_download_task_passes_id_as_query_not_path(mp, srv):
    mp.routes[("GET", "/api/job")] = (200, job())
    call(srv, "get_download_task", task_id="a/../b c")
    assert mp.calls[0][1] == "/api/job" and mp.calls[0][2] == {"id": ["a/../b c"]}


def test_list_download_tasks_filters_by_status_and_limits(mp, srv):
    jobs = [job(id="1", status="running"), job(id="2", status="done"), job(id="3", status="failed"),
            job(id="4", status="queued")]
    mp.routes[("GET", "/api/jobs")] = (200, {"jobs": jobs, "total": 4, "active": True, "latest": None})
    active = call(srv, "list_download_tasks", status="active")
    assert [t["task_id"] for t in active["tasks"]] == ["1", "4"]
    assert [t["task_id"] for t in call(srv, "list_download_tasks", status="failed")["tasks"]] == ["3"]
    assert len(call(srv, "list_download_tasks", limit=2)["tasks"]) == 2
    assert all("items" not in t and "log" not in t for t in active["tasks"])


def test_cancel_download_task(mp, srv):
    mp.routes[("POST", "/api/job/cancel")] = (200, {"ok": True})
    assert call(srv, "cancel_download_task", task_id="abc1") == {"task_id": "abc1", "cancelled": True}
    assert mp.calls[0][3] == {"id": "abc1"}
    mp.routes[("POST", "/api/job/cancel")] = (200, {"ok": False})
    r = call(srv, "cancel_download_task", task_id="abc1")
    assert r["cancelled"] is False and "已结束" in r["note"]


# ================================================================ 音乐库检索（走 MusicPilot 已配置的 Navidrome）
LIB = {"results": [{"title": "七里香", "artist": "周杰伦", "album": "七里香", "year": 2004, "format": "flac"}]}


def test_search_library_asks_musicpilot_which_uses_its_own_configured_navidrome(mp, srv):
    mp.routes[("GET", "/api/library/search")] = (200, LIB)
    r = call(srv, "search_library", query="七里香", limit=5)
    assert r == {"count": 1, "results": LIB["results"]}
    assert mp.calls[0][1] == "/api/library/search" and mp.calls[0][2] == {"q": ["七里香"], "limit": ["5"]}


def test_search_library_not_configured_in_musicpilot_is_a_clear_error_that_says_downloads_go_to_the_folder(mp, srv):
    mp.routes[("GET", "/api/library/search")] = (400, {"error": "MusicPilot 没有配置音乐库（Navidrome），无法检索；下载的歌会直接保存到下载目录"})
    with pytest.raises(Exception, match="没有配置音乐库"):
        call(srv, "search_library", query="x")


def test_search_library_navidrome_failure_is_an_error_not_an_empty_list(mp, srv):
    mp.routes[("GET", "/api/library/search")] = (502, {"error": "Navidrome 返回错误：Wrong username or password"})
    with pytest.raises(Exception, match="Navidrome"):
        call(srv, "search_library", query="x")


def test_search_library_rejects_a_blank_query_without_calling_upstream(mp, srv):
    with pytest.raises(Exception, match="关键词"):
        call(srv, "search_library", query="  ")
    assert mp.calls == []


def test_download_pan_music_reports_when_the_library_already_has_the_song_and_force_overrides(mp, srv):
    mp.routes[("POST", "/api/pan/download")] = (200, pan_task(state="done", skipped=True, message="音乐库里已有这首歌，没有下载（要重新下载请用 force）"))
    r = call(srv, "download_pan_music", candidate_id=PAN_CID, artist="周杰伦", title="七里香")
    assert r["skipped"] is True and r["status"] == "done" and "force" in r["note"] and "force" not in mp.calls[0][3]
    mp.calls.clear()
    mp.routes[("POST", "/api/pan/download")] = (200, pan_task())
    r2 = call(srv, "download_pan_music", candidate_id=PAN_CID, artist="周杰伦", title="七里香", force=True)
    assert r2["skipped"] is False and mp.calls[0][3]["force"] is True


# ================================================================ 鉴权 / 配置
def _asgi_status(app, headers):
    from starlette.testclient import TestClient
    return TestClient(app).get("/mcp", headers=headers).status_code


def test_bearer_guard_rejects_missing_or_wrong_token_and_lets_the_right_one_through():
    from starlette.applications import Starlette
    from starlette.responses import PlainTextResponse
    from starlette.routing import Route
    inner = Starlette(routes=[Route("/mcp", lambda r: PlainTextResponse("ok"))])
    app = mcp_srv.with_bearer(inner, TOKEN)
    assert _asgi_status(app, {}) == 401
    assert _asgi_status(app, {"Authorization": "Bearer nope"}) == 401
    assert _asgi_status(app, {"Authorization": TOKEN}) == 401               # 缺 Bearer 前缀
    assert _asgi_status(app, {"Authorization": f"Bearer {TOKEN}"}) == 200


def test_bearer_guard_refuses_to_start_without_a_token():
    with pytest.raises(ValueError):
        mcp_srv.with_bearer(object(), "")


def test_config_from_env_requires_core_settings_and_never_reprs_secrets(monkeypatch):
    for k in ("MUSICPILOT_URL", "MUSICPILOT_USER", "MUSICPILOT_PASSWORD", "MUSICPILOT_MCP_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    with pytest.raises(ValueError, match="MUSICPILOT_URL"):
        mcp_srv.Config.from_env()
    monkeypatch.setenv("MUSICPILOT_URL", "http://x:5119")
    monkeypatch.setenv("MUSICPILOT_USER", "admin")
    monkeypatch.setenv("MUSICPILOT_PASSWORD", "pw-secret")
    monkeypatch.setenv("MUSICPILOT_MCP_TOKEN", "tok-secret")
    c = mcp_srv.Config.from_env()
    assert not hasattr(c, "navidrome_url")                         # 音乐库检索走 MusicPilot 已配置的 Navidrome，MCP 不另存一份凭据
    assert "pw-secret" not in repr(c) and "tok-secret" not in repr(c)


# ================================================================ 补漏（变异检查发现的）
def test_download_music_a_different_active_song_does_not_count_as_the_same_task(mp, srv):
    mp.routes[("GET", "/api/jobs")] = (200, {"jobs": [job(status="running")], "total": 1, "active": True,
                                             "latest": None})            # 正在下 29732992
    mp.routes[("POST", "/api/download")] = (200, job(id="NEW", status="queued"))
    r = call(srv, "download_music", candidate_ids=[186016])              # 要下另一首
    assert r["task_id"] == "NEW" and r["already_running"] is False


def test_download_music_same_ids_in_another_order_is_still_the_same_task(mp, srv):
    j = job(status="running", source={"type": "songs", "id": None, "name": "", "ids": [1, 2]})
    mp.routes[("GET", "/api/jobs")] = (200, {"jobs": [j], "total": 1, "active": True, "latest": None})
    assert call(srv, "download_music", candidate_ids=[2, 1])["already_running"] is True


def test_download_music_ignores_active_jobs_of_other_source_types(mp, srv):
    j = job(status="running", source={"type": "daily", "id": None, "name": ""})
    mp.routes[("GET", "/api/jobs")] = (200, {"jobs": [j], "total": 1, "active": True, "latest": None})
    mp.routes[("POST", "/api/download")] = (200, job(id="NEW", status="queued"))
    assert call(srv, "download_music", candidate_ids=[1])["task_id"] == "NEW"


@pytest.mark.parametrize("ids", [[True], ["5"], [1.5], [None]])
def test_download_music_only_accepts_real_positive_ints(mp, srv, ids):
    with pytest.raises(Exception):
        call(srv, "download_music", candidate_ids=ids)
    assert not [c for c in mp.calls if c[1] == "/api/download"]


def test_server_paths_are_scrubbed_from_message_current_and_reasons(mp, srv):
    items = [{"id": 1, "name": "x", "artists": [], "album": "", "status": "failed", "kind": "download",
              "reason": "写入 /app/downloads/周杰伦/七里香.flac 失败"}]
    mp.routes[("GET", "/api/job")] = (200, job(status="failed", message="下载目录不可用: /volume1/music/inbox",
                                               current="/app/downloads/a.part", items=items))
    r = call(srv, "get_download_task", task_id="abc1")
    text = json.dumps(r, ensure_ascii=False)
    for leak in ("/app/downloads", "/volume1", "inbox", "七里香.flac"):
        assert leak not in text
    assert "下载目录不可用" in r["message"] and "失败" in r["items"][0]["reason"]      # 其余文字保留


# ================================================================ 网盘回退（2b）
PAN_CID = "pan:" + "5LiN6YCP5piO"                                       # 不透明，MCP 不解析
PAN_RESULT = {"candidate_id": PAN_CID, "artist": "周杰伦", "title": "七里香", "folder": "周杰伦 - 七里香", "format": "flac",
              "size": 31457280, "file_name": "周杰伦 - 七里香.flac"}


def pan_task(**kw):
    d = {"task_id": "pan-1", "state": "downloading", "artist": "周杰伦", "title": "七里香", "album": "七里香",
         "message": "", "final_name": "", "created_at": "2026-12-02 11:00:00", "updated_at": "2026-12-02 11:00:00"}
    d.update(kw)
    return d


def pan_calls(mp):
    return [c for c in mp.calls if c[1].startswith("/api/pan/")]


def test_search_auto_falls_back_to_pan_only_when_the_platform_has_nothing(mp, srv):
    mp.routes[("GET", "/api/search")] = (200, {"results": []})
    mp.routes[("GET", "/api/pan/search")] = (200, {"results": [PAN_RESULT]})
    r = call(srv, "search_music", query="周杰伦 七里香")
    assert r["source"] == "pan" and r["count"] == 1
    assert r["results"][0] == {"index": 1, "candidate_id": PAN_CID, "title": "七里香", "artists": ["周杰伦"],
                               "folder": "周杰伦 - 七里香", "format": "flac", "size_mb": 30.0, "source": "pan"}
    assert "album" not in r["results"][0]                                # 文件夹名不是专辑名，不能让 Agent 当专辑传下去
    assert "平台" in r["note"] and "审核" in r["note"]
    assert "/音乐" not in json.dumps(r, ensure_ascii=False)


def test_search_auto_does_not_touch_pan_when_the_platform_has_results(mp, srv):
    mp.routes[("GET", "/api/search")] = (200, {"results": [{"id": 1, "name": "a", "artists": ["b"], "album": "", "vip": False}]})
    r = call(srv, "search_music", query="x")
    assert r["source"] == "netease" and pan_calls(mp) == []


def test_search_auto_does_not_go_to_pan_when_the_platform_is_merely_rate_limited(mp, srv):
    mp.routes[("GET", "/api/search")] = (429, {"error": "搜索被限流", "rate_limited": True})
    with pytest.raises(Exception, match="限流"):
        call(srv, "search_music", query="x")
    assert pan_calls(mp) == []                                         # 临时错误不去网盘凑数


def test_search_auto_with_the_pan_channel_disabled_is_an_empty_result_with_a_note_not_an_error(mp, srv):
    mp.routes[("GET", "/api/search")] = (200, {"results": []})
    mp.routes[("GET", "/api/pan/search")] = (400, {"error": "网盘渠道未启用：请先在设置里启用"})
    r = call(srv, "search_music", query="x")
    assert r["count"] == 0 and "网盘" in r["note"]


def test_search_source_pan_and_platform_are_explicit(mp, srv):
    mp.routes[("GET", "/api/search")] = (200, {"results": []})
    mp.routes[("GET", "/api/pan/search")] = (200, {"results": [PAN_RESULT]})
    assert call(srv, "search_music", query="x", source="pan")["source"] == "pan"
    assert not [c for c in mp.calls if c[1] == "/api/search"]
    mp.calls.clear()
    r = call(srv, "search_music", query="x", source="platform")
    assert r["count"] == 0 and pan_calls(mp) == []
    with pytest.raises(Exception, match="source"):
        call(srv, "search_music", query="x", source="bilibili")


def test_search_pan_upstream_failure_is_an_error(mp, srv):
    mp.routes[("GET", "/api/pan/search")] = (502, {"error": "没有可用的搜索索引"})
    with pytest.raises(Exception, match="索引"):
        call(srv, "search_music", query="x", source="pan")


def test_download_pan_music_submits_the_chosen_candidate(mp, srv):
    mp.routes[("POST", "/api/pan/download")] = (200, pan_task())
    r = call(srv, "download_pan_music", candidate_id=PAN_CID, artist="周杰伦", title="七里香", album="七里香")
    assert r["task_id"] == "pan-1" and r["status"] == "running" and r["needs_review"] is False
    assert mp.calls[0][3] == {"candidate_id": PAN_CID, "artist": "周杰伦", "title": "七里香", "album": "七里香"}


@pytest.mark.parametrize("args", [dict(candidate_id="12345", artist="a", title="b"),
                                  dict(candidate_id="", artist="a", title="b"),
                                  dict(candidate_id="pan:x", artist=" ", title="b"),
                                  dict(candidate_id="pan:x", artist="a", title="")])
def test_download_pan_music_validates_before_calling_upstream(mp, srv, args):
    with pytest.raises(Exception):
        call(srv, "download_pan_music", **args)
    assert mp.calls == []


def test_get_download_task_for_a_pan_task_shows_the_review_material_and_the_next_step(mp, srv):
    review = {"held_name": "周杰伦 - 七里香.flac",
              "original": {"tags": [["comment", "加微信 abc123 领福利"], ["artist", "周杰伦"]], "length": 299.0,
                           "pictures": [{"mime": "image/jpeg", "size": 1000}]},
              "proposed": {"artist": "周杰伦", "artists": ["周杰伦"], "title": "七里香", "album": "七里香", "date": "2004-08-03",
                           "has_lyric": True, "has_cover": True, "recording_mbid": ""}}
    mp.routes[("GET", "/api/pan/task")] = (200, pan_task(state="review", review=review, message="已下载，等待审核元数据"))
    r = call(srv, "get_download_task", task_id="pan-1")
    assert r["kind"] == "pan" and r["status"] == "review" and r["needs_review"] is True and r["finished"] is False
    assert r["review"]["original"]["tags"][0] == ["comment", "加微信 abc123 领福利"]       # 原标签原样给用户看（广告在这里被识别）
    assert r["review"]["proposed"]["title"] == "七里香"
    assert "review_pan_download" in r["next_step"]
    assert mp.calls[0][1] == "/api/pan/task" and mp.calls[0][2] == {"id": ["pan-1"]}


def test_platform_failures_that_a_cloud_copy_could_fix_suggest_the_pan_channel(mp, srv):
    items = [{"id": 5, "name": "某曲", "artists": ["某人"], "album": "", "status": "failed", "kind": "no_copyright", "reason": "无版权"}]
    mp.routes[("GET", "/api/job")] = (200, job(status="done", items=items, fail_kinds={"no_copyright": 1}))
    r = call(srv, "get_download_task", task_id="abc1")
    assert r["suggest_pan"] is True and "source" in r["hint"]
    mp.routes[("GET", "/api/job")] = (200, job(status="done", items=[], fail_kinds={"download": 1}))
    assert "suggest_pan" not in call(srv, "get_download_task", task_id="abc1")


def test_review_pan_download_passes_the_users_choice_through(mp, srv):
    mp.routes[("POST", "/api/pan/review")] = (200, pan_task(state="done", final_name="周杰伦 - 七里香.flac", message="已入下载目录"))
    r = call(srv, "review_pan_download", task_id="pan-1", choice="use_proposed")
    assert r["status"] == "done" and r["finished"] is True
    assert mp.calls[0][3] == {"id": "pan-1", "choice": "use_proposed"}


@pytest.mark.parametrize("args", [dict(task_id="pan-1", choice="delete"), dict(task_id="pan-1", choice=""),
                                  dict(task_id="abc1", choice="reject"), dict(task_id="", choice="reject")])
def test_review_pan_download_validates_before_calling_upstream(mp, srv, args):
    with pytest.raises(Exception):
        call(srv, "review_pan_download", **args)
    assert mp.calls == []


def test_review_pan_download_conflict_is_reported(mp, srv):
    mp.routes[("POST", "/api/pan/review")] = (400, {"error": "下载目录里已有同名文件，未覆盖：x.flac"})
    with pytest.raises(Exception, match="同名"):
        call(srv, "review_pan_download", task_id="pan-1", choice="keep_original")


def test_cancel_for_a_pan_task_explains_how_to_abandon_it_without_calling_upstream(mp, srv):
    r = call(srv, "cancel_download_task", task_id="pan-1")
    assert r["cancelled"] is False and "reject" in r["note"] and mp.calls == []


def test_list_download_tasks_merges_pan_tasks_newest_first_with_mapped_status(mp, srv):
    mp.routes[("GET", "/api/jobs")] = (200, {"jobs": [job(id="1", status="done", created="2026-12-02 10:00:00")], "total": 1,
                                             "active": False, "latest": None})
    mp.routes[("GET", "/api/pan/tasks")] = (200, {"tasks": [pan_task(task_id="pan-2", state="review", created_at="2026-12-02 11:00:00"),
                                                            pan_task(task_id="pan-1", state="rejected", created_at="2026-12-02 09:00:00")]})
    r = call(srv, "list_download_tasks")
    assert [(t["task_id"], t["status"], t["kind"]) for t in r["tasks"]] == [
        ("pan-2", "review", "pan"), ("1", "done", "platform"), ("pan-1", "cancelled", "pan")]
    assert [t["task_id"] for t in call(srv, "list_download_tasks", status="active")["tasks"]] == ["pan-2"]   # 待审核算「还没完」


def test_list_download_tasks_survives_the_pan_endpoint_failing(mp, srv):
    mp.routes[("GET", "/api/jobs")] = (200, {"jobs": [job(id="1", status="done")], "total": 1, "active": False, "latest": None})
    mp.routes[("GET", "/api/pan/tasks")] = (500, {"error": "boom"})
    assert [t["task_id"] for t in call(srv, "list_download_tasks")["tasks"]] == ["1"]


def test_search_auto_pan_failure_is_reported_in_the_note_not_as_an_error(mp, srv):
    mp.routes[("GET", "/api/search")] = (200, {"results": []})
    mp.routes[("GET", "/api/pan/search")] = (502, {"error": "没有可用的搜索索引"})
    r = call(srv, "search_music", query="x")
    assert r["count"] == 0 and "没成功" in r["note"] and "索引" in r["note"]


def test_pan_search_gets_a_longer_timeout_than_the_other_calls():
    class S:
        def __init__(self):
            self.timeouts = []

        def request(self, method, url, params=None, json=None, auth=None, timeout=None):
            self.timeouts.append((url.rsplit("/api/", 1)[1], timeout))

            class R:
                status_code = 200

                @staticmethod
                def json():
                    return {"results": [], "jobs": [], "tasks": []}
            return R()
    s = S()
    c = MusicPilotClient("http://x", "u", "p", timeout=60, session=s)
    c.search("a", 5); c.pan_search("a", 5); c.pan_tasks(5); c.jobs(5)
    assert dict(s.timeouts) == {"search": 60, "pan/search": 170.0, "pan/tasks": 60, "jobs": 60}


def test_pan_search_still_works_against_an_older_musicpilot_that_calls_the_folder_album(mp, srv):
    old = dict(PAN_RESULT); old["album"] = old.pop("folder")
    mp.routes[("GET", "/api/pan/search")] = (200, {"results": [old]})
    r = call(srv, "search_music", query="x", source="pan")
    assert r["results"][0]["folder"] == "周杰伦 - 七里香" and "album" not in r["results"][0]
