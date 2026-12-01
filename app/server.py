"""HTTP 服务：静态页面 + JSON API + 音频流。

HTTP 服务使用 Python 标准库。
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

from . import engine
from . import settings as settings_mod
from .folders import FolderAccess, FolderError, resolve_scan_roots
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
        self.cover_dir = os.path.join(self.data_dir, "covers")
        self.port = int(os.environ.get("PORT", "8080"))
        self.host = os.environ.get("HOST", "0.0.0.0")
        self.token = os.environ.get("AUTH_TOKEN", "").strip()
        os.makedirs(self.cover_dir, exist_ok=True)


# 1x1 透明 GIF：没有内嵌封面时回这个而不是 404，浏览器才会缓存下来
BLANK_GIF = base64.b64decode(
    "R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7")

LOG_LEVELS = ("", "operation", "warning", "error")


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
        except OSError as exc:
            self.store.log(f"无法读取封面文件信息：{exc}", level="error", path=path)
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
                # 没有内嵌封面的歌曲属于正常情况，FFmpeg 会返回无输出流。
                if (r.returncode or r.stderr) and b"does not contain any stream" not in r.stderr:
                    self.store.log(
                        engine.tool_diagnostic(f"提取封面：ffmpeg 退出码 {r.returncode}", r.stderr),
                        level="warning", path=path)
            except subprocess.TimeoutExpired as exc:
                self.store.log(engine.tool_diagnostic("提取封面：ffmpeg 执行超时", exc.stderr or b""),
                               level="warning", path=path)
            except (subprocess.SubprocessError, OSError) as exc:
                self.store.log(f"提取封面失败：{exc}", level="warning", path=path)
            try:
                tmp = cached + ".part"       # 先写临时文件再改名，别让别人读到半截
                with open(tmp, "wb") as fh:
                    fh.write(data)
                os.replace(tmp, cached)
            except OSError as exc:
                self.store.log(f"保存封面缓存失败：{exc}", level="error", path=path)
            return data or None

    # ------------------------------------------------------------ 删除

    def start_delete(self, ids: list[int]) -> bool:
        with self.job_lock:
            if self.job["running"]:
                return False
            self.job = _empty_job()
            self.job.update(running=True, total=len(ids), mode="permanent",
                            started_at=time.time())
        threading.Thread(target=self._delete_worker, args=(ids,), daemon=True).start()
        return True

    def delete_status(self) -> dict:
        with self.job_lock:
            return dict(self.job, failed=list(self.job["failed"]))

    def _delete_worker(self, ids: list[int]):
        try:
            for tid in ids:
                size, error = self._remove_one(tid)
                if error:
                    self.store.log(f"永久删除失败：{error}", level="error", path=self.store.get_path(tid))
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
            error = f"{type(exc).__name__}: {exc}"
            self.store.log(f"永久删除中断：{error}", level="error")
            with self.job_lock:
                self.job["error"] = error
        finally:
            with self.job_lock:
                self.store.log(f"永久删除任务结束：成功 {self.job['removed']} / {len(ids)} 项")
                self.job["running"] = False
                self.job["finished_at"] = time.time()

    def _remove_one(self, tid: int) -> tuple[int, str | None]:
        row = self.store.get(tid)
        if row is None or not self.under_roots(row["path"]):
            return 0, "路径不在音乐目录内"
        size, message = row["size"], "永久删除"
        try:
            os.remove(row["path"])
        except FileNotFoundError:
            size, message = 0, "源文件已不存在，清理索引"
        except OSError as exc:
            return 0, str(exc)
        self.store.delete_rows([tid])
        self.store.log(message, path=row["path"])
        return size, None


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
            encodings = self.headers.get_all("Transfer-Encoding", [])
            length = self.headers.get("Content-Length")
            if encodings:
                if [value.strip().lower() for value in encodings] != ["chunked"] or length is not None:
                    raise ValueError("unsupported request framing")
                raw = self.read_chunked()
            else:
                size = int(length or 0)
                if size < 0:
                    raise ValueError("negative content length")
                raw = self.rfile.read(size)
                if len(raw) != size:
                    raise ValueError("incomplete request body")
            try:
                body = json.loads(raw or b"{}")
            except ValueError:
                return {}
            return body if isinstance(body, dict) else {}

        def read_chunked(self) -> bytes:
            body = bytearray()
            while True:
                header = self.rfile.readline(65536)
                digits = header[:-2].partition(b";")[0].rstrip(b" \t")
                if not header.endswith(b"\r\n") or not re.fullmatch(rb"[0-9A-Fa-f]+", digits):
                    raise ValueError("invalid chunk length")
                size = int(digits, 16)
                if not size:
                    break
                chunk = self.rfile.read(size)
                if len(chunk) != size or self.rfile.read(2) != b"\r\n":
                    raise ValueError("incomplete chunk")
                body.extend(chunk)

            # 读完可选尾字段，避免 HTTP 长连接把它们当成下一条请求。
            while (line := self.rfile.readline(65536)) != b"\r\n":
                if not line.endswith(b"\r\n"):
                    raise ValueError("incomplete chunk trailers")
            return bytes(body)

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
            给客户端返回通用错误，管理员可在日志页查看详细信息。
            """
            try:
                route()
            except (BrokenPipeError, ConnectionResetError):
                pass                        # 客户端自己走了，正常现象
            except FolderError as exc:
                if exc.status >= 403:
                    app.store.log(str(exc), level="error")
                self.send_json({"error": str(exc)}, exc.status)
            except Exception as exc:
                self.log_error("%s: %s", type(exc).__name__, exc)
                path = urllib.parse.urlsplit(self.path).path
                if path.startswith("/api/"):
                    app.store.log(f"{self.command} {path}：{type(exc).__name__}: {exc}", level="error")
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

            if path in ("/api/tracks", "/api/tracks/failed"):
                return self.send_json(app.with_rel(app.store.list_tracks(
                    q=(query.get("q") or [""])[0],
                    sort=(query.get("sort") or ["path"])[0],
                    page=self.num(query, "page", 1, lo=1, cast=int),
                    size=self.num(query, "size", 100, lo=1, hi=500, cast=int),
                    failed_only=path == "/api/tracks/failed",
                )))

            if path == "/api/logs":
                level = (query.get("level") or [""])[0]
                if level not in LOG_LEVELS:
                    return self.send_json({"error": "无效的日志类型"}, HTTPStatus.BAD_REQUEST)
                return self.send_json(app.store.list_logs(
                    level, self.num(query, "page", 1, lo=1, cast=int),
                    self.num(query, "size", 50, lo=1, hi=200, cast=int)))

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

            try:
                body = self.read_json()
            except (ValueError, OverflowError):
                self.close_connection = True
                return self.send_json({"error": "请求体传输格式无效"}, HTTPStatus.BAD_REQUEST)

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

            if path == "/api/logs/delete":
                ids = self.id_list(body)
                if not ids:
                    return self.send_json({"error": "请选择要删除的日志"}, HTTPStatus.BAD_REQUEST)
                app.store.delete_logs(ids)
                return self.send_json({"ok": True})

            if path == "/api/logs/clear":
                level = body.get("level")
                if level not in LOG_LEVELS:
                    return self.send_json({"error": "无效的日志类型"}, HTTPStatus.BAD_REQUEST)
                app.store.clear_logs(level)
                return self.send_json({"ok": True})

            if path == "/api/delete":
                ids = self.id_list(body)
                if ids is None:
                    return self.send_json({"error": "ids 必须是一组数字"},
                                          HTTPStatus.BAD_REQUEST)
                if not ids:
                    return self.send_json({"error": "没有选中任何歌曲"},
                                          HTTPStatus.BAD_REQUEST)
                # 旧页面或客户端的移入回收站请求不能变成永久删除。
                if body.get("mode") != "permanent":
                    return self.send_json({"error": "当前版本只支持永久删除，请刷新页面后确认。"},
                                          HTTPStatus.BAD_REQUEST)
                if not app.start_delete(ids):
                    return self.send_json(
                        {"started": False, "error": "上一批删除还没做完"},
                        HTTPStatus.CONFLICT)
                # 提交即返回，别让客户端等着删完
                return self.send_json(
                    {"started": True, "total": len(ids), "mode": "permanent"},
                    HTTPStatus.ACCEPTED)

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


def main():
    cfg = Config()
    for tool in ("ffmpeg", "ffprobe"):
        if shutil.which(tool) is None:
            raise SystemExit(f"找不到 {tool}，请安装 FFmpeg 并确认它在 PATH 中")

    missing = [r for r in cfg.roots if not os.path.isdir(r)]
    if missing:
        print(f"警告：音乐目录不存在 {missing}，请检查 MUSIC_DIRS", flush=True)

    app = App(cfg)
    httpd = ThreadingHTTPServer((cfg.host, cfg.port), make_handler(app))
    httpd.daemon_threads = True
    print(f"music-dedupe 已启动 → http://{cfg.host}:{cfg.port}", flush=True)
    print(f"  音乐目录: {cfg.roots}", flush=True)
    print(f"  数据目录: {cfg.data_dir}", flush=True)
    if os.environ.get("SCAN_ON_START", "").lower() in ("1", "true", "yes"):
        try:
            app.start_scan(app.scanner.roots)
        except FolderError as exc:
            print(f"跳过自动扫描：{exc}", flush=True)
    with contextlib.suppress(KeyboardInterrupt):
        httpd.serve_forever()


if __name__ == "__main__":
    main()
