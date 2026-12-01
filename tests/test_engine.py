"""指纹与比对的核心正确性。

这里的两条断言是整个项目的立身之本：
  · 同一录音的不同压制，BER 必须很低
  · 不同的歌，BER 必须接近随机（0.5）
中间那段空档就是阈值的生存空间。
"""

from __future__ import annotations

import subprocess
import sys
import threading
import time

import numpy as np
import pytest

from app import engine
from tests.conftest import needs_ffmpeg

# ---------------------------------------------------------------- 外部进程

SLEEPER = [sys.executable, "-c", "import time; time.sleep(30)"]


def test_run_tool_kills_the_process_on_cancel():
    """点停止时必须把 ffmpeg 杀掉，不能等它自己跑完。"""
    cancel = threading.Event()
    threading.Timer(0.3, cancel.set).start()

    t0 = time.monotonic()
    with pytest.raises(engine.Cancelled):
        engine.run_tool(SLEEPER, timeout=60, cancel=cancel)
    assert time.monotonic() - t0 < 5, "取消之后还在等进程自然结束"


def test_run_tool_still_honours_timeout():
    cmd = [sys.executable, "-c",
           "import sys, time; print('decoder timeout detail', file=sys.stderr, flush=True); time.sleep(30)"]
    with pytest.raises(subprocess.TimeoutExpired) as caught:
        engine.run_tool(cmd, timeout=0.5)
    assert b"decoder timeout detail" in caught.value.stderr


def test_run_tool_returns_output():
    code, out = engine.run_tool([sys.executable, "-c", "print('嗨')"], timeout=30)
    assert code == 0 and out.decode().strip() == "嗨"


# ---------------------------------------------------------------- 纯算法

def test_similarity_mapping():
    # BER 0 → 完全相同；BER 0.5（随机）→ 0；负数要夹住
    assert engine.similarity(0.0) == 1.0
    assert engine.similarity(0.5) == 0.0
    assert engine.similarity(0.9) == 0.0
    assert engine.similarity(0.22) == pytest.approx(0.56)


def test_best_ber_identical_is_zero():
    rng = np.random.default_rng(0)
    fp = rng.integers(0, 1 << 24, 500, dtype=np.uint32)
    assert engine.best_ber(fp, fp.copy()) == 0.0


def test_best_ber_random_near_half():
    rng = np.random.default_rng(1)
    a = rng.integers(0, 1 << 24, 800, dtype=np.uint32)
    b = rng.integers(0, 1 << 24, 800, dtype=np.uint32)
    assert 0.42 < engine.best_ber(a, b) < 0.58


@pytest.mark.parametrize("shift", [1, 5, 17, -3, -20])
def test_best_ber_recovers_alignment(shift):
    """错位的指纹要靠滑动对齐找回来 —— 这个指纹差 1 帧 BER 就跳到 0.4。"""
    rng = np.random.default_rng(2)
    fp = rng.integers(0, 1 << 24, 600, dtype=np.uint32)
    shifted = np.roll(fp, shift)
    assert engine.best_ber(fp, shifted, max_offset=40) < 0.05


def test_best_ber_too_short_returns_one():
    rng = np.random.default_rng(3)
    tiny = rng.integers(0, 1 << 24, 20, dtype=np.uint32)
    assert engine.best_ber(tiny, tiny.copy(), max_offset=40) == 1.0


@pytest.mark.parametrize("length", [80, 100, 160, 400])
def test_short_tracks_still_comparable(length):
    """短曲子应该自动收窄搜索范围，而不是被静默排除。"""
    rng = np.random.default_rng(7)
    fp = rng.integers(0, 1 << 24, length, dtype=np.uint32)
    assert engine.best_ber(fp, fp.copy(), max_offset=40) == 0.0


def test_large_max_offset_does_not_exclude_short_tracks():
    """把 max_offset 调大不该让短曲子悄悄失效。"""
    rng = np.random.default_rng(8)
    fp = rng.integers(0, 1 << 24, 120, dtype=np.uint32)
    assert engine.best_ber(fp, fp.copy(), max_offset=200) == 0.0


def test_fingerprint_deterministic():
    rng = np.random.default_rng(4)
    pcm = rng.standard_normal(engine.SR * 5).astype(np.float32)
    one = engine.fingerprint(pcm)
    two = engine.fingerprint(pcm)
    assert one is not None
    assert np.array_equal(one[0], two[0])
    assert np.allclose(one[1], two[1])


def test_fingerprint_too_short_returns_none():
    assert engine.fingerprint(np.zeros(engine.FRAME, dtype=np.float32)) is None


def test_fingerprint_shape():
    pcm = np.random.default_rng(5).standard_normal(engine.SR * 4).astype(np.float32)
    bits, chroma = engine.fingerprint(pcm)
    n_frames = (len(pcm) - engine.FRAME) // engine.HOP + 1
    assert bits.shape == (n_frames - 1,)
    assert bits.dtype == np.uint32
    assert (bits >> 24 == 0).all(), "只应占用低 24 位"
    assert chroma.shape == (12,)


def test_volume_invariance():
    """逐帧归一化应当抵消音量差异。"""
    pcm = np.random.default_rng(6).standard_normal(engine.SR * 15).astype(np.float32)
    loud, _ = engine.fingerprint(pcm)
    quiet, _ = engine.fingerprint((pcm * 0.05).astype(np.float32))
    assert engine.best_ber(loud, quiet, max_offset=5) < 0.02


def test_keeper_key_prefers_lossless_then_bitrate():
    flac = {"codec": "flac", "bitrate": 900_000, "size": 30_000_000,
            "duration": 200, "path": "/m/a.flac"}
    mp3_hi = {"codec": "mp3", "bitrate": 320_000, "size": 8_000_000,
              "duration": 200, "path": "/m/a.mp3"}
    mp3_lo = {"codec": "mp3", "bitrate": 128_000, "size": 3_000_000,
              "duration": 200, "path": "/m/b.mp3"}
    ranked = sorted([mp3_lo, flac, mp3_hi], key=engine.keeper_key)
    assert [r["codec"] for r in ranked] == ["flac", "mp3", "mp3"]
    assert ranked[1] is mp3_hi


def test_union_find():
    uf = engine.UnionFind([1, 2, 3, 4])
    uf.union(1, 2)
    uf.union(3, 4)
    assert uf.find(1) == uf.find(2)
    assert uf.find(1) != uf.find(3)
    uf.union(2, 3)
    assert len({uf.find(i) for i in (1, 2, 3, 4)}) == 1


# ---------------------------------------------------------------- 真实音频

@needs_ffmpeg
def test_probe_reads_tags(library):
    meta = engine.probe(str(library / "专辑" / "01.mp3"))
    assert meta is not None
    assert meta["codec"] == "mp3"
    assert meta["title"] == "夜曲"
    assert meta["artist"] == "歌手甲"
    assert meta["duration"] > 10


@needs_ffmpeg
@pytest.mark.parametrize(("reader", "tool"), [(engine.probe, "ffprobe"), (engine.decode, "ffmpeg")])
def test_missing_file_returns_none_with_tool_diagnostics(tmp_path, reader, tool):
    messages = []
    path = str(tmp_path / "不存在.mp3")
    assert reader(path, on_error=messages.append) is None
    message, = messages
    assert message.startswith(f"{tool} 退出码 ")
    assert "No such file or directory" in message


@needs_ffmpeg
def test_probe_garbage_file_returns_none(tmp_path):
    bad = tmp_path / "坏文件.mp3"
    bad.write_bytes(b"\x00\xff" * 5000)
    assert engine.probe(str(bad)) is None


@needs_ffmpeg
def test_analyze_produces_fingerprint(library):
    out = engine.analyze(str(library / "专辑" / "01.mp3"))
    assert out["error"] is None
    assert out["decoded"] is True
    assert out["md5"] and out["pcm_md5"]
    assert out["fp"] is not None and len(out["fp"]) > 80
    assert out["chroma"].shape == (12,)


@needs_ffmpeg
def test_analyze_respects_min_duration(library):
    """短于阈值的只留元信息，不做指纹，但仍算成功。"""
    out = engine.analyze(str(library / "专辑" / "01.mp3"), min_duration=9999)
    assert out["error"] is None
    assert not out.get("decoded")
    assert out["fp"] is None
    assert out["duration"] > 0          # 元信息还在，歌曲列表里能看到


@needs_ffmpeg
def test_analyze_seconds_limits_length(library):
    src = str(library / "专辑" / "01.mp3")
    short = engine.analyze(src, analyze_seconds=4)
    full = engine.analyze(src, analyze_seconds=12)
    assert len(short["fp"]) < len(full["fp"])


@needs_ffmpeg
def test_same_recording_different_encoding_matches(library):
    """核心承诺一：同一录音的不同压制必须判为相同。"""
    mp3 = engine.analyze(str(library / "专辑" / "01.mp3"))
    flac = engine.analyze(str(library / "下载" / "nocturne.flac"))
    low = engine.analyze(str(library / "下载" / "低码率.mp3"))

    assert engine.best_ber(mp3["fp"], flac["fp"]) < 0.05
    assert engine.best_ber(mp3["fp"], low["fp"]) < 0.15
    # 换算成页面上的相似率应当很高
    assert engine.similarity(engine.best_ber(mp3["fp"], flac["fp"])) > 0.9


@needs_ffmpeg
def test_different_songs_do_not_match(library):
    """核心承诺二：不同的歌必须远离阈值。"""
    a = engine.analyze(str(library / "专辑" / "01.mp3"))
    b = engine.analyze(str(library / "专辑" / "02.mp3"))
    ber = engine.best_ber(a["fp"], b["fp"])
    assert ber > 0.30, f"不同的歌 BER 只有 {ber:.3f}，离阈值太近"
    assert engine.similarity(ber) < 0.4


@needs_ffmpeg
def test_retagging_does_not_change_audio_hash(library, tmp_path):
    """改标签不该影响解码后的 PCM —— 这是第 2 层判定的前提。"""
    import subprocess
    src = library / "专辑" / "01.mp3"
    retagged = tmp_path / "改了标签.mp3"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(src), "-c:a", "copy",
                    "-metadata", "title=完全不同的名字",
                    "-metadata", "artist=盗版组", str(retagged)],
                   check=True, capture_output=True)

    original = engine.analyze(str(src))
    changed = engine.analyze(str(retagged))
    assert original["md5"] != changed["md5"], "文件本身应该不同"
    assert original["pcm_md5"] == changed["pcm_md5"], "音频流应该完全一致"


def test_parallel_find_pairs_matches_serial_and_reports_incrementally():
    rng = np.random.default_rng(11)
    n = 900
    ids = list(range(1, n + 1))
    # 造 n/3 组三胞胎，时长各不相同，保证候选窗口里一直有活干
    fps, chromas, durations = {}, [], []
    for i in range(n):
        g = i // 3
        if i % 3 == 0:
            base = rng.integers(0, 1 << 24, 400, dtype=np.uint32)
            chroma = rng.random(12).astype(np.float32)
            dur = 100.0 + g * 0.4
            fps[f"base{g}"] = (base, chroma, dur)
        base, chroma, dur = fps[f"base{g}"]
        fps[i + 1] = np.roll(base, i % 3)
        chromas.append(chroma)
        durations.append(dur)

    screens = np.stack([fps[i][:engine.SCREEN_LEN] for i in ids])
    screen_ok = np.arange(n) % 3 != 2
    for track_id in ids[2::3]:
        fps[track_id] = fps[track_id][:200]
    args = (ids, np.array(durations), np.stack(chromas), screens, screen_ok, fps.get)
    expected, serial = engine.find_pairs(*args)
    batches = []
    pairs, parallel = engine.find_pairs(*args, workers=2, on_pairs=batches.append)

    assert len(pairs) == n
    assert pairs == expected
    assert parallel.pairs_screened == serial.pairs_screened > 0
    assert parallel.pairs_verified == serial.pairs_verified
    assert parallel.pairs_matched == serial.pairs_matched
    assert len(batches) > 1, "结果应当分批交出，否则用户还是要干等到最后"
    assert [pair for batch in batches for pair in batch] == pairs

    cancel = threading.Event()
    saved = []

    def save_and_stop(batch):
        saved.extend(batch)
        cancel.set()

    stopped, stats = engine.find_pairs(
        *args, workers=2, on_pairs=save_and_stop, should_stop=cancel.is_set)
    assert stats.cancelled
    assert 0 < len(stopped) < len(expected)
    assert stopped == saved == expected[:len(stopped)]
