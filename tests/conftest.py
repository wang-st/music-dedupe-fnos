"""共享 fixture。

测试会真的用 ffmpeg 合成音频再走完整流程 —— 指纹算法的正确性没法靠 mock 验证，
必须拿真实的编码产物来测（mp3 和 flac 解出来的采样值本来就不一样，这正是重点）。
"""

from __future__ import annotations

import shutil
import subprocess

import pytest

pytest.importorskip("numpy")

HAS_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None
needs_ffmpeg = pytest.mark.skipif(not HAS_FFMPEG, reason="需要 ffmpeg")

# 短一点，跑得快；12 秒足够产生 100+ 帧指纹
CLIP_SECONDS = 12


def _synth(path, freqs, seconds=CLIP_SECONDS, noise="pink", tremolo=3.0):
    """合成一段有结构的"歌"。纯正弦的色度太单调，加噪声和颤音才像真音乐。"""
    inputs = []
    for f in freqs:
        inputs += ["-f", "lavfi", "-i", f"sine=f={f}:d={seconds}"]
    inputs += ["-f", "lavfi", "-i", f"anoisesrc=d={seconds}:c={noise}:a=0.12"]
    labels = "".join(f"[{i}]" for i in range(len(freqs) + 1))
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", *inputs,
         "-filter_complex",
         f"{labels}amix=inputs={len(freqs) + 1}:duration=first,"
         f"tremolo=f={tremolo}:d=0.8,highpass=f=60",
         "-ar", "44100", str(path)],
        check=True, capture_output=True,
    )
    return path


def _encode(src, dst, *args):
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(src), *args, str(dst)],
                   check=True, capture_output=True)
    return dst


@pytest.fixture(scope="session")
def library(tmp_path_factory):
    """一个小曲库：两首不同的歌，其中第一首有 3 个不同压制的副本。

    返回 (音乐目录, 期望分组)。期望分组用相对路径表示。
    """
    if not HAS_FFMPEG:
        pytest.skip("需要 ffmpeg")

    root = tmp_path_factory.mktemp("music")
    (root / "专辑").mkdir()
    (root / "下载").mkdir()

    a = _synth(tmp_path_factory.mktemp("src") / "a.wav", [220, 262, 330, 392])
    b = _synth(tmp_path_factory.mktemp("src2") / "b.wav", [247, 294, 370, 440],
               noise="brown", tremolo=5.0)

    # 同一首歌的三种压制
    _encode(a, root / "专辑" / "01.mp3", "-b:a", "320k",
            "-metadata", "title=夜曲", "-metadata", "artist=歌手甲")
    _encode(a, root / "下载" / "nocturne.flac", "-c:a", "flac")
    _encode(a, root / "下载" / "低码率.mp3", "-b:a", "96k")
    # 另一首歌，只有一个副本
    _encode(b, root / "专辑" / "02.mp3", "-b:a", "320k", "-metadata", "title=晴天")

    return root


@pytest.fixture
def store(tmp_path):
    from app.store import Store
    return Store(str(tmp_path / "index.db"))
