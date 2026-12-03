"""手动网盘下载（给 MCP/Agent 用）：搜索 → 下载到 .review/ → 人工审核（用推荐/保留原样/放弃）→ 入下载目录。

与推荐联动的条目表、状态机完全无关；复用 OpenListAdapter / lb_review 的文件操作。全部使用假 OpenList 和假数据。
"""
import base64
import threading
from pathlib import Path

import pytest
import requests
from mutagen.flac import FLAC

import lb_settings
import openlist_channel as oc
import pan_manual
import web_server
from audio import make_flac
from fakes import lb_defaults
from openlist_client import OpenListClient
from test_openlist import FakeSession, flac_bytes
from web_store import WebStore

SONG = "/音乐/周杰伦/周杰伦 - 七里香.flac"


def adapter_with(files, tmp_path, **kw):
    s = FakeSession(files)
    c = OpenListClient("http://ol", "u", "pw", session=s)
    return oc.OpenListAdapter(c, "/音乐", sleep=lambda x: None, **kw), s


@pytest.fixture
def files(tmp_path):
    ad = flac_bytes(tmp_path, "周杰伦", "七里香", seconds=299, extra={"comment": "加微信 abc123 领福利", "album": "广告专辑"})
    return {SONG: ad,
            "/音乐/周杰伦/周杰伦 - 七里香.mp3": b"mp3-bytes",
            "/音乐/周杰伦/周杰伦 - 晴天.flac": flac_bytes(tmp_path, "周杰伦", "晴天", seconds=269),
            "/其他/周杰伦 - 七里香.flac": b"outside-music-dir"}


def manager(tmp_path, files, **kw):
    store = WebStore(tmp_path / "web_state.json")
    (tmp_path / "dl").mkdir(exist_ok=True)
    ad, sess = adapter_with(files, tmp_path, **kw)
    m = pan_manual.PanManager(store.db, tmp_path / "dl", lambda: ad, runner=lambda fn: fn())     # 同步执行，便于断言
    return m, sess, tmp_path / "dl"


# ---------------------------------------------------------------- 搜索
def test_adapter_find_returns_only_lossless_inside_music_dir_with_guessed_names(tmp_path, files):
    ad, _ = adapter_with(files, tmp_path)
    r = ad.find("周杰伦 七里香", 10)
    assert [x["path"] for x in r] == [SONG] and r[0]["ext"] == ".flac"
    assert (r[0]["artist"], r[0]["title"]) == ("周杰伦", "七里香")


def test_adapter_find_respects_limit_and_prefers_larger_lossless(tmp_path, files):
    files["/音乐/周杰伦/周杰伦 - 七里香 (小).flac"] = b"x"
    ad, _ = adapter_with(files, tmp_path)
    assert [x["path"] for x in ad.find("周杰伦 七里香", 1)] == [SONG]
    assert ad.find("不存在的歌名xyz", 5) == []


def test_manager_search_hides_the_cloud_path_behind_an_opaque_candidate_id(tmp_path, files):
    m, _, _ = manager(tmp_path, files)
    r = m.search("周杰伦 七里香", 5)
    assert len(r) == 1 and r[0]["candidate_id"].startswith("pan:")
    assert r[0]["artist"] == "周杰伦" and r[0]["title"] == "七里香" and r[0]["format"] == "flac"
    assert "/音乐" not in str(r) and "path" not in r[0]
    assert r[0]["folder"] == "周杰伦" and "album" not in r[0]          # 网盘里的文件夹名不是专辑名，别让它被当成专辑写进标签


# ---------------------------------------------------------------- 候选 ID 校验
def cid(path):
    return "pan:" + base64.urlsafe_b64encode(path.encode()).decode()


@pytest.mark.parametrize("bad", ["", "pan:", "pan:!!!", "x:abc", cid("/其他/周杰伦 - 七里香.flac"),
                                 cid("/音乐/../etc/passwd.flac"), cid("/音乐/周杰伦/周杰伦 - 七里香.mp3"),
                                 cid("/音乐2/a.flac")])
def test_start_rejects_forged_or_out_of_scope_candidate_ids(tmp_path, files, bad):
    m, sess, _ = manager(tmp_path, files)
    with pytest.raises(ValueError):
        m.start(bad, "周杰伦", "七里香")
    assert not [c for c in sess.calls if c[0] == "/api/fs/get"]        # 没有触发任何下载


def test_start_requires_artist_and_title(tmp_path, files):
    m, _, _ = manager(tmp_path, files)
    for a, t in (("", "七里香"), ("周杰伦", " ")):
        with pytest.raises(ValueError):
            m.start(cid(SONG), a, t)


# ---------------------------------------------------------------- 下载 → 待审核
def test_download_holds_the_file_for_review_and_never_touches_the_download_dir(tmp_path, files):
    m, _, dl = manager(tmp_path, files)
    t = m.start(cid(SONG), "周杰伦", "七里香", "七里香")
    assert t["task_id"] == "pan-1" and t["state"] == "review"
    held = list((dl / ".review").glob("*.flac"))
    assert len(held) == 1 and held[0].read_bytes() == files[SONG]                       # 原样
    assert [p for p in dl.iterdir() if p.name not in (".review", ".staging")] == []     # 下载目录里没有新文件
    got = m.get("pan-1")
    tags = dict(got["review"]["original"]["tags"])
    assert "abc123" in tags["comment"]                                                  # 原标签里的广告能被看到
    assert got["review"]["proposed"]["artist"] == "周杰伦" and got["review"]["proposed"]["album"] == "七里香"
    assert "held_path" not in got and "/" not in got["review"]["held_name"]


def test_download_failure_is_recorded_as_failed_without_leaving_files(tmp_path, files):
    m, sess, dl = manager(tmp_path, files)
    sess.files.pop(SONG)                                                   # 搜到后文件没了
    t = m.start(cid(SONG), "周杰伦", "七里香")
    assert t["state"] == "failed" and t["message"]
    assert not list((dl / ".review").glob("*")) if (dl / ".review").exists() else True


def test_runner_exception_is_recorded_not_raised(tmp_path, files):
    m, _, _ = manager(tmp_path, files)
    ad = m.adapter_factory()

    def boom(*a, **k):
        raise RuntimeError("secret-internal-detail")
    ad.download_file = boom
    t = m.start(cid(SONG), "周杰伦", "七里香")
    assert t["state"] == "failed" and "secret-internal-detail" not in t["message"]


def test_start_with_the_channel_disabled_is_a_clear_error_not_a_failed_task(tmp_path):
    store = WebStore(tmp_path / "web_state.json")
    (tmp_path / "dl").mkdir()

    def off():
        raise ValueError("网盘渠道未启用")
    m = pan_manual.PanManager(store.db, tmp_path / "dl", off, runner=lambda fn: fn())
    with pytest.raises(ValueError, match="网盘"):
        m.start(cid(SONG), "周杰伦", "七里香")
    assert m.list(10) == []


def test_tasks_left_downloading_by_a_restart_are_marked_failed(tmp_path, files):
    store = WebStore(tmp_path / "web_state.json")
    (tmp_path / "dl").mkdir()
    ad, _ = adapter_with(files, tmp_path)
    m = pan_manual.PanManager(store.db, tmp_path / "dl", lambda: ad, runner=lambda fn: None)     # 不执行：留在 downloading
    assert m.start(cid(SONG), "周杰伦", "七里香")["state"] == "downloading"
    m2 = pan_manual.PanManager(store.db, tmp_path / "dl", lambda: ad, runner=lambda fn: None)
    m2.recover()
    got = m2.get("pan-1")
    assert got["state"] == "failed" and "重启" in got["message"]


def test_list_is_newest_first_and_get_unknown_raises_lookup_error(tmp_path, files):
    m, _, _ = manager(tmp_path, files)
    m.start(cid(SONG), "周杰伦", "七里香")
    m.start(cid("/音乐/周杰伦/周杰伦 - 晴天.flac"), "周杰伦", "晴天")
    assert [t["task_id"] for t in m.list(10)] == ["pan-2", "pan-1"]
    with pytest.raises(LookupError):
        m.get("pan-99")
    with pytest.raises(LookupError):
        m.get("../../etc")


# ---------------------------------------------------------------- 审核
def test_review_use_proposed_clears_original_tags_and_moves_into_download_dir(tmp_path, files):
    m, _, dl = manager(tmp_path, files)
    m.start(cid(SONG), "周杰伦", "七里香", "七里香")
    r = m.review("pan-1", "use_proposed")
    assert r["state"] == "done" and r["final_name"].endswith(".flac")
    final = dl / r["final_name"]
    f = FLAC(str(final))
    assert f["artist"] == ["周杰伦"] and f["title"] == ["七里香"] and f["album"] == ["七里香"]
    assert "comment" not in f and "abc123" not in str(f.tags)                           # 广告标签被清掉
    assert not list((dl / ".review").glob("*"))                                         # 暂存已清理


def test_review_keep_original_leaves_existing_tags_and_only_fills_gaps(tmp_path, files):
    m, _, dl = manager(tmp_path, files)
    m.start(cid(SONG), "周杰伦", "七里香", "七里香")
    r = m.review("pan-1", "keep_original")
    f = FLAC(str(dl / r["final_name"]))
    assert f["comment"] == ["加微信 abc123 领福利"] and f["album"] == ["广告专辑"]       # 原样保留
    assert f["artist"] == ["周杰伦"]


def test_review_reject_deletes_everything_and_imports_nothing(tmp_path, files):
    m, _, dl = manager(tmp_path, files)
    m.start(cid(SONG), "周杰伦", "七里香")
    assert m.review("pan-1", "reject")["state"] == "rejected"
    assert [p.name for p in dl.rglob("*") if p.is_file()] == []
    assert m.get("pan-1")["state"] == "rejected"


@pytest.mark.parametrize("choice", ["", "delete", "USE_PROPOSED", None])
def test_review_rejects_unknown_choices_and_keeps_the_task_reviewable(tmp_path, files, choice):
    m, _, dl = manager(tmp_path, files)
    m.start(cid(SONG), "周杰伦", "七里香")
    with pytest.raises(ValueError):
        m.review("pan-1", choice)
    assert m.get("pan-1")["state"] == "review" and list((dl / ".review").glob("*.flac"))


def test_review_only_works_on_tasks_waiting_for_review_and_only_once(tmp_path, files):
    m, _, _ = manager(tmp_path, files)
    m.start(cid(SONG), "周杰伦", "七里香")
    m.review("pan-1", "use_proposed")
    with pytest.raises(ValueError, match="待审核"):
        m.review("pan-1", "use_proposed")
    with pytest.raises(LookupError):
        m.review("pan-9", "reject")


def test_review_never_overwrites_an_existing_file_and_stays_reviewable(tmp_path, files):
    m, _, dl = manager(tmp_path, files)
    m.start(cid(SONG), "周杰伦", "七里香")
    held = next((dl / ".review").glob("*.flac"))
    mine = dl / held.name
    make_flac(mine, "别人", "已有", seconds=100)
    before = mine.read_bytes()
    with pytest.raises(ValueError, match="已有同名"):
        m.review("pan-1", "keep_original")
    assert mine.read_bytes() == before and m.get("pan-1")["state"] == "review"


def test_review_missing_held_file_only_allows_reject(tmp_path, files):
    m, _, dl = manager(tmp_path, files)
    m.start(cid(SONG), "周杰伦", "七里香")
    next((dl / ".review").glob("*.flac")).unlink()
    with pytest.raises(ValueError, match="暂存文件"):
        m.review("pan-1", "use_proposed")
    assert m.review("pan-1", "reject")["state"] == "rejected"


def test_second_download_of_an_already_imported_song_is_reported_not_duplicated(tmp_path, files):
    m, _, dl = manager(tmp_path, files)
    m.start(cid(SONG), "周杰伦", "七里香")
    m.review("pan-1", "keep_original")
    t = m.start(cid(SONG), "周杰伦", "七里香")
    assert t["state"] == "done" and "已存在" in t["message"]
    assert len([p for p in dl.glob("*.flac")]) == 1


# ---------------------------------------------------------------- HTTP
@pytest.fixture
def srv(tmp_path, monkeypatch, files):
    monkeypatch.delenv("WEB_PASSWORD", raising=False)
    (tmp_path / "dl").mkdir()
    app = web_server.App(tmp_path / "data", tmp_path / "dl")
    ad, _ = adapter_with(files, tmp_path)
    app.pan.adapter_factory = lambda: ad
    app.pan.runner = lambda fn: fn()
    server = web_server.serve("127.0.0.1", 0, app)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"

    class S:
        pass
    s = S()
    s.app, s.dl = app, tmp_path / "dl"
    s.get = lambda p: requests.get(base + p, timeout=10)
    s.post = lambda p, b=None: requests.post(base + p, json=b or {}, timeout=10)
    yield s
    server.shutdown(); server.server_close()


def test_http_full_flow(srv):
    r = srv.get("/api/pan/search?q=周杰伦 七里香&limit=5")
    assert r.status_code == 200
    c = r.json()["results"][0]
    t = srv.post("/api/pan/download", {"candidate_id": c["candidate_id"], "artist": c["artist"], "title": c["title"]})
    assert t.status_code == 200 and t.json()["state"] == "review"
    assert srv.get("/api/pan/task?id=pan-1").json()["review"]["proposed"]["artist"] == "周杰伦"
    assert [x["task_id"] for x in srv.get("/api/pan/tasks").json()["tasks"]] == ["pan-1"]
    d = srv.post("/api/pan/review", {"id": "pan-1", "choice": "use_proposed"})
    assert d.status_code == 200 and d.json()["state"] == "done"
    assert list(srv.dl.glob("*.flac"))


def test_http_errors(srv):
    assert srv.get("/api/pan/search").status_code == 400
    assert srv.get("/api/pan/task?id=pan-77").status_code == 404
    assert srv.post("/api/pan/download", {"candidate_id": "pan:!!", "artist": "a", "title": "b"}).status_code == 400
    assert srv.post("/api/pan/review", {"id": "pan-77", "choice": "reject"}).status_code == 404
    assert srv.post("/api/pan/review", {"id": "pan-1", "choice": "x"}).status_code in (400, 404)


def test_http_pan_disabled_gives_a_clear_400(tmp_path, monkeypatch):
    monkeypatch.delenv("WEB_PASSWORD", raising=False)
    (tmp_path / "dl").mkdir()
    app = web_server.App(tmp_path / "data", tmp_path / "dl")          # 默认设置：网盘未启用
    server = web_server.serve("127.0.0.1", 0, app)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        r = requests.get(f"http://127.0.0.1:{server.server_address[1]}/api/pan/search?q=a", timeout=10)
        assert r.status_code == 400 and "网盘" in r.json()["error"]
    finally:
        server.shutdown(); server.server_close()


# ---------------------------------------------------------------- 多词搜索（真机验证后补的）
class LooseClient:
    """模拟真实 OpenList：多个词的搜索又慢又宽松（命中任一词的拆字），单个词才准。记录每次查询。"""

    def __init__(self, paths):
        self.paths, self.queries = paths, []

    def search(self, parent, keywords, per_page=100):
        self.queries.append(keywords)
        if " " in keywords.strip():                                   # 多词：返回「命中任一词」的一大堆，噪声很多
            hit = [p for p in self.paths if any(k.lower() in p.lower() for k in keywords.split())]
        else:
            hit = [p for p in self.paths if keywords.lower() in p.lower()]      # 真实 OpenList 不区分大小写
        return [{"path": p, "name": p.rsplit("/", 1)[1], "size": 30_000_000} for p in hit]


LOOSE = ["/音乐/周杰伦/周杰伦 - 七里香.flac", "/音乐/周杰伦/周杰伦 - 晴天.flac", "/音乐/周蕙/周蕙 - 预言.flac",
         "/音乐/陈淑桦/陈淑桦 - 七里香.flac", "/音乐/陈奕迅/陈奕迅 - 十年.flac", "/音乐/陈奕迅/陈奕迅 - 孤勇者.flac"]


def loose_adapter(paths=LOOSE):
    c = LooseClient(paths)
    return oc.OpenListAdapter(c, "/音乐", sleep=lambda x: None), c


def test_find_searches_each_word_alone_never_the_slow_combined_query(tmp_path):
    ad, c = loose_adapter()
    ad.find("周杰伦 七里香", 10)
    assert c.queries and all(" " not in q.strip() for q in c.queries)


def test_find_requires_every_word_to_appear_in_the_file_path(tmp_path):
    ad, _ = loose_adapter()
    got = [x["path"] for x in ad.find("周杰伦 七里香", 10)]
    assert got == ["/音乐/周杰伦/周杰伦 - 七里香.flac"]                # 不含 陈淑桦的七里香、周杰伦的晴天、周蕙
    assert [x["path"] for x in ad.find("陈奕迅 十年", 10)] == ["/音乐/陈奕迅/陈奕迅 - 十年.flac"]


def test_find_word_match_ignores_traditional_vs_simplified_and_case(tmp_path):
    ad, _ = loose_adapter(["/音乐/陈奕迅/陈奕迅 - 十年.flac", "/音乐/Jay/Jay Chou - Sunny Day.flac"])
    assert len(ad.find("陳奕迅 十年", 10)) == 1                         # 繁体搜简体文件名
    assert len(ad.find("jay sunny", 10)) == 1                           # 大小写不敏感


def test_find_a_word_with_no_hits_means_no_results_and_extra_words_are_capped(tmp_path):
    ad, c = loose_adapter()
    assert ad.find("周杰伦 不存在的歌xyz", 10) == []
    c.queries.clear()
    ad.find("a b c d e f g h", 10)
    assert sorted(set(c.queries)) == ["a", "b", "c", "d"]               # 只取前 4 个词（ASCII 词没有繁简写法，每词正好一次）


def test_find_ranks_files_whose_own_name_has_every_word_above_album_folder_neighbours(tmp_path):
    paths = ["/音乐/周杰伦/七里香/周杰伦 - 乱舞春秋.flac",          # 专辑文件夹叫「七里香」：路径里凑齐了两个词，但这首歌不是要找的
             "/音乐/周杰伦/七里香/周杰伦 - 园游会.flac",
             "/音乐/周杰伦/七里香/周杰伦 - 七里香.flac"]            # 文件名本身就含两个词：应当排第一
    ad, _ = loose_adapter(paths)
    r = ad.find("周杰伦 七里香", 10)
    assert r[0]["title"] == "七里香" and len(r) == 3
    assert ad.find("周杰伦 七里香", 1)[0]["title"] == "七里香"        # 截断到 1 条时留下的也是最对的那条


def test_find_name_match_beats_a_bigger_file_but_lossless_preference_still_orders_within_a_tier(tmp_path):
    paths = ["/音乐/a/周杰伦 - 七里香.ape", "/音乐/b/周杰伦 - 七里香.flac"]
    ad, _ = loose_adapter(paths)
    assert [x["ext"] for x in ad.find("周杰伦 七里香", 5)] == [".flac", ".ape"]


def test_find_searches_all_variants_concurrently(tmp_path):
    """全部（词×繁简变体）搜索必须同时在飞：串行实现会让屏障饿死超时。
    真机冷查询一次 30~120 秒，串行会把耗时叠加；并行后总耗时≈最慢一次。"""
    n = len(oc.script_variants("周杰伦")) + len(oc.script_variants("七里香"))
    barrier = threading.Barrier(n, timeout=10)

    class ParClient:
        def search(self, parent, keywords, per_page=100):
            barrier.wait()                      # n 路搜索都进来了才放行 → 证明并发
            hit = [SONG] if keywords in ("周杰伦", "周杰倫", "七里香") else []
            return [{"path": p, "name": p.rsplit("/", 1)[1], "size": 30_000_000} for p in hit]

    ad = oc.OpenListAdapter(ParClient(), "/音乐", sleep=lambda x: None)
    assert [x["path"] for x in ad.find("周杰伦 七里香", 10)] == [SONG]


def test_find_parallel_merge_keeps_serial_order(tmp_path):
    """并行结果按（词,变体）提交顺序合并：同档文件里先被搜到的排前面，输出与串行版完全一致。
    第一个变体故意慢一点：若按完成顺序（as_completed）合并，pb 会跑到 pa 前面。"""
    import time
    pa, pb = "/音乐/a/周杰伦 - 七里香.flac", "/音乐/b/周杰倫 - 七里香.flac"

    class C:
        def search(self, parent, keywords, per_page=100):
            if keywords == "周杰伦":
                time.sleep(0.05)
            return [{"path": p, "name": p.rsplit("/", 1)[1], "size": 30_000_000}
                    for p in (pa, pb) if keywords.lower() in p.lower()]

    ad = oc.OpenListAdapter(C(), "/音乐", sleep=lambda x: None)
    assert [x["path"] for x in ad.find("周杰伦 七里香", 10)] == [pa, pb]


def test_http_download_skips_when_in_library_and_force_overrides(srv):
    class Has:
        def exists(self, t, a, al=""):
            return True

        def close(self):
            pass
    srv.app.pan.library_checker_factory = lambda: Has()
    c = srv.get("/api/pan/search?q=周杰伦 七里香").json()["results"][0]
    body = {"candidate_id": c["candidate_id"], "artist": c["artist"], "title": c["title"]}
    r = srv.post("/api/pan/download", body).json()
    assert r["state"] == "done" and r["skipped"] is True
    r2 = srv.post("/api/pan/download", dict(body, force=True)).json()
    assert r2["state"] == "review" and r2["skipped"] is False
