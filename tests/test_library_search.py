"""音乐库检索 /api/library/search 与手动网盘下载前的库去重：都用 MusicPilot 页面里已配置的 Navidrome（假 Navidrome，本机回环）。"""
import hashlib
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import pytest
import requests

import pan_manual
import web_common
import web_server
from library import NavidromeChecker
from test_pan_manual import SONG, adapter_with, cid, files, manager  # noqa: F401  (files 是 fixture)
from web_store import WebStore

SONGS = [{"id": "s1", "title": "七里香", "artist": "周杰伦", "album": "七里香", "year": 2004, "suffix": "flac",
          "path": "/music/secret/周杰伦/七里香/七里香.flac", "bitRate": 900},
         {"id": "s2", "title": "七里香", "artist": "某翻唱", "album": "翻唱集", "suffix": "mp3", "path": "/music/x.mp3"}]


@pytest.fixture
def nd():
    seen = []

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            u = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            seen.append((u.path, q))
            ok = q.get("t") == hashlib.md5(("ndpw" + q.get("s", "")).encode()).hexdigest()
            if not ok:
                body = {"subsonic-response": {"status": "failed", "error": {"code": 40, "message": "Wrong username or password"}}}
            elif u.path in ("/rest/search3", "/rest/search2"):
                key = "searchResult3" if u.path.endswith("3") else "searchResult2"
                body = {"subsonic-response": {"status": "ok", key: {"song": SONGS}}}
            else:
                body = {"subsonic-response": {"status": "failed", "error": {"message": "x"}}}
            raw = json.dumps(body, ensure_ascii=False).encode()
            self.send_response(200); self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw))); self.end_headers(); self.wfile.write(raw)

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}", seen
    httpd.shutdown(); httpd.server_close()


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
    s.app = app
    s.get = lambda p: requests.get(base + p, timeout=10)

    def configure(host, pw="ndpw", ltype="navidrome"):
        def f(st):
            lib = web_common.default_library()
            lib["type"] = ltype
            lib["navidrome"] = {"host": host, "user": "u", "password": pw}
            st["settings"]["library"] = lib
            st["settings"]["use_library"] = True
        app.store.update(f)
    s.configure = configure
    yield s
    server.shutdown(); server.server_close()


# ---------------------------------------------------------------- /api/library/search
def test_library_search_not_configured_says_so_and_nothing_else(srv):
    r = srv.get("/api/library/search?q=七里香")
    assert r.status_code == 400 and "音乐库" in r.json()["error"] and "下载目录" in r.json()["error"]


def test_library_search_returns_songs_without_server_paths_or_credentials(srv, nd):
    url, seen = nd
    srv.configure(url)
    r = srv.get("/api/library/search?q=七里香&limit=5")
    assert r.status_code == 200
    body = r.json()
    assert body["results"][0] == {"title": "七里香", "artist": "周杰伦", "album": "七里香", "year": 2004, "format": "flac"}
    assert body["results"][1]["format"] == "mp3"
    text = r.text
    assert "secret" not in text and "ndpw" not in text and "/music" not in text
    path, q = seen[-1]
    assert path == "/rest/search3" and q["query"] == "七里香" and q["songCount"] == "5" and "p" not in q
    assert q["artistCount"] == "0" and q["albumCount"] == "0"


@pytest.mark.parametrize("given,expected", [("0", "1"), ("999", "30"), ("abc", "10"), ("", "10")])
def test_library_search_limit_is_clamped(srv, nd, given, expected):
    url, seen = nd
    srv.configure(url)
    assert srv.get(f"/api/library/search?q=a&limit={given}").status_code == 200
    assert seen[-1][1]["songCount"] == expected


def test_library_search_requires_a_keyword(srv, nd):
    srv.configure(nd[0])
    assert srv.get("/api/library/search?q=%20").status_code == 400


def test_library_search_wrong_credentials_is_502_not_empty(srv, nd):
    srv.configure(nd[0], pw="WRONG")
    r = srv.get("/api/library/search?q=a")
    assert r.status_code == 502 and "Navidrome" in r.json()["error"] and "WRONG" not in r.text


def test_library_search_unreachable_navidrome_is_502_without_leaking_the_address(srv):
    srv.configure("http://127.0.0.1:1")
    r = srv.get("/api/library/search?q=a")
    assert r.status_code == 502 and "127.0.0.1" not in r.text


def test_library_search_other_library_types_are_a_clear_400(srv):
    srv.app.store.update(lambda st: st["settings"].__setitem__("library", {**web_common.default_library(), "type": "music-tag-web"}))
    r = srv.get("/api/library/search?q=a")
    assert r.status_code == 400 and "music-tag-web" in r.json()["error"]


def test_library_search_uses_the_linked_navidrome_connection_when_linkage_is_on(srv, nd):
    """推荐联动里填过 Navidrome 时，不让用户填两遍：与手动下载的库去重用同一份连接。"""
    import lb_settings
    from fakes import lb_defaults
    url, _ = nd
    s = lb_defaults()
    s["mode"] = "navidrome"
    s["navidrome"].update(url=url, user="u", password="ndpw")
    srv.app.kv.set(lb_settings.SETTINGS_KEY, s)
    assert srv.get("/api/library/search?q=七里香").status_code == 200


# ---------------------------------------------------------------- 网盘下载前的库去重
def checker(returns, calls):
    class C:
        def exists(self, title, artists, album=""):
            calls.append((title, list(artists), album))
            if isinstance(returns, Exception):
                raise returns
            return returns

        def close(self):
            calls.append("closed")
    return C()


def test_pan_download_is_skipped_when_the_configured_library_already_has_the_song(tmp_path, files):  # noqa: F811
    m, sess, dl = manager(tmp_path, files)
    calls = []
    m.library_checker_factory = lambda: checker(True, calls)
    t = m.start(cid(SONG), "周杰伦", "七里香", "七里香")
    assert t["state"] == "done" and t["skipped"] is True and "音乐库" in t["message"]
    assert calls[0] == ("七里香", ["周杰伦"], "七里香") and "closed" in calls
    assert not [c for c in sess.calls if c[0] == "/api/fs/get"]            # 没有下载
    assert [p for p in dl.rglob("*") if p.is_file()] == []
    assert m.get("pan-1")["skipped"] is True                                # 有任务记录，之后查得到


def test_pan_download_force_overrides_the_library_check(tmp_path, files):  # noqa: F811
    m, _, dl = manager(tmp_path, files)
    calls = []
    m.library_checker_factory = lambda: checker(True, calls)
    t = m.start(cid(SONG), "周杰伦", "七里香", force=True)
    assert t["state"] == "review" and t["skipped"] is False and calls == []


def test_pan_download_proceeds_when_the_library_does_not_have_it(tmp_path, files):  # noqa: F811
    m, _, _ = manager(tmp_path, files)
    m.library_checker_factory = lambda: checker(False, [])
    assert m.start(cid(SONG), "周杰伦", "七里香")["state"] == "review"


def test_pan_download_without_a_configured_library_just_downloads(tmp_path, files):  # noqa: F811
    m, _, _ = manager(tmp_path, files)
    m.library_checker_factory = lambda: None
    assert m.start(cid(SONG), "周杰伦", "七里香")["state"] == "review"


@pytest.mark.parametrize("boom", [RuntimeError("navidrome down"), ConnectionError("x")])
def test_pan_download_still_downloads_when_the_library_check_itself_fails(tmp_path, files, boom):  # noqa: F811
    m, _, _ = manager(tmp_path, files)
    m.library_checker_factory = lambda: checker(boom, [])
    assert m.start(cid(SONG), "周杰伦", "七里香")["state"] == "review"      # 判重失败不该拦住下载（与手动平台下载一致：降级为只做本地去重）


def test_pan_download_factory_failure_also_degrades(tmp_path, files):  # noqa: F811
    m, _, _ = manager(tmp_path, files)

    def bad():
        raise RuntimeError("cannot build checker")
    m.library_checker_factory = bad
    assert m.start(cid(SONG), "周杰伦", "七里香")["state"] == "review"


def test_pan_download_with_the_real_checker_against_the_fake_navidrome(srv, nd, files, tmp_path):  # noqa: F811
    url, _ = nd
    srv.configure(url)                                                     # 假 Navidrome 的 search2 总返回「七里香/周杰伦/flac」
    ad, _ = adapter_with(files, tmp_path)
    srv.app.pan.adapter_factory = lambda: ad
    srv.app.pan.runner = lambda fn: fn()
    t = srv.app.pan.start(cid(SONG), "周杰伦", "七里香", "七里香")
    assert t["skipped"] is True                                            # 真实 NavidromeChecker + 假 Navidrome：库里已有（flac）
    t2 = srv.app.pan.start(cid(SONG), "周杰伦", "七里香", "七里香", force=True)
    assert t2["state"] == "review"
