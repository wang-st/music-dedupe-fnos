"""扫描、配对、分组 —— 从真实文件到最终分组的端到端路径。"""

from __future__ import annotations

import os
import threading
import time

import numpy as np

from app import engine
from app import settings as settings_mod
from app.scanner import Scanner, build_groups, walk
from app.store import Store
from tests.conftest import needs_ffmpeg
from tests.test_store_settings import fake_stat, sample


def run_scan(scanner, full=False, timeout=180, *, roots=None):
    assert scanner.start(full=full, roots=roots), "扫描没能启动"
    deadline = time.time() + timeout
    while scanner.snapshot()["running"]:
        assert time.time() < deadline, "扫描超时"
        time.sleep(0.05)
    state = scanner.snapshot()
    assert state["error"] is None, state["error"]
    return state


# ---------------------------------------------------------------- walk

def test_walk_finds_audio_only(tmp_path):
    (tmp_path / "a.mp3").write_bytes(b"x")
    (tmp_path / "b.flac").write_bytes(b"x")
    (tmp_path / "c.txt").write_bytes(b"x")
    (tmp_path / "d.jpg").write_bytes(b"x")
    found = {os.path.basename(p) for p in walk([str(tmp_path)], engine.AUDIO_EXTS)}
    assert found == {"a.mp3", "b.flac"}


def test_walk_skips_hidden(tmp_path):
    (tmp_path / ".隐藏.mp3").write_bytes(b"x")
    (tmp_path / ".隐藏目录").mkdir()
    (tmp_path / ".隐藏目录" / "x.mp3").write_bytes(b"x")
    (tmp_path / "正常.mp3").write_bytes(b"x")
    found = {os.path.basename(p) for p in walk([str(tmp_path)], engine.AUDIO_EXTS)}
    assert found == {"正常.mp3"}


def test_walk_is_case_insensitive_on_ext(tmp_path):
    (tmp_path / "A.MP3").write_bytes(b"x")
    (tmp_path / "B.FlAc").write_bytes(b"x")
    assert len(list(walk([str(tmp_path)], engine.AUDIO_EXTS))) == 2


def test_walk_missing_dir_is_quiet(tmp_path):
    assert list(walk([str(tmp_path / "没有这个目录")], engine.AUDIO_EXTS)) == []


# ---------------------------------------------------------------- 端到端

def test_groups_sort_by_latest_discovery_and_new_members(store):
    paths = [f"/music/{i}.mp3" for i in range(5)]
    ids = [store.upsert(path, fake_stat(size=size), sample())
           for path, size in zip(paths, [5000, 5000, 1000, 1000, 5000], strict=True)]
    round_id = store.next_round()
    store.add_pairs([engine.Candidate(ids[0], ids[1], 0.1)], round_id)
    store.conn().execute("UPDATE pairs SET discovered_at = 100")
    store.add_pairs([engine.Candidate(ids[2], ids[3], 0.1)], round_id)

    assert [g["id"] for g in build_groups(store, 0.22)] == [ids[2], ids[0]]
    assert [g["id"] for g in build_groups(store, 0.22, "wasted")] == [ids[0], ids[2]]
    assert [g["id"] for g in build_groups(store, 0.22, "newest")] == [ids[2], ids[0]]

    store.add_pairs([engine.Candidate(ids[0], ids[1], 0.05)], store.next_round())
    assert build_groups(store, 0.22, "newest")[0]["id"] == ids[2]

    store.conn().execute("UPDATE pairs SET discovered_at = 200 WHERE a = ?", (ids[2],))
    store.add_pairs([engine.Candidate(ids[1], ids[4], 0.3)], round_id)
    assert build_groups(store, 0.22, "newest")[0]["id"] == ids[2]
    assert build_groups(store, 0.35, "newest")[0]["id"] == ids[0]

    store.mark_present(paths[:4])
    assert build_groups(store, 0.35, "newest")[0]["id"] == ids[2]


@needs_ffmpeg
def test_full_scan_finds_the_right_group(library, store):
    scanner = Scanner(store, [str(library)])
    run_scan(scanner)

    assert store.stats()["tracks"] == 4
    groups = build_groups(store, 0.22)
    assert len(groups) == 1, "只应有一组重复（同一首歌的三个压制）"

    g = groups[0]
    assert g["count"] == 3
    names = {os.path.basename(t["path"]) for t in g["items"]}
    assert names == {"01.mp3", "nocturne.flac", "低码率.mp3"}
    # 另一首歌不该被卷进来
    assert "02.mp3" not in names


@needs_ffmpeg
def test_keeper_is_the_lossless_one(library, store):
    scanner = Scanner(store, [str(library)])
    run_scan(scanner)
    keeper = build_groups(store, 0.22)[0]["items"][0]
    assert keeper["keeper"] is True
    assert keeper["codec"] == "flac"
    assert keeper["similarity"] == 1.0


@needs_ffmpeg
def test_similarity_ordering_within_group(library, store):
    """低码率那个应该比 flac 相似率低。"""
    scanner = Scanner(store, [str(library)])
    run_scan(scanner)
    items = build_groups(store, 0.22)[0]["items"]
    by_name = {os.path.basename(t["path"]): t for t in items}
    assert by_name["01.mp3"]["similarity"] > by_name["低码率.mp3"]["similarity"]
    assert all(0 <= t["similarity"] <= 1 for t in items)


@needs_ffmpeg
def test_threshold_is_query_time_only(library, store):
    """收紧阈值不需要重扫，直接查就应该变少。"""
    scanner = Scanner(store, [str(library)])
    run_scan(scanner)
    assert len(build_groups(store, 0.30)[0]["items"]) == 3
    assert build_groups(store, 0.0) == [] or \
        len(build_groups(store, 0.0)) <= 1


@needs_ffmpeg
def test_incremental_scan_skips_unchanged(library, store):
    scanner = Scanner(store, [str(library)])
    assert run_scan(scanner)["last_result"]["decoded_total"] == 4

    scanner = Scanner(Store(store.db_path), [str(library)])
    second = run_scan(scanner)
    assert second["last_result"]["analyzed"] == 0, "第二次扫描不该重新分析任何文件"
    assert second["last_result"]["decoded_total"] == 4


@needs_ffmpeg
def test_scan_progress_only_describes_selected_folders(library, store, monkeypatch):
    scanner = Scanner(store, [str(library)])
    run_scan(scanner)

    messages = []
    apply_update = scanner._set

    def record_update(**update):
        if update.get("phase") == "analyzing":
            messages.append(update["message"])
        apply_update(**update)

    monkeypatch.setattr(scanner, "_set", record_update)
    scoped = run_scan(scanner, roots=[str(library / "专辑")])
    assert messages == ["本轮找到 2 个音频文件，其中 0 个需要分析"]
    assert scoped["last_result"]["tracks"] == 2
    assert (library / "下载" / "nocturne.flac").is_file()
    assert any(row["message"] == "目录扫描完成：发现 2 个音频文件，0 个需要分析"
               for row in store.list_logs("operation", 1, 5)["items"])

    expanded = run_scan(scanner, roots=[str(library)])
    assert expanded["last_result"]["tracks"] == 4
    assert expanded["last_result"]["analyzed"] == 0


@needs_ffmpeg
def test_changing_analyze_param_forces_full_rescan(library, store):
    """改指纹参数后，即使只是普通扫描也必须全量重来。"""
    scanner = Scanner(store, [str(library)])
    run_scan(scanner)
    assert run_scan(scanner)["last_result"]["analyzed"] == 0   # 确认增量生效了

    settings_mod.save(store, {"analyze_seconds": 6})
    after = run_scan(scanner)                        # 注意：没传 full=True
    assert after["last_result"]["analyzed"] == 4, "指纹参数变了却没有全量重扫"
    assert after["last_result"]["full"] is True
    assert after["last_result"]["decoded_total"] == 8


@needs_ffmpeg
def test_changing_match_param_does_not_force_rescan(library, store):
    scanner = Scanner(store, [str(library)])
    run_scan(scanner)
    settings_mod.save(store, {"max_offset": 60})
    after = run_scan(scanner)
    assert after["last_result"]["analyzed"] == 0, "配对参数不该触发重新分析"


@needs_ffmpeg
def test_rematch_without_reanalyzing(library, store):
    scanner = Scanner(store, [str(library)])
    run_scan(scanner)
    before = len(store.pairs_below(1.0))

    assert scanner.rematch()
    deadline = time.time() + 60
    while scanner.snapshot()["running"]:
        assert time.time() < deadline
        time.sleep(0.05)
    assert scanner.snapshot()["error"] is None
    assert "decoded_total" not in scanner.snapshot()["last_result"]
    assert store.get_meta("decoded_total") == "4"
    assert len(store.pairs_below(1.0)) == before
    logs = [row["message"] for row in store.list_logs("operation", 1, 50)["items"]]
    assert logs[1] == "开始重新配对"
    assert logs[0].startswith("重新配对完成：") and "复核" in logs[0]


@needs_ffmpeg
def test_deleted_file_drops_out_of_groups(library, store, tmp_path):
    import shutil
    work = tmp_path / "music"
    shutil.copytree(library, work)

    scanner = Scanner(store, [str(work)])
    run_scan(scanner)
    assert len(build_groups(store, 0.22)[0]["items"]) == 3

    os.remove(work / "下载" / "低码率.mp3")
    run_scan(scanner)
    groups = build_groups(store, 0.22)
    assert len(groups[0]["items"]) == 2
    assert store.stats()["tracks"] == 3


@needs_ffmpeg
def test_corrupt_file_does_not_break_scan(library, store, tmp_path):
    import shutil
    import wave

    work = tmp_path / "music"
    shutil.copytree(library, work)
    (work / "坏文件.mp3").write_bytes(b"\x00\xff" * 5000)
    with wave.open(str(work / "静音.wav"), "wb") as fh:
        fh.setparams((1, 2, engine.SR, 0, "NONE", "not compressed"))
        fh.writeframes(b"\0" * engine.SR * 2)

    scanner = Scanner(store, [str(work)])
    result = run_scan(scanner)["last_result"]
    assert result["decoded_total"] == 5
    # 坏文件被记下来但不影响其它文件
    failed, = store.list_tracks(failed_only=True)["items"]
    assert failed["path"] == str(work / "坏文件.mp3")
    silent, = store.list_tracks(q="静音")["items"]
    assert silent["error"] is None and silent["pcm_md5"] is None
    assert len(build_groups(store, 0.22)[0]["items"]) == 3
    logs = [row["message"] for row in store.list_logs("operation", 1, 50)["items"]]
    assert logs[0].startswith("扫描完成：")
    assert logs[1].startswith("指纹比对完成：") and "复核" in logs[1]
    assert logs[2] == "开始指纹比对"
    assert logs[3] == "目录扫描完成：发现 6 个音频文件，6 个需要分析"


def test_empty_library_scans_cleanly(tmp_path, store):
    scanner = Scanner(store, [str(tmp_path)])
    run_scan(scanner)
    assert build_groups(store, 0.22) == []
    assert store.stats()["tracks"] == 0


def test_scan_marks_failed_track_missing_if_removed_after_listing(tmp_path, store, monkeypatch):
    from app import scanner as scanner_mod

    bad = tmp_path / "removed.mp3"
    bad.write_text("not audio")
    tid = store.upsert(str(bad), bad.stat(), {"error": "无法解析"})

    def walk_then_remove(*args, **kwargs):
        yield from walk(*args, **kwargs)
        bad.unlink()

    monkeypatch.setattr(scanner_mod, "walk", walk_then_remove)
    run_scan(Scanner(store, [str(tmp_path)]))
    assert store.stats()["failed"] == 0
    assert store.get(tid)["present"] == 0
    assert store.list_logs("error", 1, 50)["items"][0]["path"] == str(bad)


def test_scan_records_comparison_failure_at_the_correct_stage(tmp_path, store):
    store.conn().execute("DROP TABLE pairs")
    scanner = Scanner(store, [str(tmp_path)])
    assert scanner.start()
    scanner.thread.join(timeout=5)

    assert scanner.snapshot()["phase"] == "error"
    assert scanner.snapshot()["message"] == "指纹比对失败"
    log, = store.list_logs("error", 1, 50)["items"]
    assert log["message"].startswith("指纹比对失败：OperationalError:")
    assert "no such table: pairs" in log["message"]


# ---------------------------------------------------------------- 停止

def test_stop_actually_stops(tmp_path, store, monkeypatch):
    """点停止必须真的停下来，而不是等这一轮自己跑完。"""
    from app import scanner as scanner_mod

    entered = threading.Event()

    def slow_walk(roots, exts, follow=False, should_stop=None, onerror=None):
        entered.set()
        for _ in range(1000):                     # 装成一个很大的目录树
            if should_stop is not None and should_stop():
                return
            time.sleep(0.01)
            yield from ()

    monkeypatch.setattr(scanner_mod, "walk", slow_walk)

    scanner = Scanner(store, [str(tmp_path)])
    assert scanner.start()
    assert entered.wait(5), "扫描线程没起来"

    scanner.stop()
    assert scanner.snapshot()["stopping"] is True, "界面需要知道停止已经收到了"

    deadline = time.time() + 10
    while scanner.snapshot()["running"]:
        assert time.time() < deadline, "点了停止却停不下来"
        time.sleep(0.02)

    s = scanner.snapshot()
    assert s["phase"] == "cancelled" and s["stopping"] is False


@needs_ffmpeg
def test_stopping_during_match_keeps_existing_pairs(library, store):
    """中途停止绝不能清库。

    finish_round 会删掉本轮没确认的配对；比对只跑了一半就去清理，
    等于把库里原本好好的重复结果全抹了。
    """
    scanner = Scanner(store, [str(library)])
    run_scan(scanner)
    before = len(store.pairs_below(1.0))
    assert before > 0

    scanner.cancel.set()                          # 装成刚进比对就被叫停
    result = scanner._match(settings_mod.load(store), store.next_round())

    assert result["cancelled"] is True
    assert len(store.pairs_below(1.0)) == before, "中途停止不该动已有的配对"


def test_scan_refuses_to_run_twice(tmp_path, store):
    scanner = Scanner(store, [str(tmp_path)])
    scanner.state["running"] = True
    assert scanner.start() is False
    assert scanner.rematch() is False


# ---------------------------------------------------------------- find_pairs

def test_find_pairs_respects_duration_window():
    """时长差太多的不该进候选。"""
    rng = np.random.default_rng(0)
    fp = rng.integers(0, 1 << 24, 600, dtype=np.uint32)
    fps = {1: fp, 2: fp.copy()}
    chroma = rng.random(12).astype(np.float32)

    ids = [1, 2]
    screens = np.zeros((2, engine.SCREEN_LEN), dtype=np.uint32)
    screens[0] = fp[:engine.SCREEN_LEN]
    screens[1] = fp[:engine.SCREEN_LEN]
    ok = np.array([True, True])
    chromas = np.stack([chroma, chroma])

    near, _ = engine.find_pairs(ids, np.array([200.0, 203.0]), chromas,
                                screens, ok, fps.get)
    assert len(near) == 1, "时长接近的应当配上"

    far, _ = engine.find_pairs(ids, np.array([200.0, 400.0]), chromas,
                               screens, ok, fps.get)
    assert far == [], "时长差一倍的不该配上"


def test_max_offset_is_not_a_fake_knob():
    """调大「对齐搜索范围」必须真的能抓到偏移更大的重复。

    预筛以前写死 ±12 帧：偏移 20 帧的同一首歌在预筛就被判成不相干，
    完整比对根本轮不上 —— 滑块拖到 200 也没有任何效果。
    """
    rng = np.random.default_rng(5)
    a = rng.integers(0, 1 << 24, 900, dtype=np.uint32)
    shift = 30
    b = np.concatenate([rng.integers(0, 1 << 24, shift, dtype=np.uint32), a])[:900]
    fps = {1: a, 2: b}
    chroma = rng.random(12).astype(np.float32)      # 色度得有起伏，全常量的相关系数是 0
    chromas = np.stack([chroma, chroma])

    def run(offset):
        n = engine.screen_len(offset)
        screens = np.stack([fps[1][:n], fps[2][:n]]).astype(np.uint32)
        pairs, _ = engine.find_pairs(
            [1, 2], np.array([200.0, 200.0]), chromas,
            screens, np.array([True, True]), fps.get,
            max_offset=offset, screen_off=offset)
        return pairs

    assert run(12) == [], "±12 抓不到偏移 30 帧的，这是现有行为"
    assert len(run(shift + 5)) == 1, "调大之后就该抓到 —— 否则这个设置是假的"


def test_find_pairs_can_be_stopped():
    """比对循环要能中途停下来 —— 大库上这一段能跑好几分钟。"""
    n = 400
    rng = np.random.default_rng(3)
    fps = {i + 1: rng.integers(0, 1 << 24, 600, dtype=np.uint32) for i in range(n)}
    seen = []

    def should_stop():
        seen.append(1)
        return len(seen) > 1        # 第二次问就喊停

    pairs, stats = engine.find_pairs(
        list(fps), np.linspace(200.0, 201.0, n),
        np.ones((n, 12), dtype=np.float32),
        np.zeros((n, engine.SCREEN_LEN), dtype=np.uint32),
        np.zeros(n, dtype=bool), fps.get, should_stop=should_stop)

    assert stats.cancelled is True
    assert len(seen) < n, "没在中途停下来，整个循环都跑完了"
    assert pairs == [] or all(isinstance(p, engine.Candidate) for p in pairs)


def test_find_pairs_handles_single_track():
    pairs, _stats = engine.find_pairs(
        [1], np.array([200.0]), np.zeros((1, 12), dtype=np.float32),
        np.zeros((1, engine.SCREEN_LEN), dtype=np.uint32),
        np.array([True]), lambda _: None)
    assert pairs == []


@needs_ffmpeg
def test_switching_scope_reanalyzes_each_files_old_parameters(library, store):
    first = str(library / "下载")
    second = str(library / "专辑")
    scanner = Scanner(store, [first])
    run_scan(scanner)
    assert len(store.matchable()) == 2

    settings_mod.save(store, {"min_duration": 20})
    scanner.roots = [second]
    run_scan(scanner)
    assert store.matchable() == []

    # 模拟重启后重新选择旧目录，全库的参数版本此时已被第二个目录更新。
    scanner = Scanner(store, [first])
    result = run_scan(scanner)
    assert result["last_result"]["analyzed"] == 2
    assert store.matchable() == []
    assert all(store.load_fp(row["id"]) is None for row in store.list_tracks()["items"])
    assert run_scan(scanner)["last_result"]["analyzed"] == 0

    settings_mod.save(store, {"min_duration": 0})
    run_scan(scanner)
    scanner.roots = [second]
    assert run_scan(scanner)["last_result"]["analyzed"] == 2
    assert len(store.matchable()) == 2
    assert run_scan(scanner)["last_result"]["analyzed"] == 0
