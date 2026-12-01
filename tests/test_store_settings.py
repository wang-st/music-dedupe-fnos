"""SQLite 索引与设置持久化。"""

from __future__ import annotations

import sqlite3
import time
from types import SimpleNamespace

import numpy as np
import pytest

from app import engine
from app import settings as settings_mod


def fake_stat(size=1000, mtime=None):
    return SimpleNamespace(st_size=size, st_mtime=mtime or time.time())


def sample(**kw):
    data = {
        "md5": "aaa", "pcm_md5": "bbb", "codec": "mp3", "bitrate": 320000,
        "duration": 200.0, "sample_rate": 44100, "channels": 2,
        "title": "夜曲", "artist": "歌手甲", "album": "专辑",
        "fp": np.arange(500, dtype=np.uint32),
        "chroma": np.linspace(0, 1, 12, dtype=np.float32),
        "error": None,
    }
    data.update(kw)
    return data


# ---------------------------------------------------------------- store

def test_upsert_and_get(store):
    tid = store.upsert("/m/a.mp3", fake_stat(), sample())
    row = store.get(tid)
    assert row["path"] == "/m/a.mp3"
    assert row["title"] == "夜曲"
    assert row["bitrate"] == 320000


def test_upsert_is_idempotent_on_path(store):
    first = store.upsert("/m/a.mp3", fake_stat(), sample())
    second = store.upsert("/m/a.mp3", fake_stat(size=2000), sample(title="改了"))
    assert first == second, "同一路径应更新而不是插入新行"
    assert store.get(first)["title"] == "改了"
    assert store.get(first)["size"] == 2000


def test_fp_roundtrip_survives_sqlite(store):
    """指纹是 BLOB 存的，字节序和 dtype 都不能错。"""
    fp = np.random.default_rng(0).integers(0, 1 << 24, 777, dtype=np.uint32)
    tid = store.upsert("/m/a.mp3", fake_stat(), sample(fp=fp))
    loaded = store.load_fp(tid)
    assert np.array_equal(loaded, fp)
    assert loaded.dtype == np.uint32


def test_load_fp_missing_returns_none(store):
    tid = store.upsert("/m/a.mp3", fake_stat(), sample(fp=None))
    assert store.load_fp(tid) is None
    assert store.load_fp(99999) is None


def test_screens_marks_short_fingerprints_unusable(store):
    long_fp = np.arange(engine.SCREEN_LEN + 50, dtype=np.uint32)
    short_fp = np.arange(10, dtype=np.uint32)
    a = store.upsert("/m/long.mp3", fake_stat(), sample(fp=long_fp))
    b = store.upsert("/m/short.mp3", fake_stat(), sample(fp=short_fp))

    mat, ok = store.screens([a, b], engine.SCREEN_LEN)
    assert mat.shape == (2, engine.SCREEN_LEN)
    assert ok[0] and not ok[1]
    assert np.array_equal(mat[0], long_fp[:engine.SCREEN_LEN])


def test_screens_follows_the_requested_length(store):
    """预筛长度要跟着对齐范围走，不能写死。"""
    fp = np.arange(900, dtype=np.uint32)
    tid = store.upsert("/m/a.mp3", fake_stat(), sample(fp=fp))

    want = engine.screen_len(120)
    mat, ok = store.screens([tid], want)
    assert mat.shape == (1, want) and ok[0]
    assert np.array_equal(mat[0], fp[:want])

    # 指纹不够长就不能参与预筛
    _, ok = store.screens([tid], 2000)
    assert not ok[0]


def test_mark_present_keeps_tracks_outside_scan_scope(store):
    a = store.upsert("/m/a.mp3", fake_stat(), sample())
    b = store.upsert("/m/b.mp3", fake_stat(), sample())

    store.mark_present(["/m/a.mp3"])
    assert store.stats()["tracks"] == 1
    assert store.get(b)["present"] == 0

    store.mark_present([])
    assert store.stats()["tracks"] == 0
    store.mark_present(["/m/a.mp3", "/m/b.mp3"])
    assert store.stats()["tracks"] == 2
    assert store.get(a)["present"] == 1


def test_pairs_replace_and_query(store):
    store.replace_pairs([engine.Candidate(1, 2, 0.01),
                         engine.Candidate(3, 2, 0.30)])
    assert len(store.pairs_below(0.35)) == 2
    assert len(store.pairs_below(0.05)) == 1

    # 应当是「替换」而不是「追加」
    store.replace_pairs([engine.Candidate(5, 6, 0.02)])
    rows = store.pairs_below(1.0)
    assert len(rows) == 1 and rows[0]["a"] == 5


def test_pairs_normalize_order(store):
    """(3,2) 应存成 (2,3)，否则同一对会被存两遍。"""
    store.replace_pairs([engine.Candidate(3, 2, 0.1)])
    row = store.pairs_below(1.0)[0]
    assert (row["a"], row["b"]) == (2, 3)


def test_delete_rows_cleans_pairs(store):
    a = store.upsert("/m/a.mp3", fake_stat(), sample())
    b = store.upsert("/m/b.mp3", fake_stat(), sample())
    store.replace_pairs([engine.Candidate(a, b, 0.01)])
    store.delete_rows([a])
    assert store.get(a) is None
    assert store.pairs_below(1.0) == []


def test_list_tracks_search_and_paging(store):
    for i in range(25):
        store.upsert(f"/m/{i:02d}.mp3", fake_stat(),
                     sample(title=f"歌{i}", artist="甲" if i % 2 else "乙"))
    page = store.list_tracks(size=10, page=1)
    assert page["total"] == 25 and len(page["items"]) == 10
    assert len(store.list_tracks(size=10, page=3)["items"]) == 5
    assert store.list_tracks(q="歌7")["total"] == 1
    assert store.list_tracks(q="甲")["total"] == 12


def test_list_tracks_hides_files_outside_scan_scope(store):
    store.upsert("/m/a.mp3", fake_stat(), sample())
    store.mark_present([])
    assert store.list_tracks()["total"] == 0


def test_meta_roundtrip(store):
    assert store.get_meta("nope") is None
    assert store.get_meta("nope", "默认") == "默认"
    store.set_meta("k", "v1")
    store.set_meta("k", "v2")
    assert store.get_meta("k") == "v2"


def test_reopening_existing_db_keeps_data(tmp_path):
    from app.store import Store
    path = str(tmp_path / "index.db")
    tid = Store(path).upsert("/m/a.mp3", fake_stat(), sample())
    assert Store(path).get(tid)["path"] == "/m/a.mp3"


# ---------------------------------------------------------------- settings

def test_defaults_cover_whole_schema():
    values = settings_mod.defaults()
    assert set(values) == {s["key"] for s in settings_mod.SCHEMA}


def test_env_override(monkeypatch):
    monkeypatch.setenv("THRESHOLD", "0.1")
    monkeypatch.setenv("SCAN_JOBS", "6")
    values = settings_mod.defaults()
    assert values["threshold"] == pytest.approx(0.1)
    assert values["jobs"] == 6


def test_env_override_ignores_garbage(monkeypatch):
    monkeypatch.setenv("THRESHOLD", "不是数字")
    assert settings_mod.defaults()["threshold"] == 0.22


@pytest.mark.parametrize("key,given,expect", [
    ("max_offset", 99999, 200),        # 夹到上限
    ("max_offset", -5, 5),             # 夹到下限
    ("max_offset", 40.7, 41),          # 整数型取整
    ("threshold", -1, 0.0),
    ("chroma_min", 5, 0.9),
])
def test_coerce_clamps(key, given, expect):
    assert settings_mod.coerce(key, given) == expect


def test_save_load_roundtrip(store):
    values, changed = settings_mod.save(store, {"max_offset": 120})
    assert values["max_offset"] == 120
    assert changed == {"match"}
    assert settings_mod.load(store)["max_offset"] == 120


def test_save_reports_scopes(store):
    _, changed = settings_mod.save(store, {"threshold": 0.1, "analyze_seconds": 60})
    assert changed == {"query", "analyze"}


def test_save_ignores_unknown_and_unchanged(store):
    _, changed = settings_mod.save(store, {"不存在的键": 1, "max_offset": 40})
    assert changed == set()


def test_save_ignores_non_numeric(store):
    _, changed = settings_mod.save(store, {"max_offset": "abc"})
    assert changed == set()
    assert settings_mod.load(store)["max_offset"] == 40


def test_load_survives_corrupt_json(store):
    store.set_meta("settings", "{这不是 json")
    assert settings_mod.load(store)["threshold"] == 0.22


def test_analyze_signature_only_tracks_analyze_scope(store):
    base = settings_mod.load(store)
    sig = settings_mod.analyze_signature(base)

    after_match, _ = settings_mod.save(store, {"max_offset": 120})
    assert settings_mod.analyze_signature(after_match) == sig, "配对参数不该让指纹作废"

    after_analyze, _ = settings_mod.save(store, {"analyze_seconds": 60})
    assert settings_mod.analyze_signature(after_analyze) != sig


# ---------------------------------------------------------------- 增量配对

def test_add_pairs_is_incremental(store):
    """边算边写：不该像 replace 那样先清空。"""
    r = store.next_round()
    store.add_pairs([engine.Candidate(1, 2, 0.1)], r)
    assert len(store.pairs_below(1.0)) == 1
    store.add_pairs([engine.Candidate(3, 4, 0.2)], r)
    assert len(store.pairs_below(1.0)) == 2


def test_add_pairs_keeps_smaller_ber(store):
    r = store.next_round()
    store.add_pairs([engine.Candidate(1, 2, 0.30)], r)
    store.add_pairs([engine.Candidate(2, 1, 0.05)], r)   # 顺序反过来也算同一对
    rows = store.pairs_below(1.0)
    assert len(rows) == 1
    assert rows[0]["ber"] == pytest.approx(0.05)


def test_rescan_keeps_old_results_visible_until_done(store):
    """这是轮次机制存在的理由：重扫时结果不该先消失一段时间。"""
    first = store.next_round()
    store.add_pairs([engine.Candidate(1, 2, 0.1),
                     engine.Candidate(3, 4, 0.1)], first)
    assert len(store.pairs_below(1.0)) == 2

    second = store.next_round()
    # 新一轮才刚开始，只确认了一对 —— 旧的两对都还应该看得见
    store.add_pairs([engine.Candidate(1, 2, 0.1)], second)
    assert len(store.pairs_below(1.0)) == 2, "重扫途中旧结果不该消失"

    # 这一轮结束，没被重新确认的那对才清掉
    store.finish_round(second)
    rows = store.pairs_below(1.0)
    assert len(rows) == 1 and (rows[0]["a"], rows[0]["b"]) == (1, 2)


def test_next_round_increments(store):
    assert store.next_round() < store.next_round() < store.next_round()


def test_pairs_keep_first_discovery_time_on_rescan(store):
    before = time.time()
    store.add_pairs([engine.Candidate(1, 2, 0.2)], store.next_round())
    discovered_at = store.pairs_below(1.0)[0]["discovered_at"]
    assert before <= discovered_at <= time.time()

    store.conn().execute("UPDATE pairs SET discovered_at = 123")
    store.add_pairs([engine.Candidate(2, 1, 0.1)], store.next_round())
    assert store.pairs_below(1.0)[0]["discovered_at"] == 123


def test_existing_pairs_gain_discovery_column_without_losing_results(tmp_path):
    from app.store import Store

    path = str(tmp_path / "legacy.db")
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE pairs (a INTEGER, b INTEGER, ber REAL, "
                     "round INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (a, b))")
        conn.execute("INSERT INTO pairs VALUES (1, 2, 0.1, 1)")

    migrated = Store(path)
    row = migrated.pairs_below(1.0)[0]
    assert (row["a"], row["b"], row["ber"], row["discovered_at"]) == (1, 2, 0.1, 0)
    migrated.add_pairs([engine.Candidate(3, 4, 0.1)], migrated.next_round())
    assert migrated.pairs_below(1.0)[1]["discovered_at"] > 0
    assert len(Store(path).pairs_below(1.0)) == 2


def test_legacy_tool_diagnostics_move_to_warnings_without_changing_text(tmp_path):
    from app.store import Store

    path = str(tmp_path / "legacy.db")
    messages = (
        "ffmpeg 退出码 0\n[mjpeg] invalid len",
        "ffprobe 退出码 0\n[mjpeg] invalid len",
        "提取封面：ffmpeg 退出码 1\nInvalid data found",
        "ffprobe 退出码 1\nNo such file or directory",
    )
    with sqlite3.connect(path) as conn:
        conn.execute("""CREATE TABLE activity_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT, created_at REAL NOT NULL, level TEXT NOT NULL,
            message TEXT NOT NULL, path TEXT)""")
        conn.executemany("INSERT INTO activity_log (created_at, level, message, path) "
                         "VALUES (1, 'error', ?, '/m/a.mp3')", [(m,) for m in messages])

    migrated = Store(path)
    for store in (migrated, Store(path)):
        rows = store.list_logs("", 1, 50)["items"][::-1]
        assert [row["message"] for row in rows] == list(messages)
        assert [row["level"] for row in rows] == ["warning", "warning", "warning", "error"]
        assert all(row["created_at"] == 1 and row["path"] == "/m/a.mp3" for row in rows)


def test_analysis_cache_is_keyed_by_parameters(store):
    store.upsert("/m/a.mp3", fake_stat(), sample(), analyze_signature="old")
    assert "/m/a.mp3" in store.known("old")
    assert store.known("new") == {}
    store.upsert("/m/a.mp3", fake_stat(), sample(), analyze_signature="new")
    assert store.known("old") == {}
    assert "/m/a.mp3" in store.known("new")


def test_legacy_tracks_keep_data_but_require_analysis_version(tmp_path):
    from app.store import Store
    path = str(tmp_path / "legacy.db")
    with sqlite3.connect(path) as c:
        c.execute("""CREATE TABLE tracks (
            id INTEGER PRIMARY KEY, path TEXT UNIQUE NOT NULL,
            size INTEGER DEFAULT 0, mtime REAL DEFAULT 0,
            md5 TEXT, pcm_md5 TEXT, duration REAL DEFAULT 0,
            present INTEGER DEFAULT 1, fp BLOB)""")
        c.execute("INSERT INTO tracks (path, fp) VALUES (?, ?)", ("/m/a.mp3", b"old-fingerprint"))
    store = Store(path)
    row = store.conn().execute("SELECT path, fp, analyze_signature FROM tracks").fetchone()
    assert row["path"] == "/m/a.mp3" and row["fp"] == b"old-fingerprint"
    assert row["analyze_signature"] == ""
    assert store.known("current") == {}
    reopened = Store(path)
    assert reopened.known("current") == {}
