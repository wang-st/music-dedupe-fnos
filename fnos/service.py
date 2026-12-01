"""飞牛原生应用生命周期与桌面网关，不依赖额外 Web 框架。"""

from __future__ import annotations

import contextlib
import http.client
import json
import os
import signal
import socket
import socketserver
import subprocess
import sys
import threading
import time
import urllib.parse
from pathlib import Path

PREFIX = "/app/musicdedupe"
API_SOCKET = "/var/run/trim_open_gateway_apiscope.socket"


class Paths:
    def __init__(self):
        self.target = Path(os.environ["TRIM_APPDEST"])
        self.var = Path(os.environ["TRIM_PKGVAR"])
        self.shared = Path(os.environ["TRIM_DATA_SHARE_PATHS"].split(":")[0])
        self.config = self.shared / "settings.json"
        self.venv = self.var / "venv"
        self.pid = self.var / "service.pid"
        self.log = self.var / "service.log"
        self.socket = self.target / "app.sock"
        self.runtime = self.target / "runtime"


def main():
    actions = {
        "install": install, "configure": configure,
        "start": start, "stop": stop, "status": status, "serve": serve,
    }
    if len(sys.argv) != 2 or sys.argv[1] not in actions:
        return 1
    action = sys.argv[1]
    try:
        paths = Paths()
        paths.var.mkdir(parents=True, exist_ok=True)
        paths.shared.mkdir(parents=True, exist_ok=True)
        return actions[action](paths) or 0
    except Exception as exc:
        log_lifecycle_error(action, exc)
        return 1


def log_lifecycle_error(action, exc):
    message = (f"{time.strftime('%Y-%m-%d %H:%M:%S')} 音乐去重 [{action}] "
               f"{type(exc).__name__}: {exc}")
    print(message, file=sys.stderr, flush=True)
    paths = set()
    if temporary := os.environ.get("TRIM_TEMP_LOGFILE"):
        paths.add(Path(temporary))
    # serve 的 stderr 已经由 start 重定向到 service.log。
    if action != "serve" and (var := os.environ.get("TRIM_PKGVAR")):
        paths.add(Path(var) / "service.log")
    for path in paths:
        with contextlib.suppress(OSError), path.open("a", encoding="utf-8") as fh:
            fh.write(message + "\n")


def configure(paths):
    current = json.loads(paths.config.read_text()) if paths.config.exists() else {}
    raw = os.environ.get("wizard_music_dirs", "").strip()  # noqa: SIM112 — fnOS 按向导 field 原名注入。
    if raw:
        roots = list(dict.fromkeys(str(Path(p.strip())) for p in raw.split(":") if p.strip()))
        if not roots or any(not Path(p).is_absolute() for p in roots):
            raise ValueError("音乐目录必须使用绝对路径，多个目录用英文冒号分隔。")
        current["roots"] = roots
    current.setdefault("roots", [])
    current.setdefault("data_dir", str(paths.shared / "data"))
    paths.config.write_text(json.dumps(current, ensure_ascii=False, indent=2) + "\n")
    return 0


def install(paths):
    configure(paths)
    if sys.version_info[:2] != (3, 12):
        raise RuntimeError("原生包需要飞牛 Python 3.12，与包内 NumPy 轮子对应。")
    python = paths.venv / "bin/python"
    if not python.exists():
        run_install_step("创建 Python 虚拟环境", [sys.executable, "-m", "venv", str(paths.venv)])
    run_install_step("安装离线依赖", [
        str(python), "-m", "pip", "install", "--no-index", "--disable-pip-version-check",
        "--find-links", str(paths.runtime / "wheels"),
        "-r", str(paths.runtime / "requirements.txt"),
    ])
    run_install_step("导入 NumPy", [str(python), "-c", "import numpy"])
    for name in ("ffmpeg", "ffprobe"):
        run_install_step(f"检查 {name}", [str(paths.runtime / "bin" / name), "-version"])


def run_install_step(step, command):
    try:
        subprocess.run(command, check=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                       text=True, encoding="utf-8", errors="replace")
    except subprocess.CalledProcessError as exc:
        output = exc.stdout[-4096:].strip()
        message = f"{step}失败（退出码 {exc.returncode}）"
        raise RuntimeError(f"{message}\n{output}" if output else message) from exc
    except OSError as exc:
        raise RuntimeError(f"{step}失败：{exc}") from exc


def running_pid(paths):
    try:
        pid = int(paths.pid.read_text().strip())
        proc = Path(f"/proc/{pid}")
        args = (proc / "cmdline").read_bytes().split(b"\0")
        if os.fsencode(paths.target / "service.py") not in args or b"serve" not in args:
            return None
        return pid
    except (OSError, ValueError):
        return None


def start(paths):
    if running_pid(paths):
        return
    python = paths.venv / "bin/python"
    if not python.exists():
        raise RuntimeError("离线依赖尚未安装成功，请查看安装日志。")
    paths.socket.unlink(missing_ok=True)
    with paths.log.open("a") as log:
        process = subprocess.Popen(
            [str(python), str(paths.target / "service.py"), "serve"],
            cwd=paths.target, stdout=log, stderr=log, start_new_session=True,
        )
    paths.pid.write_text(str(process.pid) + "\n")
    for _ in range(100):
        if (code := process.poll()) is not None:
            paths.pid.unlink(missing_ok=True)
            raise RuntimeError(f"服务进程在启动时退出（退出码 {code}），请查看 {paths.log}")
        if paths.socket.is_socket():
            return
        time.sleep(0.1)
    stop(paths)
    raise RuntimeError(f"启动超时，请查看 {paths.log}")


def stop(paths):
    if pid := running_pid(paths):
        with contextlib.suppress(ProcessLookupError):
            # FFmpeg 与主进程属于同一进程组，停止服务时一并结束解码。
            os.killpg(pid, signal.SIGTERM)
        for _ in range(100):
            if running_pid(paths) is None:
                break
            time.sleep(0.1)
        else:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(pid, signal.SIGKILL)
    paths.pid.unlink(missing_ok=True)
    paths.socket.unlink(missing_ok=True)


def status(paths):
    return 0 if running_pid(paths) and paths.socket.is_socket() else 3


def make_gateway_handler(app):
    from app.server import make_handler

    class GatewayHandler(make_handler(app)):
        def address_string(self):
            return "fnOS"

        def guard(self, route):
            if self.headers.get("X-Trim-Isadmin", "").lower() != "true":
                self.close_connection = True
                return self.send_json({"error": "仅飞牛管理员可以使用音乐去重"}, 403)
            parsed = urllib.parse.urlsplit(self.path)
            if parsed.path == PREFIX or parsed.path.startswith(PREFIX + "/"):
                path = parsed.path[len(PREFIX):] or "/"
                self.path = urllib.parse.urlunsplit(("", "", path, parsed.query, ""))
            super().guard(route)

    return GatewayHandler


class GatewayServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True


class ApiConnection(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(API_SOCKET)


def fnos_query(method, data=None):
    token = os.environ.get("TRIM_API_TOKEN", "")
    if not token:
        raise RuntimeError("飞牛目录授权接口尚未就绪，请更新安装应用后重新启用。")
    body = json.dumps({"reqId": str(time.time_ns()), "req": method,
                       "appName": "musicdedupe", "data": data or {}})
    with contextlib.closing(ApiConnection("localhost", timeout=5)) as connection:
        connection.request("POST", "/api/v1/trimapp", body=body, headers={
            "Content-Type": "application/json", "Authorization": "Bearer " + token,
        })
        response = connection.getresponse()
        result = json.loads(response.read())
    if response.status != 200 or result.get("code") != 0:
        raise RuntimeError(result.get("msg") or "无法查询飞牛目录授权，请重新启用应用。")
    if not isinstance(result.get("data"), dict):
        raise RuntimeError("飞牛目录接口返回的数据格式不正确。")
    return result["data"]


def shared_folders():
    paths = fnos_query("trim.file.getSharedAccessibleFolders").get("paths")
    if not isinstance(paths, list) or any(not isinstance(p, str) or not os.path.isabs(p) for p in paths):
        raise RuntimeError("飞牛目录授权接口返回的路径格式不正确。")
    return paths


def semantic_paths(paths):
    try:
        data = fnos_query("trim.file.convertPath", {"path": paths, "language": "zh-CN"})
    except (OSError, RuntimeError) as exc:
        print(f"飞牛目录路径转换失败：{exc}", file=sys.stderr, flush=True)
        return {}
    return {item["path"]: item["semanticPath"] for item in data.get("result", [])}


def serve(paths):
    settings = json.loads(paths.config.read_text())
    os.environ.update({
        "MUSIC_DIRS": ":".join(settings["roots"]), "DATA_DIR": settings["data_dir"],
        "PATH": str(paths.runtime / "bin") + os.pathsep + os.environ.get("PATH", ""),
        "AUTH_TOKEN": "", "QUIET": "1", "SCAN_ON_START": "0",
        "PYTHONUNBUFFERED": "1",
    })
    sys.path.insert(0, str(paths.target / "backend"))
    from app.folders import FolderAccess
    from app.server import App, Config

    app = App(Config(), folders=FolderAccess([], provider=shared_folders, labels=semantic_paths))
    with GatewayServer(str(paths.socket), make_gateway_handler(app)) as httpd:
        # 网关进程与应用包用户不同，需允许网关连接；服务仅监听本机 Unix Socket。
        paths.socket.chmod(0o666)

        def shutdown(_signum, _frame):
            app.scanner.stop()
            threading.Thread(target=httpd.shutdown, daemon=True).start()

        signal.signal(signal.SIGTERM, shutdown)
        signal.signal(signal.SIGINT, shutdown)
        print(f"音乐去重已启动：{PREFIX}；音乐目录：{settings['roots']}", flush=True)
        try:
            httpd.serve_forever()
        finally:
            paths.socket.unlink(missing_ok=True)


if __name__ == "__main__":
    raise SystemExit(main())
