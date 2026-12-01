"""飞牛原生目录配置和 Unix Socket 网关的真实请求验证。"""

from __future__ import annotations

import http.client
import json
import socket
import socketserver
import sys
import tempfile
import threading
import time
from contextlib import closing
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import pytest

from app.folders import FolderAccess, FolderError, resolve_scan_roots
from app.server import App, Config
from fnos import service as native_service
from fnos.service import (
    PREFIX,
    GatewayServer,
    Paths,
    configure,
    make_gateway_handler,
)


@pytest.fixture
def native_paths(tmp_path, monkeypatch):
    for key, name in (("TRIM_APPDEST", "target"), ("TRIM_PKGVAR", "var"),
                      ("TRIM_PKGETC", "etc"), ("TRIM_DATA_SHARE_PATHS", "shared")):
        path = tmp_path / name
        path.mkdir()
        monkeypatch.setenv(key, str(path))
    return Paths()


def test_native_configuration_survives_upgrade(native_paths, monkeypatch):
    monkeypatch.setenv("wizard_music_dirs", "/vol1/音乐:/vol2/下载:/vol1/音乐")
    configure(native_paths)
    saved = json.loads(native_paths.config.read_text())
    assert saved["roots"] == ["/vol1/音乐", "/vol2/下载"]
    assert saved["data_dir"] == str(native_paths.shared / "data")
    monkeypatch.delenv("wizard_music_dirs")
    configure(native_paths)
    assert json.loads(native_paths.config.read_text()) == saved


@pytest.mark.parametrize("value", ["音乐", "/vol1/音乐:下载"])
def test_native_configuration_requires_absolute_roots(native_paths, monkeypatch, value):
    monkeypatch.setenv("wizard_music_dirs", value)
    with pytest.raises(ValueError):
        configure(native_paths)
    assert not native_paths.config.exists()


@pytest.fixture
def native_gateway(tmp_path, monkeypatch):
    music = tmp_path / "music"
    music.mkdir()
    monkeypatch.setenv("MUSIC_DIRS", str(music))
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("QUIET", "1")
    monkeypatch.delenv("AUTH_TOKEN", raising=False)
    app = App(Config())
    # macOS 的 pytest 临时目录可能超过 Unix Socket 路径长度限制。
    with tempfile.TemporaryDirectory(prefix="md-fnos-", dir="/tmp") as folder:
        path = str(Path(folder) / "app.sock")
        server = GatewayServer(path, make_gateway_handler(app))
        with server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            yield app, music, path
            server.shutdown()
            thread.join()


def test_music_directory_check_reads_directories(tmp_path):
    assert resolve_scan_roots([str(tmp_path)], [str(tmp_path)]) == [str(tmp_path)]
    file = tmp_path / "not-a-directory"
    file.write_bytes(b"music")
    with pytest.raises(FolderError, match="访问权限"):
        resolve_scan_roots([str(file)], [str(tmp_path)])


def test_native_installs_without_music_directory(native_paths, monkeypatch):
    monkeypatch.delenv("wizard_music_dirs", raising=False)
    configure(native_paths)
    assert json.loads(native_paths.config.read_text())["roots"] == []


def test_install_step_reports_subprocess_output():
    command = [sys.executable, "-c", "import sys; sys.exit('依赖无法加载')"]
    with pytest.raises(RuntimeError, match=r"检查 ffprobe失败（退出码 1）\n依赖无法加载"):
        native_service.run_install_step("检查 ffprobe", command)


def test_service_start_failure_keeps_output_and_exit_code(native_paths, tmp_path, monkeypatch):
    python = native_paths.venv / "bin/python"
    python.parent.mkdir(parents=True)
    python.symlink_to(sys.executable)
    (native_paths.target / "service.py").write_text("import sys\nprint('启动诊断')\nsys.exit(7)\n")
    installer_log = tmp_path / "install.log"
    monkeypatch.setenv("TRIM_TEMP_LOGFILE", str(installer_log))
    monkeypatch.setattr(sys, "argv", ["service.py", "start"])

    assert native_service.main() == 1
    service_log = native_paths.log.read_text()
    assert "启动诊断" in service_log
    assert "[start]" in service_log and "退出码 7" in service_log
    assert "退出码 7" in installer_log.read_text()


class UnixConnection(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost", timeout=5)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


def request(socket_path, url, method="GET", headers=None, body=None):
    with closing(UnixConnection(socket_path)) as conn:
        conn.request(method, url, body=body, headers=headers or {})
        response = conn.getresponse()
        return response.status, response.read()


@pytest.mark.parametrize("headers", [{}, {"X-Trim-Isadmin": "false"}])
def test_gateway_requires_nas_administrator(native_gateway, headers):
    path = native_gateway[2]
    assert request(path, PREFIX + "/api/config", headers=headers)[0] == 403
    assert request(path, PREFIX + "/api/scan", "POST", headers=headers)[0] == 403
    assert request(path, PREFIX + "/api/logs", headers=headers)[0] == 403
    assert request(path, PREFIX + "/api/logs/clear", "POST", headers=headers)[0] == 403


def test_gateway_prefix_supports_page_queries_and_post(native_gateway):
    app, music, path = native_gateway
    headers = {"X-Trim-Isadmin": "true", "Content-Type": "application/json"}
    status, html = request(path, PREFIX, headers=headers)
    assert status == 200 and b"APP_BASE" in html
    status, body = request(path, PREFIX + "/api/config", headers=headers)
    assert status == 200 and json.loads(body)["roots"] == [str(music)]
    assert request(path, "/api/config", headers=headers)[0] == 200
    status, body = request(path, PREFIX + "/api/settings", "POST", headers,
                           json.dumps({"values": {"jobs": 2}}))
    assert status == 200 and json.loads(body)["values"]["jobs"] == 2
    status, body = request(path, PREFIX + "/api/logs?level=operation", headers=headers)
    assert status == 200 and json.loads(body)["total"] == 1
    status, body = request(path, PREFIX + "/api/groups?sort=newest&size=1", headers=headers)
    assert status == 200 and json.loads(body)["size"] == 1
    assert not app.scanner.snapshot()["running"]


@pytest.mark.parametrize("chunked", [False, True])
def test_gateway_can_permanently_delete_failed_track(native_gateway, chunked):
    app, music, path = native_gateway
    broken = music / "broken.mp3"
    broken.write_bytes(b"not audio")
    app.store.upsert(str(broken), broken.stat(), {"error": "无法解析"})
    headers = {"X-Trim-Isadmin": "true", "Content-Type": "application/json"}
    status, listing = request(path, PREFIX + "/api/tracks/failed", headers=headers)
    assert status == 200
    track, = json.loads(listing)["items"]
    payload = json.dumps({"ids": [track["id"]], "mode": "permanent"}).encode()
    body = (payload[:8], payload[8:]) if chunked else payload

    status, response = request(path, PREFIX + "/api/delete", "POST", headers, body)
    assert status == 202, response.decode()
    assert json.loads(response) == {"started": True, "total": 1, "mode": "permanent"}
    deadline = time.monotonic() + 5
    while app.delete_status()["running"]:
        assert time.monotonic() < deadline
        time.sleep(0.02)
    assert app.delete_status()["removed"] == 1
    assert not broken.exists()
    assert app.store.get(track["id"]) is None


def test_gateway_rejects_incomplete_chunked_deletion(native_gateway):
    app, _, path = native_gateway
    payload = b'{"ids":[1],"mode":"permanent"}'
    body = f"{len(payload):x}\r\n".encode() + payload + b"\r\n0\r\n\n"
    headers = {"X-Trim-Isadmin": "true", "Transfer-Encoding": "chunked",
               "Content-Type": "application/json"}
    status, response = request(path, PREFIX + "/api/delete", "POST", headers, body)
    assert status == 400
    assert json.loads(response) == {"error": "请求体传输格式无效"}
    assert app.delete_status()["mode"] == ""


def test_gateway_prefix_preserves_audio_range_requests(native_gateway):
    app, music, path = native_gateway
    track = music / "track.mp3"
    track.write_bytes(b"0123456789")
    tid = app.store.upsert(str(track), track.stat(), {"codec": "mp3"})
    status, body = request(path, f"{PREFIX}/api/track/{tid}/stream",
                           headers={"X-Trim-Isadmin": "true", "Range": "bytes=2-5"})
    assert status == 206 and body == b"2345"


def test_native_folder_scope_uses_real_openapi_socket(tmp_path, monkeypatch):
    requests = []
    music = tmp_path / "music"
    music.mkdir()

    class OpenApiHandler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((self.path, self.headers["Authorization"], data))
            result = {"paths": [str(music)]} if data["req"].endswith("Folders") else {
                "status": 0, "result": [{"path": path, "semanticPath": "我的文件/音乐"}
                                         for path in data["data"]["path"]]}
            body = json.dumps({"code": 0, "data": result}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with tempfile.TemporaryDirectory(prefix="md-scope-", dir="/tmp") as folder:
        path = str(Path(folder) / "api.sock")
        monkeypatch.setattr(native_service, "API_SOCKET", path)
        monkeypatch.setenv("TRIM_API_TOKEN", "scope-test-token")
        with socketserver.ThreadingUnixStreamServer(path, OpenApiHandler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            access = FolderAccess([], native_service.shared_folders, native_service.semantic_paths)
            try:
                result = access.browse("", [])
                assert result["folders"] == [{"path": str(music), "label": "我的文件/音乐"}]
                assert resolve_scan_roots([str(music)], access.allowed_roots()) == [str(music)]
                with pytest.raises(FolderError):
                    resolve_scan_roots([str(tmp_path)], access.allowed_roots())
                assert all(url == "/api/v1/trimapp" and token == "Bearer scope-test-token"
                           and body["appName"] == "musicdedupe" for url, token, body in requests)
            finally:
                server.shutdown()
                thread.join()
