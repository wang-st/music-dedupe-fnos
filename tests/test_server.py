"""HTTP 层：接口契约、令牌、Range、以及最重要的 —— 越权防护。

删除接口能动用户的文件，路径校验出问题就是安全事故，所以这块测得细一点。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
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


def delete_and_wait(base, ids):
    status, r = call(base, "/api/delete", "POST", {"ids": ids, "mode": "permanent"})
    assert status == 202 and r["started"] is True, r
    deadline = time.time() + 60
    while time.time() < deadline:
        _, d = call(base, "/api/delete/status")
        if not d["running"]:
            assert d["error"] is None, d["error"]
            return d
        time.sleep(0.05)
    raise AssertionError("永久删除超时")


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
def test_scan_keeps_cover_diagnostics_as_one_warning(app_server):
    _, app, base, music = app_server
    path = music / "坏封面.mp3"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=duration=3",
         "-map_metadata", "-1", "-id3v2_version", "0", str(path)], check=True)
    # 添加一个声明长度超过实际数据的 JPEG APP 段，MP3 音频仍然有效。
    picture = b"\x00image/jpeg\x00\x03\x00\xff\xd8\xff\xe0\xff\xff" + b"\x00" * 20
    frame = b"APIC" + len(picture).to_bytes(4, "big") + b"\x00\x00" + picture
    path.write_bytes(b"ID3\x03\x00\x00\x00\x00\x00" + bytes([len(frame)]) + frame + path.read_bytes())
    scan_and_wait(base)

    assert call(base, "/api/logs?level=error")[1]["total"] == 0
    assert call(base, "/api/tracks/failed")[1]["total"] == 0
    track, = call(base, "/api/tracks?q=坏封面")[1]["items"]
    assert app.store.load_fp(track["id"]) is not None
    status, logs = call(base, "/api/logs?level=warning")
    assert status == 200
    log, = logs["items"]
    assert log["path"] == str(path)
    assert "ffmpeg 退出码 0" in log["message"] and "ffprobe 退出码 0" in log["message"]

    assert call(base, f"/api/track/{track['id']}/cover", raw=True)[0] == 200
    assert call(base, "/api/logs?level=error")[1]["total"] == 0
    assert call(base, "/api/logs?level=warning")[1]["items"][0]["message"].startswith("提取封面")
    assert call(base, "/api/logs/clear", "POST", {"level": "warning"})[0] == 200
    assert call(base, "/api/logs?level=warning")[1]["total"] == 0


@needs_ffmpeg
def test_failed_tracks_can_be_managed_independently_of_logs(app_server):
    server, app, base, music = app_server
    bad = music / "坏文件.mp3"
    bad.write_text("not an MP3")
    scan_and_wait(base)

    status, failed = call(base, "/api/tracks/failed")
    assert status == 200 and failed["total"] == 1
    track, = failed["items"]
    assert (track["path"], track["error"]) == (str(bad), "无法解析")

    _, logs = call(base, "/api/logs?level=error")
    log, = logs["items"]
    assert log["path"] == str(bad)
    heading, detail = log["message"].split("\n", 1)
    assert heading == "分析文件失败：无法解析"
    assert detail.startswith("ffprobe 退出码 ") and bad.name in detail
    reopened = server.App(app.cfg)
    assert reopened.store.list_logs("error", 1, 50)["items"] == [log]

    assert call(base, "/api/logs/delete", "POST", {"ids": [log["id"]]})[0] == 200
    assert call(base, "/api/logs?level=error")[1]["total"] == 0
    assert call(base, "/api/tracks/failed")[1]["total"] == 1

    assert delete_and_wait(base, [track["id"]])["removed"] == 1
    assert not bad.exists()
    assert call(base, "/api/tracks/failed")[1]["total"] == 0

    assert delete_and_wait(base, [track["id"]])["failedCount"] == 1
    assert call(base, "/api/logs?level=error")[1]["total"] == 1
    assert call(base, "/api/logs/clear", "POST", {"level": "error"})[0] == 200
    assert call(base, "/api/logs?level=error")[1]["total"] == 0
    _, operations = call(base, "/api/logs?level=operation")
    assert [item["message"] for item in operations["items"] if item["path"] == str(bad)] == ["永久删除"]
    _, first = call(base, "/api/logs?size=1")
    _, second = call(base, "/api/logs?page=2&size=1")
    assert first["items"][0]["id"] > second["items"][0]["id"]
    assert call(base, "/api/logs/clear", "POST", {"level": ""})[0] == 200
    assert call(base, "/api/logs")[1]["total"] == 0


@needs_ffmpeg
def test_failed_list_hides_files_moved_after_scan(app_server, tmp_path):
    _, app, base, music = app_server
    bad = music / "坏文件.mp3"
    bad.write_text("not audio")
    scan_and_wait(base)
    track, = call(base, "/api/tracks/failed")[1]["items"]
    logs = call(base, "/api/logs?level=error")[1]["items"]
    assert logs

    moved = tmp_path / bad.name
    bad.rename(moved)
    failed = call(base, "/api/tracks/failed")[1]
    assert failed["total"] == 0 and failed["items"] == []
    assert call(base, "/api/status")[1]["stats"]["failed"] == 0
    assert app.store.get(track["id"])["present"] == 0
    assert call(base, "/api/logs?level=error")[1]["items"] == logs
    assert moved.read_text() == "not audio"

    moved.rename(bad)
    scan_and_wait(base)
    assert [row["id"] for row in call(base, "/api/tracks/failed")[1]["items"]] == [track["id"]]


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
    assert call(base, "/api/logs?level=error")[1]["total"] == 0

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
def test_old_trash_routes_are_gone_and_user_data_is_preserved(app_server):
    server, app, base, music = app_server
    stored = Path(app.cfg.data_dir) / "trash" / "old.mp3"
    stored.parent.mkdir()
    stored.write_bytes(b"legacy audio")
    with app.store.write() as conn:
        conn.execute("CREATE TABLE trash (id INTEGER PRIMARY KEY, orig_path TEXT, trash_path TEXT)")
        conn.execute("INSERT INTO trash VALUES (1, ?, ?)", (str(music / "old.mp3"), str(stored)))

    reopened = server.App(app.cfg)
    assert "trashed" not in call(base, "/api/status")[1]["stats"]
    assert call(base, "/api/trash")[0] == 404
    assert call(base, "/api/trash/restore", "POST", {"ids": [1]})[0] == 404
    assert reopened.store.conn().execute("SELECT trash_path FROM trash").fetchone()[0] == str(stored)
    assert stored.read_bytes() == b"legacy audio"
    assert not (music / "old.mp3").exists()


@needs_ffmpeg
def test_delete_requires_ids(app_server):
    _, _, base, _ = app_server
    status, _ = call(base, "/api/delete", "POST", {"ids": []})
    assert status == 400


@needs_ffmpeg
def test_delete_returns_before_finishing(app_server, monkeypatch):
    """删除任务提交后，接口应立即返回。"""
    _, app, base, _ = app_server
    scan_and_wait(base)
    tid = call(base, "/api/tracks")[1]["items"][0]["id"]

    slow = threading.Event()
    real = app._remove_one
    monkeypatch.setattr(app, "_remove_one",
                        lambda t: (slow.wait(10), real(t))[1])

    t0 = time.time()
    payload = {"ids": [tid], "mode": "permanent"}
    status, r = call(base, "/api/delete", "POST", payload)
    assert status == 202 and r["started"] is True
    assert time.time() - t0 < 2, "接口不该等删除做完"

    _, d = call(base, "/api/delete/status")
    assert d["running"] is True and d["total"] == 1
    # 同一时间只跑一批，第二次提交要被挡回去
    assert call(base, "/api/delete", "POST", payload)[0] == 409

    slow.set()
    deadline = time.time() + 30
    while call(base, "/api/delete/status")[1]["running"]:
        assert time.time() < deadline, "删除没能收尾"
        time.sleep(0.05)


@needs_ffmpeg
def test_only_explicit_permanent_delete_removes_music(app_server):
    _, app, base, _ = app_server
    scan_and_wait(base)
    victim = call(base, "/api/tracks")[1]["items"][0]
    ids = [victim["id"]]
    for payload in ({"ids": ids}, {"ids": ids, "mode": "trash"}):
        status, error = call(base, "/api/delete", "POST", payload)
        assert status == 400
        assert "只支持永久删除" in json.loads(error)["error"]
        assert Path(victim["path"]).is_file()
        assert app.delete_status()["mode"] == ""

    d = delete_and_wait(base, ids)
    assert d["removed"] == 1 and d["failed"] == []
    assert not os.path.exists(victim["path"]), "文件应该已经从磁盘上没了"
    assert app.store.get(victim["id"]) is None
    assert not (Path(app.cfg.data_dir) / "trash").exists()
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
