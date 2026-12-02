"""手动网盘下载（给 MCP / Agent 用）：搜索 → 下载到 `<下载目录>/.review/` → 人工审核 → 入下载目录。

与推荐联动（LB）的条目表、状态机、Navidrome 完全无关：只复用 OpenListAdapter 的搜索/下载/校验和 lb_review 的标签函数。
网盘文件的标签、封面、歌词不可信（可能夹带广告），所以和推荐联动一样**绝不直接入库**：
  use_proposed   清空文件里所有原有标签与图片，只写入「推荐写入的内容」
  keep_original  文件原样保留，只补缺的歌手/歌名/专辑（用户看过了，没问题）
  reject         放弃：删掉暂存文件
审核由 Agent 在对话里把「原有标签 vs 推荐标签」展示给用户后代为提交。最终落到下载目录根（与手动平台下载一致）。

任务 id 形如 `pan-12`；候选 id 形如 `pan:<base64url(网盘路径)>`——不透明，且下载前会校验必须在网盘音乐目录内、是无损格式。
"""
import base64
import binascii
import json
import logging
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import lb_review
from fsutil import safe_move
from lb_adapter import validate_audio
from openlist_channel import LOSSLESS_EXT, fill_tags

logger = logging.getLogger(__name__)

CHOICES = lb_review.CHOICES
CAND_PREFIX = "pan:"
_ID_PREFIX = "pan-"


def encode_candidate(path: str) -> str:
    return CAND_PREFIX + base64.urlsafe_b64encode(path.encode("utf-8")).decode("ascii")


def decode_candidate(cid: str, music_dir: str) -> str:
    """还原网盘路径并校验范围：必须在 music_dir 之内、无 `..`、是无损格式。伪造/越界一律 ValueError。"""
    if not isinstance(cid, str) or not cid.startswith(CAND_PREFIX) or len(cid) <= len(CAND_PREFIX):
        raise ValueError("无效的网盘候选 ID（请使用搜索结果里的 candidate_id）")
    try:
        path = base64.urlsafe_b64decode(cid[len(CAND_PREFIX):].encode("ascii")).decode("utf-8")
    except (binascii.Error, UnicodeError, ValueError):
        raise ValueError("无效的网盘候选 ID（请使用搜索结果里的 candidate_id）") from None
    root = "/" + music_dir.strip("/")
    parts = path.split("/")
    if not path.startswith(root + "/") or ".." in parts or Path(path).suffix.lower() not in LOSSLESS_EXT:
        raise ValueError("候选不在网盘音乐目录内，或不是无损文件")
    return path


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class PanManager:
    def __init__(self, db, base_dir, adapter_factory: Callable[[], Any], *,
                 runner: Optional[Callable[[Callable[[], None]], None]] = None):
        """adapter_factory：返回 OpenListAdapter；网盘渠道没启用时应抛 ValueError（给用户看的话）。
        runner：执行后台下载的函数，默认开守护线程；测试里传 `lambda fn: fn()` 同步执行。"""
        self.db, self.base_dir, self.adapter_factory = db, Path(base_dir), adapter_factory
        self.runner = runner or (lambda fn: threading.Thread(target=fn, daemon=True).start())
        # 返回库检查器（有 .exists(title, artists, album) / .close()）；没配置音乐库返回 None。由 App 设置，默认不检查
        self.library_checker_factory: Callable[[], Any] = lambda: None
        self._dl_lock = threading.Lock()         # 网盘下载一次一个，别把 115 打爆
        self._rv_lock = threading.Lock()         # 审核（改文件 + 改状态）一次一个，防止同一个任务被并发审核

    # ------------------------------------------------------------ 搜索
    def search(self, keyword: str, limit: int = 10) -> List[Dict[str, Any]]:
        keyword = (keyword or "").strip()
        if not keyword:
            raise ValueError("请提供搜索关键词 q")
        ad = self.adapter_factory()
        return [{"candidate_id": encode_candidate(f["path"]), "artist": f["artist"], "title": f["title"],
                 "folder": f["album"], "format": f["ext"].lstrip("."), "size": f["size"], "file_name": f["name"]}
                for f in ad.find(keyword, limit)]

    # ------------------------------------------------------------ 下载
    def start(self, candidate_id: str, artist: str, title: str, album: str = "", force: bool = False) -> Dict[str, Any]:
        artist, title, album = (artist or "").strip(), (title or "").strip(), (album or "").strip()
        if not artist or not title:
            raise ValueError("请提供歌手 artist 和歌名 title（用于命名与标签）")
        ad = self.adapter_factory()
        path = decode_candidate(candidate_id, ad.music_dir)
        if not force and self._in_library(artist, title, album):
            # 配置了音乐库（Navidrome）就自动判重：库里已有就不再下载（与手动平台下载一致）；仍留一条任务记录，之后查得到
            with self.db.transaction() as conn:
                cur = conn.execute("INSERT INTO pan_tasks(state, artist, title, album, message, created_at, updated_at) "
                                   "VALUES('done',?,?,?,?,?,?)",
                                   (artist, title, album, "音乐库里已有这首歌，没有下载（要重新下载请用 force）", _now(), _now()))
            return self.get(f"{_ID_PREFIX}{cur.lastrowid}")
        with self.db.transaction() as conn:
            cur = conn.execute("INSERT INTO pan_tasks(state, artist, title, album, created_at, updated_at) VALUES('downloading',?,?,?,?,?)",
                               (artist, title, album, _now(), _now()))
            tid = cur.lastrowid
        self.runner(lambda: self._job(tid, ad, path, artist, title, album))
        return self.get(f"{_ID_PREFIX}{tid}")

    def _in_library(self, artist: str, title: str, album: str) -> bool:
        """音乐库里是不是已经有（没配置音乐库 / 检查本身出错 → False，不拦下载）。"""
        checker = None
        try:
            checker = self.library_checker_factory()
            return bool(checker.exists(title, [artist], album)) if checker is not None else False
        except Exception as e:
            logger.warning(f"音乐库判重失败（已忽略，继续下载）：{type(e).__name__}")
            return False
        finally:
            if checker is not None:
                try:
                    checker.close()
                except Exception:
                    pass

    def _job(self, tid: int, ad, path: str, artist: str, title: str, album: str) -> None:
        try:
            with self._dl_lock:
                res = ad.download_file(path, artist, title, self.base_dir, album=album, artists=[artist])
            if res.success and res.review:
                self._update(tid, "review", held_path=res.path, cover_path=res.review.get("cover_path", ""),
                             data_json=json.dumps({"original": res.review["original"], "proposed": res.review["proposed"]},
                                                  ensure_ascii=False),
                             message="已下载，等待审核元数据")
            elif res.success:
                self._update(tid, "done", final_name=Path(res.path).name, message="下载目录里已存在这首歌，没有重复下载")
            else:
                self._update(tid, "failed", message=res.error or "下载失败")
        except ValueError as e:                  # 配置类问题：文字本来就是写给用户看的
            self._update(tid, "failed", message=str(e))
        except Exception as e:
            logger.error(f"网盘手动下载 pan-{tid} 异常: {e}", exc_info=True)
            self._update(tid, "failed", message=f"下载失败（内部错误：{type(e).__name__}）")

    def recover(self) -> None:
        """服务启动时调用：上次没下完就重启了的任务标成失败（线程已经没了）。"""
        with self.db.transaction() as conn:
            conn.execute("UPDATE pan_tasks SET state='failed', message=?, updated_at=? WHERE state='downloading'",
                         ("服务重启，下载被中断，请重新下载", _now()))

    # ------------------------------------------------------------ 查询
    def get(self, task_id: str) -> Dict[str, Any]:
        return self._view(self._row(task_id))

    def list(self, limit: int = 10) -> List[Dict[str, Any]]:
        with self.db.lock:
            rows = self.db.conn.execute("SELECT * FROM pan_tasks ORDER BY id DESC LIMIT ?", (max(1, min(50, int(limit))),)).fetchall()
        return [self._view(r, brief=True) for r in rows]

    # ------------------------------------------------------------ 审核
    def review(self, task_id: str, choice: str) -> Dict[str, Any]:
        if choice not in CHOICES:
            raise ValueError("choice 只能是 use_proposed / keep_original / reject")
        with self._rv_lock:
            row = self._row(task_id)
            if row["state"] != "review":
                raise ValueError("这个任务当前不在「待审核」状态")
            tid, held, cover_path = row["id"], Path(row["held_path"]), row["cover_path"]
            if choice == "reject":
                self._remove(held, cover_path)
                self._update(tid, "rejected", held_path="", cover_path="", message="你放弃了网盘里的这个版本")
                return self.get(task_id)
            if not held.is_file():
                raise ValueError("暂存文件已经不在了，请选 reject 放弃后重新下载")
            final = self.base_dir / held.name
            if final.exists():
                raise ValueError(f"下载目录里已有同名文件，未覆盖：{final.name}")
            data = json.loads(row["data_json"])
            if choice == "use_proposed":
                cover = Path(cover_path).read_bytes() if cover_path and Path(cover_path).is_file() else None
                lb_review.rewrite_tags(held, data["proposed"], cover)
            else:
                pr = lb_review.simplified_proposal(data["proposed"])
                fill_tags(held, pr.get("artist", ""), pr.get("title", ""), pr.get("album", ""), pr.get("artists") or [],
                          None, None, pr.get("recording_mbid", ""))
            why = validate_audio(held)
            if why:
                raise ValueError(f"处理后文件校验失败：{why}")
            safe_move(held, final)
            self._remove(None, cover_path)
            self._update(tid, "done", held_path="", cover_path="", final_name=final.name,
                         message="已入下载目录（" + ("已重写标签" if choice == "use_proposed" else "保留原标签") + "）")
            return self.get(task_id)

    # ------------------------------------------------------------ 内部
    def _row(self, task_id: str):
        try:
            if not str(task_id).startswith(_ID_PREFIX):
                raise ValueError
            n = int(str(task_id)[len(_ID_PREFIX):])
        except ValueError:
            raise LookupError("任务不存在") from None
        with self.db.lock:
            row = self.db.conn.execute("SELECT * FROM pan_tasks WHERE id=?", (n,)).fetchone()
        if row is None:
            raise LookupError("任务不存在")
        return row

    def _update(self, tid: int, state: str, **cols: Any) -> None:
        cols.update(state=state, updated_at=_now())
        sets = ", ".join(f"{k}=?" for k in cols)
        with self.db.transaction() as conn:
            conn.execute(f"UPDATE pan_tasks SET {sets} WHERE id=?", (*cols.values(), tid))

    @staticmethod
    def _remove(held: Optional[Path], cover_path: str) -> None:
        for p in (held, Path(cover_path) if cover_path else None):
            if p is not None:
                try:
                    Path(p).unlink()
                except OSError:
                    pass

    @staticmethod
    def _view(r, brief: bool = False) -> Dict[str, Any]:
        out = {"task_id": f"{_ID_PREFIX}{r['id']}", "state": r["state"], "artist": r["artist"], "title": r["title"],
               "album": r["album"], "message": r["message"], "final_name": r["final_name"],
               "skipped": r["state"] == "done" and not r["final_name"],      # 音乐库里已有，没有下载
               "created_at": r["created_at"], "updated_at": r["updated_at"]}
        if r["state"] == "review" and not brief:
            data = json.loads(r["data_json"])
            orig = data.get("original") or {}
            prop = lb_review.simplified_proposal(data.get("proposed") or {})
            out["review"] = {
                "held_name": Path(r["held_path"]).name,
                "original": {"tags": orig.get("tags") or [], "length": orig.get("length", 0),
                             "pictures": [{"mime": p.get("mime"), "size": p.get("size")} for p in orig.get("pictures") or []]},
                "proposed": {"artist": prop.get("artist", ""), "artists": prop.get("artists") or [], "title": prop.get("title", ""),
                             "album": prop.get("album", ""), "date": prop.get("date", ""), "has_lyric": bool(prop.get("lyric")),
                             "has_cover": bool(prop.get("has_cover")), "recording_mbid": prop.get("recording_mbid", "")}}
        return out
