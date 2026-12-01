"""音频指纹提取与重复检测。

指纹：解码成 11025Hz 单声道 → 去掉开头静音 → 4096 点 FFT（帧移 1024）
→ 把 80-2000Hz 折叠成 12 个半音类（色度）→ 每帧 24 bit 子指纹。

比对：在 ±maxOffset 帧内滑动对齐，取最小误码率（BER）。
实测同一录音的不同压制 BER 在 0.2%-7%，不同的歌约 40%。
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import dataclass, field
from itertools import islice

import numpy as np

# ---------------------------------------------------------------- 参数

SR = 11025
FRAME = 4096
HOP = 1024                # 约 10.8 帧/秒
BITS = 24
MASK = np.uint32(0xFFFFFF)
MAX_ANALYZE_SEC = 240     # 每首最多分析前 4 分钟（默认值，可被设置覆盖）
MIN_FREQ, MAX_FREQ = 80, 2000

SCREEN_WIN = 296          # 预筛实际参与比对的帧数
SCREEN_OFF = 12           # 预筛的对齐搜索范围，默认值；实际跟随设置里的 max_offset
SCREEN_LEN = SCREEN_WIN + 2 * SCREEN_OFF   # = 320，预筛需要读的帧数


def screen_len(offset: int) -> int:
    """预筛矩阵要多少帧才够在 ±offset 内滑动。

    这个必须跟着 max_offset 走：预筛写死 ±12 的话，偏移再大的重复在预筛
    就被判成不相干了，完整比对根本轮不上 —— 界面上那个「对齐搜索范围」
    滑块拖到 40、120、200 全都不起作用，纯粹是个假开关。
    """
    return SCREEN_WIN + 2 * max(1, int(offset))

AUDIO_EXTS = {
    "mp3", "flac", "m4a", "aac", "wav", "ogg", "oga", "opus",
    "wma", "ape", "alac", "aiff", "aif", "dsf", "dff", "mp4", "wv",
}

LOSSLESS = {"flac", "alac", "wav", "aiff", "ape", "wavpack",
            "pcm_s16le", "pcm_s24le", "tta"}

# ---------------------------------------------------------------- 预计算

_freqs = np.arange(FRAME // 2 + 1) * SR / FRAME
CHROMA_BIN = np.full(FRAME // 2 + 1, -1, dtype=np.int8)
_m = (_freqs >= MIN_FREQ) & (_freqs <= MAX_FREQ)
_m[0] = False
CHROMA_BIN[_m] = np.round(69 + 12 * np.log2(_freqs[_m] / 440)).astype(int) % 12
# 每个半音类对应哪些 FFT bin，提前存成布尔矩阵，省得每帧现算
CHROMA_MASKS = np.stack([c == CHROMA_BIN for c in range(12)])
HANN = 0.5 - 0.5 * np.cos(2 * np.pi * np.arange(FRAME) / (FRAME - 1))

if hasattr(np, "bitwise_count"):
    popcount = np.bitwise_count
else:  # numpy < 2.0 的退路
    _POP = np.array([bin(i).count("1") for i in range(256)], dtype=np.uint8)

    def popcount(a):
        return (_POP[a & 0xFF].astype(np.uint16)
                + _POP[(a >> 8) & 0xFF] + _POP[(a >> 16) & 0xFF])


# ---------------------------------------------------------------- 解码 / 探测

class Cancelled(Exception):
    """用户中止了扫描。

    这不是失败 —— 调用方要区分开，否则被打断的文件会被记成「无法解析」，
    下次扫描还得再啃一遍。
    """


def tool_diagnostic(message: str, stderr: bytes = b"") -> str:
    # 损坏的文件可能产生大量重复报错，保留结尾的 4 KiB 便于排查。
    detail = stderr[-4096:].decode("utf-8", errors="replace").strip()
    return f"{message}\n{detail}" if detail else message


def run_tool(cmd: list[str], timeout: float, cancel=None, *,
             on_error: Callable[[str], None] | None = None) -> tuple[int, bytes]:
    """跑 ffmpeg/ffprobe，等待期间响应取消。

    subprocess.run 一旦启动就只能等它跑完 —— 解码一首大 FLAC 要几十秒，
    并发跑着 8 个的时候点「停止」，得等这一整批自然结束，用起来就是停不掉。
    这里改成自己轮询，取消时直接把进程杀掉。
    """
    with subprocess.Popen(cmd, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE) as proc:
        deadline = time.monotonic() + timeout
        while True:
            try:
                out, stderr = proc.communicate(timeout=0.2)
            except subprocess.TimeoutExpired:
                # communicate 支持超时后接着调，缓冲区不会丢
                if cancel is not None and cancel.is_set():
                    proc.kill()
                    proc.communicate()
                    raise Cancelled from None
                if time.monotonic() >= deadline:
                    proc.kill()
                    out, stderr = proc.communicate()
                    raise subprocess.TimeoutExpired(cmd, timeout, output=out, stderr=stderr) from None
                continue
            if on_error is not None and (proc.returncode or stderr):
                on_error(tool_diagnostic(f"{cmd[0]} 退出码 {proc.returncode}", stderr))
            return proc.returncode, out


def _read_audio_tool(cmd: list[str], timeout: float, cancel, on_error) -> bytes | None:
    try:
        code, stdout = run_tool(cmd, timeout, cancel, on_error=on_error)
        return stdout if code == 0 else None
    except subprocess.TimeoutExpired as exc:
        if on_error is not None:
            on_error(tool_diagnostic(f"{cmd[0]} 执行超时（{timeout} 秒）", exc.stderr or b""))
    except (subprocess.SubprocessError, OSError) as exc:
        if on_error is not None:
            on_error(f"{cmd[0]} 执行失败：{exc}")
    return None


def probe(path: str, cancel=None, *, on_error=None) -> dict | None:
    """用 ffprobe 取格式信息和标签。"""
    stdout = _read_audio_tool(
        ["ffprobe", "-v", "error", "-select_streams", "a:0",
         "-show_entries",
         "format=duration,bit_rate:format_tags=title,artist,album:"
         "stream=codec_name,sample_rate,channels,bit_rate",
         "-of", "json", path],
        timeout=60, cancel=cancel, on_error=on_error,
    )
    if stdout is None:
        return None
    try:
        j = json.loads(stdout)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        if on_error is not None:
            on_error(f"ffprobe 返回的音频信息无法读取：{exc}")
        return None

    streams = j.get("streams")
    if not streams:
        if on_error is not None:
            on_error("ffprobe 未发现音轨")
        return None
    s = streams[0]
    f = j.get("format") or {}
    tags = {k.lower(): v for k, v in (f.get("tags") or {}).items()}

    def num(*vals):
        for v in vals:
            try:
                return float(v)
            except (TypeError, ValueError):
                continue
        return 0.0

    return {
        "codec": s.get("codec_name") or "",
        "sample_rate": int(num(s.get("sample_rate"))),
        "channels": int(num(s.get("channels"))),
        "duration": num(f.get("duration")),
        "bitrate": int(num(s.get("bit_rate"), f.get("bit_rate"))),
        "title": tags.get("title") or "",
        "artist": tags.get("artist") or "",
        "album": tags.get("album") or "",
    }


def decode(path: str, seconds: int = MAX_ANALYZE_SEC,
           cancel=None, *, on_error=None) -> np.ndarray | None:
    """解码 → 去掉开头静音 → 单声道 11025Hz float32。"""
    stdout = _read_audio_tool(
        ["ffmpeg", "-v", "error", "-nostdin", "-i", path,
         "-map", "0:a:0",
         "-af", "silenceremove=start_periods=1:start_duration=0:"
                "start_threshold=-50dB:detection=peak",
         "-t", str(int(seconds)),
         "-ac", "1", "-ar", str(SR), "-f", "f32le", "-"],
        timeout=300, cancel=cancel, on_error=on_error,
    )
    if stdout is None:
        return None
    pcm = np.frombuffer(stdout[: len(stdout) // 4 * 4], dtype="<f4")
    return pcm if np.isfinite(pcm).all() else np.nan_to_num(pcm)


def fingerprint(pcm: np.ndarray) -> tuple[np.ndarray, np.ndarray] | None:
    """返回 (每帧 24bit 子指纹 uint32, 平均色度向量 float32[12])。"""
    n_frames = (len(pcm) - FRAME) // HOP + 1
    if n_frames < 8:
        return None

    # 零拷贝分帧：整段音频变成 (n_frames, FRAME) 的滑动窗口视图
    frames = np.lib.stride_tricks.as_strided(
        pcm, shape=(n_frames, FRAME),
        strides=(pcm.strides[0] * HOP, pcm.strides[0]),
    )

    # 太长的曲子分块做 FFT，避免一次性分配几百 MB
    chroma = np.empty((n_frames, 12), dtype=np.float64)
    step = 512
    for a in range(0, n_frames, step):
        b = min(a + step, n_frames)
        power = np.abs(np.fft.rfft(frames[a:b] * HANN, axis=1)) ** 2
        for c in range(12):
            chroma[a:b, c] = power[:, CHROMA_MASKS[c]].sum(axis=1)

    chroma = np.log1p(chroma * 1e6)
    mx = chroma.max(axis=1, keepdims=True)
    np.divide(chroma, mx, out=chroma, where=mx > 0)   # 逐帧归一化，抵消音量差异

    cur, prev = chroma[1:], chroma[:-1]
    bits = np.zeros(n_frames - 1, dtype=np.uint32)
    for m in range(12):
        # 12 位比相邻音级，12 位比与上一帧的变化
        bits |= (cur[:, m] > cur[:, (m + 1) % 12]).astype(np.uint32) << np.uint32(m)
        bits |= (cur[:, m] > prev[:, m]).astype(np.uint32) << np.uint32(12 + m)

    return bits, chroma.mean(axis=0).astype(np.float32)


def analyze(path: str, analyze_seconds: int = MAX_ANALYZE_SEC,
            min_duration: float = 0, cancel=None, *, on_error=None) -> dict:
    """完整分析一个文件。

    异常都收敛成 error 字段，不往外抛 —— 只有 Cancelled 例外，
    被中止的文件不该留下任何结论。
    """
    meta = probe(path, cancel=cancel, on_error=on_error)
    if meta is None:
        return {"error": "无法解析"}

    out = dict(meta, md5=None, pcm_md5=None, fp=None, chroma=None, error=None)
    with open(path, "rb") as fh:
        h = hashlib.md5()
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            if cancel is not None and cancel.is_set():
                raise Cancelled       # 网络盘上算一个大文件的 md5 也要好几秒
            h.update(chunk)
        out["md5"] = h.hexdigest()

    # 太短的只留元信息，不做指纹（仍会出现在歌曲列表里，只是不参与查重）
    if min_duration and 0 < meta["duration"] < min_duration:
        out["error"] = None
        return out

    pcm = decode(path, analyze_seconds, cancel=cancel, on_error=on_error)
    if pcm is None:
        out["error"] = "无法解码"
        return out
    out["decoded"] = True
    if len(pcm) < FRAME:
        # 静音或采样不足的文件可以正常解码，不能用空 PCM 的哈希判为重复。
        return out

    out["pcm_md5"] = hashlib.md5(pcm.tobytes()).hexdigest()
    fp = fingerprint(pcm)
    if fp is not None:
        out["fp"], out["chroma"] = fp
    return out


# ---------------------------------------------------------------- 比对

MIN_COMPARE_FRAMES = 80   # 少于这么多帧，BER 就没有统计意义了（约 7.5 秒）


def best_ber(a: np.ndarray, b: np.ndarray, max_offset: int = 40) -> float:
    """在 ±max_offset 帧内滑动对齐，返回最小误码率。

    必须逐帧全扫：这个指纹错开 1 帧误码率就从 0.00 跳到 0.40，
    步长 >1 的粗扫会直接错过正确对齐点。

    短曲子会自动收窄搜索范围而不是拒绝比对 —— 否则把 max_offset 调到 120
    就会静默地让 30 秒以下的曲子全部不参与查重，用户完全看不出发生了什么。
    """
    n = min(len(a), len(b))
    if n < MIN_COMPARE_FRAMES:
        return 1.0

    # 留够比对区间，剩下的才能拿来滑动
    eff = max(0, min(max_offset, (n - MIN_COMPARE_FRAMES) // 2))
    if eff == 0:
        err = popcount((a[:n] ^ b[:n]) & MASK).sum(dtype=np.int64)
        return float(err) / (n * BITS)

    core = a[eff:n - eff]
    w = len(core)
    # 把 b 做成 (2*eff+1, w) 的滑动窗口视图，一次 XOR + popcount 算完所有偏移
    win = np.lib.stride_tricks.as_strided(
        b, shape=(2 * eff + 1, w), strides=(b.strides[0], b.strides[0]),
    )
    err = popcount((win ^ core) & MASK).sum(axis=1, dtype=np.int64)
    return float(err.min()) / (w * BITS)


def similarity(ber: float) -> float:
    """把误码率换算成给人看的相似率。

    24 bit 随机比对期望 BER=0.5，所以 0.5 才是「毫无关系」的基准，
    直接用 1-BER 会把不相干的歌也显示成 60%。这里映射到 [0,1]：
    同一录音 → 86%-100%，不同的歌 → 20% 上下。
    """
    return max(0.0, min(1.0, 1 - 2 * ber))


@dataclass
class Candidate:
    """一条待确认的重复关系。"""
    a: int
    b: int
    ber: float


@dataclass
class MatchStats:
    pairs_screened: int = 0
    pairs_verified: int = 0
    pairs_matched: int = 0
    exact_pairs: int = 0
    seconds: float = 0.0
    cancelled: bool = False
    notes: list[str] = field(default_factory=list)


def find_pairs(
    ids: list[int],
    durations: np.ndarray,
    chromas: np.ndarray,
    screens: np.ndarray,
    screen_ok: np.ndarray,
    load_fp,
    *,
    ceiling: float = 0.35,
    dur_tolerance: float = 0.06,
    dur_floor: float = 6.0,
    max_offset: int = 40,
    chroma_min: float = 0.3,
    screen_off: int = SCREEN_OFF,
    progress=None,
    on_pairs=None,
    should_stop=None,
    workers: int = 1,
) -> tuple[list[Candidate], MatchStats]:
    """分级流水线找出所有 BER <= ceiling 的配对。

    大库里两两全比是不现实的（2 万首 = 2 亿对），所以逐级收窄：
      1. 时长窗口   —— 按时长排序后只看邻近的，绝大多数对根本不用碰
      2. 色度相关   —— 12 维向量，整窗一次矩阵乘算完
      3. 短指纹预筛 —— 只用开头 320 帧、±12 偏移，对整窗批量算
      4. 完整比对   —— 只有活到这一步的才从库里读完整指纹

    ceiling 存得比实际阈值宽，UI 上调阈值就不用重算。

    on_pairs 会被定期调用，把刚找到的一批配对交出去 —— 大库比对要跑几分钟，
    让用户全程盯着空白页面是不合理的，结果应当边算边出。
    并行时 load_fp 在工作线程调用，on_pairs 和 progress 仍由调用线程执行。

    should_stop 同理：这个循环一跑就是几分钟，不给它一个抬头看信号的机会，
    「停止」按钮在整个比对阶段就是个摆设。中止时已算出的部分照常返回。
    """
    t0 = time.perf_counter()
    stats = MatchStats()
    n = len(ids)
    out: list[Candidate] = []
    if n < 2:
        return out, stats

    order = np.argsort(durations, kind="stable")
    dur_sorted = durations[order]

    # 色度向量中心化 + 归一化，之后相关系数就是一次点积
    cn = chromas - chromas.mean(axis=1, keepdims=True)
    norm = np.linalg.norm(cn, axis=1, keepdims=True)
    cn = np.divide(cn, norm, out=np.zeros_like(cn), where=norm > 0)

    # 预筛窗口由传进来的矩阵决定，滑动范围必须跟完整比对用的是同一个
    w = screens.shape[1] - 2 * screen_off
    screen_ceiling = ceiling + 0.10   # 预筛留余量，避免把真重复挡在门外

    def compare_batch(positions: range) -> tuple[int, list[Candidate], MatchStats]:
        batch_stats = MatchStats()
        batch: list[Candidate] = []
        processed = 0
        for pos in positions:
            if should_stop is not None and should_stop():
                batch_stats.cancelled = True
                break
            processed += 1
            i = order[pos]
            # 时长窗口：排序后用二分找到窗口右边界
            limit = dur_sorted[pos] + max(dur_floor, dur_sorted[pos] * dur_tolerance)
            end = int(np.searchsorted(dur_sorted, limit, side="right"))
            if end <= pos + 1:
                continue
            cand = order[pos + 1:end]

            # 色度粗筛
            corr = cn[cand] @ cn[i]
            cand = cand[corr >= chroma_min]
            if len(cand) == 0:
                continue

            # 太短没法预筛的直接进完整比对
            usable = cand[screen_ok[cand]]
            survivors = list(cand[~screen_ok[cand]])

            if screen_ok[i] and len(usable):
                block = screens[usable][:, screen_off:screen_off + w]
                windows = np.lib.stride_tricks.sliding_window_view(screens[i], w)
                # 批量计算多个偏移，减少小数组运算的开销并限制临时数组大小。
                step = max(1, min(len(windows), 65536 // block.size))
                best = np.full(len(usable), w * BITS, dtype=np.int32)
                for off in range(0, len(windows), step):
                    comparison = block[:, None, :] ^ windows[None, off:off + step, :]
                    comparison &= MASK
                    err = popcount(comparison).sum(axis=2, dtype=np.int32).min(axis=1)
                    np.minimum(best, err, out=best)
                batch_stats.pairs_screened += len(usable)
                survivors.extend(usable[(best / (w * BITS)) <= screen_ceiling])
            elif len(usable):
                survivors.extend(usable)

            if survivors:
                fa = load_fp(ids[i])
                if fa is not None:
                    for j in survivors:
                        fb = load_fp(ids[j])
                        if fb is None:
                            continue
                        batch_stats.pairs_verified += 1
                        ber = best_ber(fa, fb, max_offset)
                        if ber <= ceiling:
                            batch.append(Candidate(ids[i], ids[j], ber))
        return processed, batch, batch_stats

    if n < 200:
        workers = 1
    batch_size = 200 if workers == 1 else 24
    batches = (range(start, min(start + batch_size, n - 1))
               for start in range(0, n - 1, batch_size))
    done = 0
    executor = ThreadPoolExecutor(max_workers=workers) if workers > 1 else nullcontext()
    with executor as pool:
        run_batches = pool.map if pool else map
        # 限制同时提交的批次数，避免积压任务和延迟停止。
        while window := list(islice(batches, workers)):
            if should_stop is not None and should_stop():
                stats.cancelled = True
                break
            for processed, batch, batch_stats in run_batches(compare_batch, window):
                done += processed
                stats.pairs_screened += batch_stats.pairs_screened
                stats.pairs_verified += batch_stats.pairs_verified
                stats.cancelled |= batch_stats.cancelled
                out.extend(batch)
                if on_pairs and batch:
                    on_pairs(batch)
                if progress and processed:
                    progress(done, n)
            if stats.cancelled:
                break

    stats.cancelled |= should_stop is not None and should_stop()
    if progress and not stats.cancelled:
        progress(n, n)
    stats.pairs_matched = len(out)
    stats.seconds = time.perf_counter() - t0
    return out, stats


# ---------------------------------------------------------------- 分组

class UnionFind:
    def __init__(self, keys):
        self.parent = {k: k for k in keys}

    def find(self, x):
        root = x
        while self.parent[root] != root:
            root = self.parent[root]
        while self.parent[x] != root:
            self.parent[x], x = root, self.parent[x]
        return root

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[ra] = rb


def keeper_key(t: dict):
    """排序用：无损 > 高码率 > 大文件 > 时长更长 > 路径更短。"""
    return (
        0 if t["codec"] in LOSSLESS else 1,
        -(t["bitrate"] or 0),
        -(t["size"] or 0),
        -(t["duration"] or 0),
        len(t["path"]),
        t["path"],
    )
