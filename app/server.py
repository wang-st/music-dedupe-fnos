"""HTTP 服务：静态页面 + JSON API + 音频流。

只用标准库（加 numpy），镜像因此能压到很小。API 面很窄，不值得为它拖一个 Web 框架进来。
"""

from __future__ import annotations

import base64
import contextlib
import json
import mimetypes
import os
import posixpath
import re
import shutil
import subprocess
import threading
import time
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import settings as settings_mod
from .folders import FolderAccess, FolderError, resolve_scan_roots, within_roots
from .scanner import Scanner, build_groups
from .store import Store

HERE = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(HERE, "static")

AUDIO_MIME = {
    "mp3": "audio/mpeg", "flac": "audio/flac", "m4a": "audio/mp4",
    "aac": "audio/aac", "wav": "audio/wav", "ogg": "audio/ogg",
    "oga": "audio/ogg", "opus": "audio/ogg", "wma": "audio/x-ms-wma",
    "aiff": "audio/aiff", "aif": "audio/aiff", "mp4": "audio/mp4",
    "ape": "audio/x-ape", "wv": "audio/x-wavpack",
}


class Config:
    def __init__(self):
        raw = os.environ.get("MUSIC_DIRS", "/music")
        self.roots = [os.path.realpath(p) for p in raw.split(":") if p.strip()]
        self.data_dir = os.path.realpath(os.environ.get("DATA_DIR", "/data"))
        self.trash_dir = os.path.join(self.data_dir, "trash")
        self.cover_dir = os.path.join(self.data_dir, "covers")
        self.port = int(os.environ.get("PORT", "8080"))
        self.host = os.environ.get("HOST", "0.0.0.0")
        self.token = os.environ.get("AUTH_TOKEN", "").strip()
        os.makedirs(self.trash_dir, exist_ok=True)
        os.makedirs(self.cover_dir, exist_ok=True)


# 1x1 透明 GIF：没有内嵌封面时回这个而不是 404，浏览器才会缓存下来
BLANK_GIF = base64.b64decode(
    "R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7")


def _empty_job() -> dict:
    return {"running": False, "mode": "", "total": 0, "done": 0, "removed": 0,
            "bytes": 0, "failed": [], "failedCount": 0,
            "started_at": None, "finished_at": None, "error": None}


class App:
    def __init__(self, cfg: Config, folders: FolderAccess | None = None):
        self.cfg = cfg
        self.store = Store(os.path.join(cfg.data_dir, "index.db"))
        self.folders = folders or FolderAccess(cfg.roots)
        selected = self.store.get_meta("scan_roots")
        self.scanner = Scanner(self.store, json.loads(selected) if selected else cfg.roots)
        self.job_lock = threading.Lock()
        self.job = _empty_job()
        # 抽封面最多同时跑这么多个 ffmpeg，剩下的排队
        self.cover_slots = threading.Semaphore(2)

    def start_scan(self, roots, full=False):
        if self.scanner.snapshot()["running"]:
            return False
        allowed = self.folders.allowed_roots()
        selected = resolve_scan_roots(roots, allowed)
        if not self.scanner.start(full=full, roots=selected):
            return False
        self.cfg.roots = allowed
        self.store.set_meta("scan_roots", json.dumps(selected))
        return True

    def under_roots(self, path: str) -> bool:
        """所有文件操作都必须先过这一关，防止越权碰到音乐目录之外的东西。"""
        real = os.path.realpath(path)
        return any(real == r or real.startswith(r + os.sep) for r in self.cfg.roots)

    def rel(self, path: str) -> str:
        """相对音乐根目录的短路径 —— 界面上显示绝对路径没法看。"""
        for r in self.cfg.roots:
            if path.startswith(r + os.sep):
                return path[len(r) + 1:]
        return path

    def with_rel(self, obj):
        """递归给所有带 path 的对象补上 rel 字段。"""
        if isinstance(obj, list):
            return [self.with_rel(x) for x in obj]
        if isinstance(obj, dict):
            out = {k: self.with_rel(v) for k, v in obj.items()}
            if isinstance(obj.get("path"), str):
                out["rel"] = self.rel(obj["path"])
            if isinstance(obj.get("orig_path"), str):
                out["rel"] = self.rel(obj["orig_path"])
            return out
        return obj

    # ------------------------------------------------------------ 封面

    def cover(self, tid: int, path: str) -> bytes | None:
        """抽内嵌封面，结果缓存到磁盘。抽不到就缓存一个空文件。

        缓存键带上 mtime，换了文件自然失效。并发也要卡住：一页几百张封面
        同时进来，不限并发就是几百个 ffmpeg 一起起来，机器直接躺平。
        """
        try:
            stamp = int(os.path.getmtime(path))
        except OSError:
            return None
        cached = os.path.join(self.cfg.cover_dir, f"{tid}-{stamp}.jpg")
        with contextlib.suppress(OSError):
            with open(cached, "rb") as fh:
                data = fh.read()
            return data or None            # 空文件 = 这首歌没有内嵌封面

        with self.cover_slots:
            with contextlib.suppress(OSError):   # 等锁期间可能已经被别人抽好了
                with open(cached, "rb") as fh:
                    data = fh.read()
                return data or None
            data = b""
            try:
                r = subprocess.run(
                    ["ffmpeg", "-v", "error", "-nostdin", "-i", path,
                     "-map", "0:v:0?", "-frames:v", "1",
                     "-vf", "scale=128:-1", "-f", "image2", "-vcodec", "mjpeg", "-"],
                    capture_output=True, timeout=20)
                if r.returncode == 0 and r.stdout:
                    data = r.stdout
            except (subprocess.SubprocessError, OSError):
                data = b""
            with contextlib.suppress(OSError):
                tmp = cached + ".part"       # 先写临时文件再改名，别让别人读到半截
                with open(tmp, "wb") as fh:
                    fh.write(data)
                os.replace(tmp, cached)
            return data or None

    # ------------------------------------------------------------ 删除

    # 挪文件的活儿一律异步：一次选中几百上千首，跨设备移动等于完整的复制+删除，
    # 同步做完 HTTP 早就超时了（浏览器和反代都不会等那么久）。
    # 接口收下任务就返回，进度另外查 /api/delete/status。

    def start_delete(self, ids: list[int], permanent: bool) -> bool:
        return self._start_job("permanent" if permanent else "trash", ids)

    def start_trash_job(self, mode: str, ids: list[int]) -> bool:
        """回收站的恢复和清空 —— 同样可能是几千个文件，走同一套后台任务。"""
        if mode == "empty":
            ids = [r["id"] for r in self.store.list_trash()]
        return self._start_job(mode, ids)

    def _start_job(self, mode: str, ids: list[int]) -> bool:
        with self.job_lock:
            if self.job["running"]:
                return False
            self.job = _empty_job()
            self.job.update(running=True, total=len(ids), mode=mode,
                            started_at=time.time())
        threading.Thread(target=self._job_worker, args=(mode, ids),
                         daemon=True).start()
        return True

    def delete_status(self) -> dict:
        with self.job_lock:
            return dict(self.job, failed=list(self.job["failed"]))

    def _job_worker(self, mode: str, ids: list[int]):
        one = {
            "trash": self._trash_one,
            "permanent": self._remove_one,
            "restore": self._restore_one,
            "empty": self._purge_one,
        }[mode]
        try:
            for tid in ids:
                size, error = one(tid)
                with self.job_lock:
                    self.job["done"] += 1
                    if error:
                        self.job["failedCount"] += 1
                        if len(self.job["failed"]) < 50:   # 够看就行，不撑爆响应
                            self.job["failed"].append({"id": tid, "error": error})
                    else:
                        self.job["removed"] += 1
                        self.job["bytes"] += size
        except Exception as exc:                # 后台线程不能把状态卡在 running
            with self.job_lock:
                self.job["error"] = f"{type(exc).__name__}: {exc}"
        finally:
            with self.job_lock:
                self.job["running"] = False
                self.job["finished_at"] = time.time()

    def _trash_one(self, tid: int) -> tuple[int, str | None]:
        """返回 (释放的字节数, 出错原因)。"""
        row = self.store.get(tid)
        if row is None or not self.under_roots(row["path"]):
            return 0, "路径不在音乐目录内"
        src = row["path"]
        if not os.path.exists(src):
            # 文件早就不在了（外面删掉的，或者这批 id 被重复提交了一次）。
            # 只标记不在场，别删索引行 —— 删了会连指纹和配对一起没，
            # 而回收站里可能正躺着这首歌的备份等着恢复。
            self.store.set_present(tid, False)
            return 0, None
        stamp = time.strftime("%Y%m%d-%H%M%S")
        dest = os.path.join(self.cfg.trash_dir,
                            f"{stamp}-{tid}-{os.path.basename(src)}")
        try:
            shutil.move(src, dest)   # 跨设备时 shutil 会自动降级成复制+删除
        except OSError as exc:
            return 0, str(exc)
        self.store.add_trash(tid, src, dest, row["size"], row["title"], row["artist"])
        # 软删除：保留指纹，恢复时不用重新分析
        self.store.set_present(tid, False)
        return row["size"], None

    def _remove_one(self, tid: int) -> tuple[int, str | None]:
        row = self.store.get(tid)
        if row is None or not self.under_roots(row["path"]):
            return 0, "路径不在音乐目录内"
        try:
            os.remove(row["path"])
        except FileNotFoundError:
            pass
        except OSError as exc:
            return 0, str(exc)
        self.store.delete_rows([tid])
        return row["size"], None

    # 这两个都是「先动文件，成了再销回收站记录」。反过来的话，
    # 文件没挪成而记录已经没了，那个文件就成了 trash 目录里谁也找不到的孤儿。

    def _restore_one(self, trash_id: int) -> tuple[int, str | None]:
        row = self.store.get_trash(trash_id)
        if row is None:
            return 0, "回收站里没有这一项"
        dest = row["orig_path"]
        if not self.under_roots(dest):
            return 0, "原路径不在音乐目录内"
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        base, ext = os.path.splitext(dest)
        n = 1
        while os.path.exists(dest):
            dest = f"{base}_{n}{ext}"
            n += 1
        try:
            shutil.move(row["trash_path"], dest)
        except OSError as exc:
            return 0, str(exc)
        if row.get("track_id"):
            in_scope = within_roots(os.path.realpath(dest), self.scanner.roots)
            self.store.set_present(row["track_id"], in_scope, dest)
        self.store.pop_trash([trash_id])
        return row["size"], None

    def _purge_one(self, trash_id: int) -> tuple[int, str | None]:
        """清空回收站：这才是真正的不可恢复，索引记录也一并删掉。"""
        row = self.store.get_trash(trash_id)
        if row is None:
            return 0, "回收站里没有这一项"
        try:
            os.remove(row["trash_path"])
        except FileNotFoundError:
            pass
        except OSError as exc:
            return 0, str(exc)
        self.store.pop_trash([trash_id])
        if row.get("track_id"):
            self.store.delete_rows([row["track_id"]])
        return row["size"], None


def make_handler(app: App):
    cfg = app.cfg

    class Handler(BaseHTTPRequestHandler):
        server_version = "music-dedupe-v2"
        protocol_version = "HTTP/1.1"

        head_only = False

        def log_message(self, fmt, *args):
            if not os.environ.get("QUIET"):
                super().log_message(fmt, *args)

        # -------------------------------------------------- 基础

        def body(self, data: bytes):
            """HEAD 请求只要响应头，不写正文。"""
            if not self.head_only:
                self.wfile.write(data)

        def send_json(self, obj, status=HTTPStatus.OK):
            body = json.dumps(obj, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.body(body)

        def read_json(self) -> dict:
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                return {}
            if n <= 0:
                return {}
            try:
                body = json.loads(self.rfile.read(n) or b"{}")
            except (json.JSONDecodeError, ValueError):
                return {}
            return body if isinstance(body, dict) else {}

        # 下面几个取参数的小工具都不抛异常。地址栏里手敲一个 page=abc
        # 就把请求线程打挂、连接直接断掉，这不叫健壮。

        @staticmethod
        def num(query, key, default, lo=None, hi=None, cast=float):
            try:
                val = cast((query.get(key) or [default])[0])
            except (TypeError, ValueError):
                val = cast(default)
            if lo is not None:
                val = max(lo, val)
            if hi is not None:
                val = min(hi, val)
            return val

        @staticmethod
        def id_list(body) -> list[int] | None:
            """把请求里的 ids 收成整数列表；格式不对返回 None。"""
            raw = body.get("ids")
            if not isinstance(raw, list):
                return None
            out = []
            for x in raw:
                if isinstance(x, bool) or not isinstance(x, (int, float, str)):
                    return None
                try:
                    out.append(int(x))
                except (TypeError, ValueError):
                    return None
            return out

        def authorized(self, query) -> bool:
            if not cfg.token:
                return True
            given = (self.headers.get("X-Auth-Token")
                     or (query.get("token") or [""])[0])
            return given == cfg.token

        # -------------------------------------------------- 路由

        def do_HEAD(self):
            self.head_only = True
            try:
                self.do_GET()
            finally:
                self.head_only = False

        def do_GET(self):
            self.guard(self.route_get)

        def do_POST(self):
            self.guard(self.route_post)

        def guard(self, route):
            """兜住路由里的任何意外。

            以前一抛异常就是连接直接断（浏览器只看到网络错误，日志里一坨栈），
            至少得给个 500 和一句人话。详细信息只记服务端日志，不返回给客户端。
            """
            try:
                route()
            except (BrokenPipeError, ConnectionResetError):
                pass                        # 客户端自己走了，正常现象
            except FolderError as exc:
                self.send_json({"error": str(exc)}, exc.status)
            except Exception as exc:
                self.log_error("%s: %s", type(exc).__name__, exc)
                with contextlib.suppress(OSError):
                    self.send_json({"error": "服务端内部错误"},
                                   HTTPStatus.INTERNAL_SERVER_ERROR)

        def route_get(self):
            parsed = urllib.parse.urlparse(self.path)
            path = posixpath.normpath(urllib.parse.unquote(parsed.path))
            query = urllib.parse.parse_qs(parsed.query)

            if path.startswith("/api/") and not self.authorized(query):
                return self.send_json({"error": "未授权"}, HTTPStatus.UNAUTHORIZED)

            if path in ("/", "/index.html"):
                return self.serve_static("index.html")
            if path.startswith("/static/"):
                return self.serve_static(path[len("/static/"):])

            if path == "/api/config":
                return self.send_json({
                    "roots": app.scanner.roots,
                    "folderPicker": "fnos" if app.folders.provider else "local",
                    "dataDir": cfg.data_dir,
                    "authRequired": bool(cfg.token),
                    "cpuCount": os.cpu_count() or 0,
                })

            if path == "/api/settings":
                return self.send_json({
                    "schema": settings_mod.SCHEMA,
                    "values": settings_mod.load(app.store),
                })

            if path == "/api/status":
                s = app.scanner.snapshot()
                s["stats"] = app.store.stats()
                return self.send_json(s)

            if path == "/api/folders":
                folders = app.folders.browse((query.get("path") or [""])[0], app.scanner.roots)
                cfg.roots = folders["allowedRoots"]
                return self.send_json(folders)

            if path == "/api/groups":
                saved = settings_mod.load(app.store)
                th = self.num(query, "threshold", saved["threshold"],
                              lo=0.0, hi=float(saved["ceiling"]))
                groups = build_groups(app.store, th, sort=(query.get("sort") or ["newest"])[0])
                # 大库能有几千组、几万个条目，一次全塞给浏览器它就卡死了；
                # 扫描期间前端还每 4 秒拉一次，那是几 MB 的来回。
                page = self.num(query, "page", 1, lo=1, cast=int)
                size = self.num(query, "size", 200, lo=1, hi=1000, cast=int)
                window = groups[(page - 1) * size: page * size]
                return self.send_json({
                    "threshold": th,
                    "groups": app.with_rel(window),
                    "page": page, "size": size,
                    "totalGroups": len(groups),
                    "totalWasted": sum(g["wasted"] for g in groups),
                    "totalDupes": sum(g["count"] - 1 for g in groups),
                })

            if path == "/api/tracks":
                return self.send_json(app.with_rel(app.store.list_tracks(
                    q=(query.get("q") or [""])[0],
                    sort=(query.get("sort") or ["path"])[0],
                    page=self.num(query, "page", 1, lo=1, cast=int),
                    size=self.num(query, "size", 100, lo=1, hi=500, cast=int),
                )))

            if path == "/api/trash":
                return self.send_json({"items": app.with_rel(app.store.list_trash())})

            if path == "/api/delete/status":
                return self.send_json(app.delete_status())

            m = re.fullmatch(r"/api/track/(\d+)/(stream|cover)", path)
            if m:
                tid, kind = int(m.group(1)), m.group(2)
                return (self.serve_audio(tid) if kind == "stream"
                        else self.serve_cover(tid))

            self.send_error(HTTPStatus.NOT_FOUND)

        def route_post(self):
            parsed = urllib.parse.urlparse(self.path)
            path = posixpath.normpath(urllib.parse.unquote(parsed.path))
            query = urllib.parse.parse_qs(parsed.query)

            if not self.authorized(query):
                return self.send_json({"error": "未授权"}, HTTPStatus.UNAUTHORIZED)

            body = self.read_json()

            if path == "/api/scan":
                ok = app.start_scan(roots=body.get("roots", app.scanner.roots), full=bool(body.get("full")))
                return self.send_json({"started": ok} if ok
                                      else {"started": False, "error": "已经在扫描中"})

            if path == "/api/rematch":
                ok = app.scanner.rematch()
                return self.send_json({"started": ok} if ok
                                      else {"started": False, "error": "已经在扫描中"})

            if path == "/api/settings":
                values, changed = settings_mod.save(app.store, body.get("values") or {})
                # 告诉前端这次改动的代价，由它决定提示什么
                return self.send_json({
                    "values": values,
                    "changed": sorted(changed),
                    "needRematch": "match" in changed,
                    "needRescan": "analyze" in changed,
                })

            if path == "/api/scan/stop":
                app.scanner.stop()
                return self.send_json({"ok": True})

            if path == "/api/delete":
                ids = self.id_list(body)
                if ids is None:
                    return self.send_json({"error": "ids 必须是一组数字"},
                                          HTTPStatus.BAD_REQUEST)
                if not ids:
                    return self.send_json({"error": "没有选中任何歌曲"},
                                          HTTPStatus.BAD_REQUEST)
                permanent = body.get("mode") == "permanent"
                if not app.start_delete(ids, permanent):
                    return self.send_json(
                        {"started": False, "error": "上一批删除还没做完"},
                        HTTPStatus.CONFLICT)
                # 提交即返回，别让客户端等着删完
                return self.send_json(
                    {"started": True, "total": len(ids),
                     "mode": "permanent" if permanent else "trash"},
                    HTTPStatus.ACCEPTED)

            if path == "/api/trash/restore":
                ids = self.id_list(body)
                if ids is None:
                    return self.send_json({"error": "ids 必须是一组数字"},
                                          HTTPStatus.BAD_REQUEST)
                if not app.start_trash_job("restore", ids):
                    return self.send_json({"started": False, "error": "上一批还没做完"},
                                          HTTPStatus.CONFLICT)
                return self.send_json({"started": True, "total": len(ids)},
                                      HTTPStatus.ACCEPTED)

            if path == "/api/trash/empty":
                if not app.start_trash_job("empty", []):
                    return self.send_json({"started": False, "error": "上一批还没做完"},
                                          HTTPStatus.CONFLICT)
                return self.send_json({"started": True}, HTTPStatus.ACCEPTED)

            self.send_error(HTTPStatus.NOT_FOUND)

        # -------------------------------------------------- 静态 & 媒体

        def serve_static(self, rel: str):
            rel = rel.lstrip("/")
            full = os.path.realpath(os.path.join(STATIC, rel))
            if not full.startswith(STATIC + os.sep) or not os.path.isfile(full):
                return self.send_error(HTTPStatus.NOT_FOUND)
            ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
            with open(full, "rb") as fh:
                data = fh.read()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", f"{ctype}; charset=utf-8"
                             if ctype.startswith("text/") else ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.body(data)

        def serve_audio(self, tid: int):
            """带 Range 支持，否则浏览器里拖不动进度条。"""
            path = app.store.get_path(tid)
            if not path or not app.under_roots(path) or not os.path.isfile(path):
                return self.send_error(HTTPStatus.NOT_FOUND)

            size = os.path.getsize(path)
            ext = os.path.splitext(path)[1][1:].lower()
            ctype = AUDIO_MIME.get(ext, "application/octet-stream")

            start, end = 0, size - 1
            rng = self.headers.get("Range")
            partial = False
            if rng:
                m = re.fullmatch(r"bytes=(\d*)-(\d*)", rng.strip())
                if m:
                    a, b = m.group(1), m.group(2)
                    if a:
                        start = int(a)
                        end = min(int(b), size - 1) if b else size - 1
                    elif b:                      # bytes=-N 表示最后 N 字节
                        start = max(0, size - int(b))
                    if start >= size or start > end:
                        self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                        self.send_header("Content-Range", f"bytes */{size}")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    partial = True

            length = end - start + 1
            self.send_response(HTTPStatus.PARTIAL_CONTENT if partial else HTTPStatus.OK)
            self.send_header("Content-Type", ctype)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(length))
            if partial:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.end_headers()

            if self.head_only:
                return
            with open(path, "rb") as fh:
                fh.seek(start)
                left = length
                while left > 0:
                    chunk = fh.read(min(1 << 16, left))
                    if not chunk:
                        break
                    try:
                        self.wfile.write(chunk)
                    except (BrokenPipeError, ConnectionResetError):
                        return       # 用户切歌了，正常现象
                    left -= len(chunk)

        def serve_cover(self, tid: int):
            """按需从文件里抽内嵌封面，抽不到就回一张空图。

            结果一定要落盘缓存：分组页每 4 秒整体重渲染一次，没缓存的话
            每一轮都要为每首歌重开一个 ffmpeg，纯粹在跟扫描抢 CPU。
            «抽不到» 也要缓存，而且不能用 404 —— 404 浏览器不缓存，
            没有内嵌封面的曲目会被反复地问、反复地白跑一遍 ffmpeg。
            """
            path = app.store.get_path(tid)
            if not path or not app.under_roots(path) or not os.path.isfile(path):
                return self.send_error(HTTPStatus.NOT_FOUND)

            data = app.cover(tid, path)
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "image/jpeg" if data else "image/gif")
            self.send_header("Content-Length", str(len(data or BLANK_GIF)))
            self.send_header("Cache-Control", "max-age=86400")
            self.end_headers()
            self.body(data or BLANK_GIF)

    return Handler


def warn_if_data_not_mounted(cfg: Config):
    """数据目录没挂出来的话，索引会随容器一起消失 —— 必须在开扫之前就说清楚。

    判断依据是设备号：宿主挂进来的目录（bind mount 或 volume）跟容器根文件系统
    不在同一个设备上。扫两万首要一个多小时，等升级容器时才发现索引没了就太晚了。
    """
    if not os.path.exists("/.dockerenv"):
        return                       # 不在容器里，用户自己管路径
    try:
        if os.stat(cfg.data_dir).st_dev == os.stat("/").st_dev:
            print("", flush=True)
            print("=" * 68, flush=True)
            print(f"  警告：{cfg.data_dir} 没有挂载到宿主机。", flush=True)
            print("  索引和回收站会随容器一起消失 —— 重建容器时前功尽弃。", flush=True)
            print("  请加上挂载，例如：  -v ./data:/data", flush=True)
            print("=" * 68, flush=True)
            print("", flush=True)
    except OSError:
        pass


def main():
    cfg = Config()
    for tool in ("ffmpeg", "ffprobe"):
        if shutil.which(tool) is None:
            raise SystemExit(f"找不到 {tool}，请确认镜像里装了 ffmpeg")

    missing = [r for r in cfg.roots if not os.path.isdir(r)]
    if missing:
        print(f"警告：音乐目录不存在 {missing}，请检查挂载", flush=True)

    warn_if_data_not_mounted(cfg)

    app = App(cfg)
    httpd = ThreadingHTTPServer((cfg.host, cfg.port), make_handler(app))
    httpd.daemon_threads = True
    print(f"music-dedupe 已启动 → http://{cfg.host}:{cfg.port}", flush=True)
    print(f"  音乐目录: {cfg.roots}", flush=True)
    print(f"  数据目录: {cfg.data_dir}", flush=True)
    print(f"  回收站: {cfg.trash_dir}（页面上也可以选择永久删除，不进回收站）",
          flush=True)
    if os.environ.get("SCAN_ON_START", "").lower() in ("1", "true", "yes"):
        try:
            app.start_scan(app.scanner.roots)
        except FolderError as exc:
            print(f"跳过自动扫描：{exc}", flush=True)
    with contextlib.suppress(KeyboardInterrupt):
        httpd.serve_forever()


if __name__ == "__main__":
    main()
