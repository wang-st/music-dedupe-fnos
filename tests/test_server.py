"""HTTP 层：接口契约、令牌、Range、以及最重要的 —— 越权防护。

删除接口能动用户的文件，路径校验出问题就是安全事故，所以这块测得细一点。
"""

from __future__ import annotations

import json
import os
import shutil
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from app import engine
from app import server as server_mod
from tests.conftest import needs_ffmpeg
from tests.test_store_settings import fake_stat, sample


@pytest.fixture
def app_server(tmp_path, monkeypatch, library):
    """起一个真的 HTTP 服务，用真实端口，不 mock。"""
    music = tmp_path / "music"
    shutil.copytree(library, music)
    data = tmp_path / "data"

    monkeypatch.setenv("MUSIC_DIRS", str(music))
    monkeypatch.setenv("DATA_DIR", str(data))
    monkeypatch.delenv("AUTH_TOKEN", raising=False)
    monkeypatch.setenv("QUIET", "1")

    cfg = server_mod.Config()
    app = server_mod.App(cfg)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server_mod.make_handler(app))
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    yield server_mod, app, base, music
    httpd.shutdown()


def call(base, path, method="GET", body=None, headers=None, raw=False):
    # 路径里可能有中文，必须先做百分号编码，httplib 只接受 ASCII 请求行
    url = base + urllib.parse.quote(path, safe="/?=&%")
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers=headers or {})
    if data:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            payload = r.read()
            return (r.status, payload) if raw else (r.status, json.loads(payload))
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def job_and_wait(base, path, body=None, timeout=60):
    """挪文件的接口都是异步的：提交拿到 202，进度另外查。"""
    status, r = call(base, path, "POST", body if body is not None else {})
    assert status == 202 and r["started"] is True, r
    deadline = time.time() + timeout
    while time.time() < deadline:
        _, d = call(base, "/api/delete/status")
        if not d["running"]:
            assert d["error"] is None, d["error"]
            return d
        time.sleep(0.05)
    raise AssertionError(f"{path} 超时")


def delete_and_wait(base, ids, mode="trash", timeout=60):
    return job_and_wait(base, "/api/delete", {"ids": ids, "mode": mode}, timeout)


def scan_and_wait(base, timeout=120, roots=None):
    call(base, "/api/scan", "POST", {} if roots is None else {"roots": roots})
    deadline = time.time() + timeout
    while time.time() < deadline:
        _, s = call(base, "/api/status")
        if not s["running"]:
            assert s["error"] is None, s["error"]
            return s
        time.sleep(0.1)
    raise AssertionError("扫描超时")


# ---------------------------------------------------------------- 基本接口

@needs_ffmpeg
def test_config_exposes_readonly_settings(app_server):
    _, _, base, music = app_server
    status, cfg = call(base, "/api/config")
    assert status == 200
    assert cfg["roots"] == [str(music)]
    assert cfg["authRequired"] is False
    # 服务级设置不该出现在可写设置里
    assert "roots" not in call(base, "/api/settings")[1]["values"]


@needs_ffmpeg
def test_settings_schema_and_roundtrip(app_server):
    _, _, base, _ = app_server
    status, d = call(base, "/api/settings")
    assert status == 200
    assert {s["key"] for s in d["schema"]} == set(d["values"])
    assert all(s["scope"] in ("query", "match", "analyze", "scan") for s in d["schema"])

    _, r = call(base, "/api/settings", "POST", {"values": {"max_offset": 90}})
    assert r["values"]["max_offset"] == 90
    assert r["needRematch"] is True and r["needRescan"] is False

    _, r = call(base, "/api/settings", "POST", {"values": {"analyze_seconds": 60}})
    assert r["needRescan"] is True


@needs_ffmpeg
def test_scan_groups_and_tracks(app_server):
    _, _, base, _ = app_server
    scan_and_wait(base)

    _, g = call(base, "/api/groups")
    assert g["totalGroups"] == 1
    items = g["groups"][0]["items"]
    assert len(items) == 3
    assert items[0]["keeper"] is True
    assert all("rel" in t and not t["rel"].startswith("/") for t in items), \
        "界面上应该给相对路径"

    _, t = call(base, "/api/tracks")
    assert t["total"] == 4
    _, t = call(base, "/api/tracks?q=夜曲")
    assert t["total"] >= 1


@needs_ffmpeg
def test_groups_threshold_is_clamped_to_ceiling(app_server):
    _, _, base, _ = app_server
    scan_and_wait(base)
    call(base, "/api/settings", "POST", {"values": {"ceiling": 0.2}})
    _, g = call(base, "/api/groups?threshold=0.9")
    assert g["threshold"] <= 0.2


@needs_ffmpeg
def test_scan_rejects_concurrent_start(app_server):
    _, app, base, _ = app_server
    app.scanner.state["running"] = True
    try:
        _, r = call(base, "/api/scan", "POST", {})
        assert r["started"] is False
    finally:
        app.scanner.state["running"] = False


@needs_ffmpeg
@pytest.mark.parametrize("path", [
    "/api/tracks?page=abc", "/api/tracks?size=-5", "/api/tracks?page=1e999",
    "/api/groups?threshold=abc", "/api/groups?page=x&size=y",
])
def test_garbage_query_params_do_not_kill_the_request(app_server, path):
    """地址栏里手敲个 page=abc 不该把请求线程打挂、连接直接断掉。"""
    status, body = call(app_server[2], path)
    assert status == 200, f"{path} 返回了 {status}"
    assert isinstance(body, dict)


@needs_ffmpeg
@pytest.mark.parametrize("body", [{"ids": 5}, {"ids": {"a": 1}}, {"ids": ["x"]},
                                  {"ids": [None]}, {"ids": [[1]]}])
def test_garbage_ids_get_a_400(app_server, body):
    status, _ = call(app_server[2], "/api/delete", "POST", body)
    assert status == 400, f"{body} 返回了 {status}"


@needs_ffmpeg
def test_malformed_json_body_is_tolerated(app_server):
    base = app_server[2]
    url = base + "/api/delete"
    req = urllib.request.Request(url, data="{ 这不是 json".encode(), method="POST")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            status = r.status
    except urllib.error.HTTPError as e:
        status = e.code
    assert status == 400


@needs_ffmpeg
def test_groups_are_paginated(app_server):
    """大库有几千组，一次全returns给浏览器就卡死了。"""
    base = app_server[2]
    scan_and_wait(base)
    _, d = call(base, "/api/groups?page=1&size=1")
    assert len(d["groups"]) == 1 and d["totalGroups"] == 1
    _, d = call(base, "/api/groups?page=99&size=1")
    assert d["groups"] == [] and d["totalGroups"] == 1, "总数要始终是全量的"


def test_groups_sort_before_pagination(app_server):
    _, app, base, music = app_server
    ids = [app.store.upsert(str(music / f"sort-{i}.mp3"), fake_stat(size=size), sample())
           for i, size in enumerate([5000, 5000, 1000, 1000])]
    round_id = app.store.next_round()
    app.store.add_pairs([engine.Candidate(ids[0], ids[1], 0.1)], round_id)
    app.store.conn().execute("UPDATE pairs SET discovered_at = 100")
    app.store.add_pairs([engine.Candidate(ids[2], ids[3], 0.1)], round_id)

    for query, expected in [("", ids[2]), ("sort=newest", ids[2]),
                            ("sort=wasted", ids[0]), ("sort=newest&page=2", ids[0]),
                            ("sort=unknown", ids[2])]:
        status, data = call(base, f"/api/groups?size=1&{query}")
        assert status == 200
        assert [g["id"] for g in data["groups"]] == [expected]
        assert data["totalGroups"] == 2
        assert data["totalWasted"] == 6000
        assert data["totalDupes"] == 2


def test_folder_browser_stays_inside_authorized_roots(app_server, tmp_path):
    _, _, base, music = app_server
    outside = tmp_path / "private"
    outside.mkdir()
    (outside / "hidden-folder").mkdir()
    (music / "escape").symlink_to(outside, target_is_directory=True)
    status, result = call(base, "/api/folders")
    assert status == 200
    assert [entry["path"] for entry in result["folders"]] == [str(music)]
    status, result = call(base, f"/api/folders?path={music}")
    assert status == 200
    assert {os.path.basename(entry["path"]) for entry in result["folders"]} == {"专辑", "下载"}
    assert call(base, f"/api/folders?path={outside}")[0] == 403
    assert call(base, f"/api/folders?path={music / 'escape'}")[0] == 403
    assert call(base, "/api/folders?path=..")[0] == 403


@pytest.mark.parametrize("roots", [None, [], "music", ["relative/path"], [False]])
def test_scan_rejects_invalid_folder_selection(app_server, roots):
    assert call(app_server[2], "/api/scan", "POST", {"roots": roots})[0] == 400


def test_scan_rejects_folder_outside_authorized_scope(app_server, tmp_path):
    outside = tmp_path / "private"
    outside.mkdir()
    assert call(app_server[2], "/api/scan", "POST", {"roots": [str(outside)]})[0] == 403


@needs_ffmpeg
def test_scan_uses_and_remembers_selected_folder(app_server):
    _, app, base, music = app_server
    selected = str(music / "下载")
    scan_and_wait(base, roots=[selected])
    assert call(base, "/api/config")[1]["roots"] == [selected]
    tracks = call(base, "/api/tracks")[1]
    assert tracks["total"] == 2
    assert all(track["path"].startswith(selected + "/") for track in tracks["items"])
    assert call(base, "/api/groups")[1]["totalGroups"] == 1
    reopened = server_mod.App(app.cfg)
    assert reopened.scanner.roots == [selected]


@needs_ffmpeg
def test_cover_is_cached_and_never_404s(app_server):
    """没有内嵌封面也要回 200 + 缓存头 —— 404 浏览器不缓存，会被反复问。"""
    _, app, base, _ = app_server
    scan_and_wait(base)
    tid = call(base, "/api/tracks")[1]["items"][0]["id"]

    status, body = call(base, f"/api/track/{tid}/cover", raw=True)
    assert status == 200 and len(body) > 0
    cached = os.listdir(app.cfg.cover_dir)
    assert cached, "抽出来的结果应该落盘缓存"

    # 第二次必须直接吃缓存，不再起 ffmpeg
    app.cover_slots = None                 # 再进 ffmpeg 分支就会 AttributeError
    assert call(base, f"/api/track/{tid}/cover", raw=True)[0] == 200


def test_unknown_route_404(app_server):
    _, _, base, _ = app_server
    assert call(base, "/api/没有这个接口")[0] == 404


# ---------------------------------------------------------------- 越权防护

@needs_ffmpeg
@pytest.mark.parametrize("evil", [
    "/etc/passwd",
    "/tmp",
    "",
])
def test_under_roots_rejects_outside_paths(app_server, evil):
    _, app, _, _ = app_server
    assert app.under_roots(evil) is False


@needs_ffmpeg
def test_under_roots_rejects_sibling_prefix(app_server, tmp_path):
    """/music-evil 不该因为前缀像 /music 就被放行。"""
    _, app, _, music = app_server
    sibling = str(music) + "-evil"
    os.makedirs(sibling, exist_ok=True)
    assert app.under_roots(os.path.join(sibling, "x.mp3")) is False


@needs_ffmpeg
def test_under_roots_accepts_inside(app_server):
    _, app, _, music = app_server
    assert app.under_roots(str(music / "专辑" / "01.mp3")) is True


@needs_ffmpeg
def test_static_path_traversal_blocked(app_server):
    _, _, base, _ = app_server
    for path in ("/static/../../../../etc/passwd",
                 "/static/..%2f..%2f..%2fetc%2fpasswd",
                 "/static/../server.py"):
        status, _ = call(base, path, raw=True)
        assert status in (403, 404), f"{path} 竟然返回了 {status}"


@needs_ffmpeg
def test_stream_unknown_id_404(app_server):
    _, _, base, _ = app_server
    assert call(base, "/api/track/999999/stream", raw=True)[0] == 404


# ---------------------------------------------------------------- 音频流

@needs_ffmpeg
def test_range_requests(app_server):
    _, _, base, _ = app_server
    scan_and_wait(base)
    tid = call(base, "/api/tracks")[1]["items"][0]["id"]

    status, body = call(base, f"/api/track/{tid}/stream",
                        headers={"Range": "bytes=0-99"}, raw=True)
    assert status == 206 and len(body) == 100

    status, body = call(base, f"/api/track/{tid}/stream",
                        headers={"Range": "bytes=-50"}, raw=True)
    assert status == 206 and len(body) == 50

    status, _ = call(base, f"/api/track/{tid}/stream",
                     headers={"Range": "bytes=99999999-"}, raw=True)
    assert status == 416, "越界的 Range 应当返回 416 而不是钳到最后一字节"


@needs_ffmpeg
def test_full_stream_and_head(app_server):
    _, _, base, _ = app_server
    scan_and_wait(base)
    tid = call(base, "/api/tracks")[1]["items"][0]["id"]

    status, body = call(base, f"/api/track/{tid}/stream", raw=True)
    assert status == 200 and len(body) > 1000

    status, head = call(base, f"/api/track/{tid}/stream", method="HEAD", raw=True)
    assert status == 200 and head == b"", "HEAD 不该返回正文"


# ---------------------------------------------------------------- 删除流程

@needs_ffmpeg
def test_trash_restore_roundtrip(app_server):
    _, _, base, _music = app_server
    scan_and_wait(base)

    victim = call(base, "/api/groups")[1]["groups"][0]["items"][1]
    path = victim["path"]
    assert os.path.exists(path)

    d = delete_and_wait(base, [victim["id"]])
    assert d["removed"] == 1 and d["failed"] == []
    assert not os.path.exists(path), "文件应该已经被移走"

    _, t = call(base, "/api/trash")
    assert len(t["items"]) == 1

    d = job_and_wait(base, "/api/trash/restore", {"ids": [t["items"][0]["id"]]})
    assert d["removed"] == 1 and d["failed"] == []
    assert os.path.exists(path), "恢复后文件应该回到原位"
    # 软删除：不需要重扫就应该重新出现在分组里
    assert len(call(base, "/api/groups")[1]["groups"][0]["items"]) == 3


@needs_ffmpeg
def test_delete_requires_ids(app_server):
    _, _, base, _ = app_server
    status, _ = call(base, "/api/delete", "POST", {"ids": []})
    assert status == 400


@needs_ffmpeg
def test_delete_returns_before_finishing(app_server, monkeypatch):
    """接口必须提交即返回：几百首跨盘移动能跑几分钟，同步做完必超时。"""
    _, app, base, _ = app_server
    scan_and_wait(base)
    tid = call(base, "/api/tracks")[1]["items"][0]["id"]

    slow = threading.Event()
    real = app._trash_one
    monkeypatch.setattr(app, "_trash_one",
                        lambda t: (slow.wait(10), real(t))[1])

    t0 = time.time()
    status, r = call(base, "/api/delete", "POST", {"ids": [tid]})
    assert status == 202 and r["started"] is True
    assert time.time() - t0 < 2, "接口不该等删除做完"

    _, d = call(base, "/api/delete/status")
    assert d["running"] is True and d["total"] == 1
    # 同一时间只跑一批，第二次提交要被挡回去
    assert call(base, "/api/delete", "POST", {"ids": [tid]})[0] == 409

    slow.set()
    deadline = time.time() + 30
    while call(base, "/api/delete/status")[1]["running"]:
        assert time.time() < deadline, "删除没能收尾"
        time.sleep(0.05)


@needs_ffmpeg
def test_permanent_delete_skips_trash(app_server):
    _, _, base, _ = app_server
    scan_and_wait(base)
    victim = call(base, "/api/tracks")[1]["items"][0]
    d = delete_and_wait(base, [victim["id"]], mode="permanent")

    assert d["removed"] == 1 and d["failed"] == []
    assert not os.path.exists(victim["path"]), "文件应该已经从磁盘上没了"
    assert call(base, "/api/trash")[1]["items"] == [], "永久删除不该进回收站"
    assert call(base, "/api/tracks")[1]["total"] == 3


@needs_ffmpeg
def test_empty_trash_removes_index_rows(app_server):
    _, _, base, _ = app_server
    scan_and_wait(base)
    victim = call(base, "/api/groups")[1]["groups"][0]["items"][1]
    delete_and_wait(base, [victim["id"]])

    d = job_and_wait(base, "/api/trash/empty")
    assert d["removed"] == 1
    assert call(base, "/api/trash")[1]["items"] == []
    assert call(base, "/api/tracks")[1]["total"] == 3


# ---------------------------------------------------------------- 令牌

@pytest.fixture
def token_server(tmp_path, monkeypatch, library):
    music = tmp_path / "music"
    shutil.copytree(library, music)
    monkeypatch.setenv("MUSIC_DIRS", str(music))
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("AUTH_TOKEN", "s3cret")
    monkeypatch.setenv("QUIET", "1")

    app = server_mod.App(server_mod.Config())
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server_mod.make_handler(app))
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()


@needs_ffmpeg
def test_token_required(token_server):
    assert call(token_server, "/api/config")[0] == 401
    assert call(token_server, "/api/config",
                headers={"X-Auth-Token": "wrong"})[0] == 401


@needs_ffmpeg
def test_token_accepted_two_ways(token_server):
    # 请求头 —— 普通 API 用这个
    assert call(token_server, "/api/config",
                headers={"X-Auth-Token": "s3cret"})[0] == 200
    # 查询串 —— <audio>/<img> 没法带请求头，只能用这个
    assert call(token_server, "/api/config?token=s3cret")[0] == 200


@needs_ffmpeg
def test_page_itself_is_not_gated(token_server):
    """页面本身要能打开，否则用户没地方输入令牌。"""
    status, body = call(token_server, "/", raw=True)
    assert status == 200 and b"<title>" in body


@needs_ffmpeg
def test_delete_is_gated_by_token(token_server):
    assert call(token_server, "/api/delete", "POST", {"ids": [1]})[0] == 401


# ---------------------------------------------------------------- 数据持久化

def test_dockerfile_declares_no_volume():
    """Dockerfile 里不该有 VOLUME。

    有 VOLUME 的话，用户忘记挂载 /data 时索引会写进匿名卷，
    容器一重建就换成新卷 —— 扫了几万首的索引静默消失，还留下孤儿卷。
    改成启动时警告（warn_if_data_not_mounted），别让 Docker 悄悄兜底。
    """
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(here, "Dockerfile"), encoding="utf-8") as fh:
        lines = [ln.strip() for ln in fh]
    assert not any(ln.startswith("VOLUME") for ln in lines), \
        "Dockerfile 不该声明 VOLUME，见 warn_if_data_not_mounted 的注释"


def test_warn_when_data_not_mounted(capsys, tmp_path, monkeypatch):
    monkeypatch.setenv("MUSIC_DIRS", str(tmp_path / "music"))
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    cfg = server_mod.Config()

    # 装成在容器里，且 /data 与根文件系统同设备（也就是没挂出来）
    monkeypatch.setattr(os.path, "exists", lambda _p: True)
    monkeypatch.setattr(os, "stat", lambda _p: type("S", (), {"st_dev": 1})())

    server_mod.warn_if_data_not_mounted(cfg)
    assert "没有挂载到宿主机" in capsys.readouterr().out


def test_no_warning_outside_container(capsys, tmp_path, monkeypatch):
    monkeypatch.setenv("MUSIC_DIRS", str(tmp_path / "music"))
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    cfg = server_mod.Config()
    monkeypatch.setattr(os.path, "exists", lambda p: p != "/.dockerenv")
    server_mod.warn_if_data_not_mounted(cfg)
    assert capsys.readouterr().out == "", "不在容器里就不该刷这个警告"


@needs_ffmpeg
def test_restore_outside_current_scope_stays_out_of_results(app_server):
    _, app, base, music = app_server
    first, second = music / "下载", music / "专辑"
    scan_and_wait(base, roots=[str(first)])
    victim = call(base, "/api/tracks")[1]["items"][0]
    original = victim["path"]
    payload = Path(original).read_bytes()
    delete_and_wait(base, [victim["id"]])
    trash_id = call(base, "/api/trash")[1]["items"][0]["id"]

    scan_and_wait(base, roots=[str(second)])
    result = job_and_wait(base, "/api/trash/restore", {"ids": [trash_id]})
    assert result["removed"] == 1 and result["failed"] == []
    assert Path(original).read_bytes() == payload
    assert call(base, "/api/trash")[1]["items"] == []
    assert app.store.get(victim["id"])["present"] == 0
    tracks = call(base, "/api/tracks")[1]
    assert tracks["total"] == 2
    assert all(track["path"].startswith(str(second) + "/") for track in tracks["items"])
    assert all(app.store.get(row["id"])["path"].startswith(str(second) + "/")
               for row in app.store.matchable())

    assert app.scanner.rematch()
    app.scanner.thread.join(30)
    assert app.scanner.snapshot()["last_result"]["tracks"] == 2
    scan = scan_and_wait(base, roots=[str(first)])
    assert scan["last_result"]["analyzed"] == 0
    assert app.store.get(victim["id"])["present"] == 1
    assert call(base, "/api/groups")[1]["totalGroups"] == 1
