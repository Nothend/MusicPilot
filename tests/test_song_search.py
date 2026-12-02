"""单曲搜索 + 单曲下载来源（给 MCP 用的增量接口）。

覆盖：`songs` 来源的校验 / 取歌曲 / 标签；`GET /api/search` 的登录、参数、限流、字段；
`POST /api/download` 提交 songs 来源。全部使用假数据，不访问真实服务。
"""
import threading

import pytest
import requests

import platform_search
import web_common
import web_server
from http_client import APIException
from platform_search import Candidate


# ---------------------------------------------------------------- 来源校验
def test_songs_source_is_normalized_to_unique_int_ids():
    s = web_common.normalize_source({"type": "songs", "ids": [186016, "29732992", 186016], "name": " 七里香 "})
    assert s == {"type": "songs", "id": None, "name": "七里香", "ids": [186016, 29732992]}


@pytest.mark.parametrize("ids", [None, [], "186016", [0], [-1], [True], ["abc"], [1.5], [None], list(range(1, 22))])
def test_songs_source_rejects_bad_ids(ids):
    with pytest.raises(ValueError):
        web_common.normalize_source({"type": "songs", "ids": ids})


def test_songs_source_label():
    assert web_common.source_label({"type": "songs", "ids": [1, 2], "name": ""}) == "单曲 2 首"
    assert web_common.source_label({"type": "songs", "ids": [1], "name": "七里香"}) == "七里香"


# ---------------------------------------------------------------- 取歌曲
class FakeApi:
    def __init__(self, songs):
        self.songs, self.calls = songs, []

    def get_song_detail(self, song_id, cookies=None):
        self.calls.append(song_id)
        return {"code": 200, "songs": [self.songs[song_id]] if song_id in self.songs else []}


def _song(i, name, artists, album="专辑", pic="http://p/x.jpg"):
    return {"id": i, "name": name, "ar": [{"name": a} for a in artists], "al": {"name": album, "picUrl": pic}}


def test_fetch_tracks_songs_keeps_order_and_matches_playlist_track_shape():
    api = FakeApi({1: _song(1, "七里香", ["周杰伦"], "七里香"), 2: _song(2, "晴天", ["周杰伦"], "叶惠美")})
    wn = type("W", (), {"api": api, "cookies": {"k": "v"}})()
    r = web_common.fetch_tracks(wn, {"type": "songs", "ids": [2, 1], "name": ""}, None)
    assert api.calls == [2, 1]
    assert r["missing"] is False
    assert r["tracks"] == [
        {"id": 2, "name": "晴天", "artists": ["周杰伦"], "album": "叶惠美", "picUrl": "http://p/x.jpg"},
        {"id": 1, "name": "七里香", "artists": ["周杰伦"], "album": "七里香", "picUrl": "http://p/x.jpg"}]


def test_fetch_tracks_songs_skips_ids_the_platform_does_not_know_and_tolerates_missing_fields():
    api = FakeApi({1: {"id": 1, "name": "无专辑"}})          # 缺 ar / al
    wn = type("W", (), {"api": api, "cookies": {}})()
    r = web_common.fetch_tracks(wn, {"type": "songs", "ids": [9, 1], "name": ""}, None)
    assert [t["id"] for t in r["tracks"]] == [1]
    assert r["tracks"][0]["artists"] == [] and r["tracks"][0]["album"] == ""


# ---------------------------------------------------------------- HTTP
@pytest.fixture
def srv(tmp_path, monkeypatch):
    monkeypatch.delenv("WEB_PASSWORD", raising=False)
    (tmp_path / "dl").mkdir()
    app = web_server.App(tmp_path / "data", tmp_path / "dl")
    server = web_server.serve("127.0.0.1", 0, app)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"

    class S:
        pass
    s = S()
    s.app, s.base = app, base
    s.get = lambda p, **kw: requests.get(base + p, timeout=10, **kw)
    s.post = lambda p, body=None: requests.post(base + p, json=body or {}, timeout=10)

    def login():
        def f(state):
            state["account"] = {"cookies": {"MUSIC_U": "x"}, "uid": 1}
        app.store.update(f)
    s.login = login
    yield s
    server.shutdown(); server.server_close()


def _cands():
    return [Candidate(id=186016, name="晴天", artists=["周杰伦"], album="叶惠美", duration_s=269, fee=8, alias=[], rank=0),
            Candidate(id=29732992, name="七里香", artists=["周杰伦"], album="七里香", duration_s=299, fee=1, alias=["Qi Li Xiang"], rank=1)]


def test_search_requires_login(srv):
    r = srv.get("/api/search?q=七里香")
    assert r.status_code == 401 and r.json()["need_login"] is True


def test_search_requires_a_keyword(srv):
    srv.login()
    for url in ("/api/search", "/api/search?q=", "/api/search?q=%20%20"):
        assert srv.get(url).status_code == 400


def test_search_returns_candidates_without_leaking_cookies(srv, monkeypatch):
    srv.login()
    seen = {}

    def fake(cookies, keyword, limit=20, **kw):
        seen.update(cookies=cookies, keyword=keyword, limit=limit)
        return _cands()
    monkeypatch.setattr(web_server.platform_search, "search_songs", fake)
    r = srv.get("/api/search?q=周杰伦 七里香&limit=5")
    assert r.status_code == 200
    assert seen == {"cookies": {"MUSIC_U": "x"}, "keyword": "周杰伦 七里香", "limit": 5}
    body = r.json()
    assert body["results"][1] == {"id": 29732992, "name": "七里香", "artists": ["周杰伦"], "album": "七里香",
                                  "duration_s": 299, "fee": 1, "vip": True, "alias": ["Qi Li Xiang"]}
    assert body["results"][0]["vip"] is False
    assert "MUSIC_U" not in r.text


@pytest.mark.parametrize("given,expected", [("0", 1), ("-3", 1), ("999", 20), ("abc", 10), ("", 10)])
def test_search_limit_is_clamped(srv, monkeypatch, given, expected):
    srv.login()
    seen = {}
    monkeypatch.setattr(web_server.platform_search, "search_songs",
                        lambda cookies, keyword, limit=20, **kw: seen.setdefault("limit", limit) and [])
    assert srv.get(f"/api/search?q=a&limit={given}").status_code == 200
    assert seen["limit"] == expected


def test_search_rate_limit_is_429_not_an_empty_result(srv, monkeypatch):
    srv.login()

    def boom(*a, **k):
        raise platform_search.SearchRateLimited("搜索被限流")
    monkeypatch.setattr(web_server.platform_search, "search_songs", boom)
    r = srv.get("/api/search?q=a")
    assert r.status_code == 429 and "限流" in r.json()["error"] and r.json().get("rate_limited") is True


def test_search_upstream_error_is_502(srv, monkeypatch):
    srv.login()

    def boom(*a, **k):
        raise APIException("搜索请求失败: ConnectionError")
    monkeypatch.setattr(web_server.platform_search, "search_songs", boom)
    assert srv.get("/api/search?q=a").status_code == 502


def test_download_songs_source_is_queued_with_normalized_source(srv):
    srv.login()
    r = srv.post("/api/download", {"source": {"type": "songs", "ids": [29732992], "name": "七里香"}, "subdir": ""})
    assert r.status_code == 200
    job = r.json()
    assert job["status"] == "queued" and job["title"] == "七里香"
    assert job["source"]["type"] == "songs" and job["source"]["ids"] == [29732992]
    again = srv.get(f"/api/job?id={job['id']}").json()
    assert again["source"]["ids"] == [29732992]


def test_download_songs_source_with_bad_ids_is_400(srv):
    srv.login()
    assert srv.post("/api/download", {"source": {"type": "songs", "ids": []}}).status_code == 400
