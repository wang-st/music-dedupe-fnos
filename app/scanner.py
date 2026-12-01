"""扫描调度与分组。

扫描分两阶段：先并行分析每个文件（ffmpeg 解码 + numpy 指纹），再做全库配对。
两个阶段都会往 Scanner.state 里写进度，前端轮询 /api/status 拿。
"""

from __future__ import annotations

import itertools
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np

from . import engine
from . import settings as settings_mod
from .store import Store


def walk(roots: list[str], exts: set[str], follow: bool = False,
         should_stop=None, onerror=None):
    """递归找音频文件，跳过隐藏目录，防软链接成环。"""
    seen_dirs: set[str] = set()
    for root in roots:
        if should_stop is not None and should_stop():
            return
        if os.path.isfile(root):
            yield root
            continue
        for dirpath, dirnames, filenames in os.walk(root, followlinks=follow, onerror=onerror):
            # 几十万个文件的目录树光走一遍就要一会儿，这里也得能中断
            if should_stop is not None and should_stop():
                return
            real = os.path.realpath(dirpath)
            if real in seen_dirs:
                dirnames[:] = []
                continue
            seen_dirs.add(real)
            dirnames[:] = [d for d in dirnames if not d.startswith(".")]
            for name in filenames:
                if name.startswith("."):
                    continue
                ext = os.path.splitext(name)[1][1:].lower()
                if ext in exts:
                    yield os.path.join(dirpath, name)


class Scanner:
    def __init__(self, store: Store, roots: list[str]):
        self.store = store
        self.roots = roots
        self.lock = threading.Lock()
        self.thread: threading.Thread | None = None
        self.cancel = threading.Event()
        self.state = {
            "running": False, "phase": "idle", "done": 0, "total": 0,
            "message": "", "error": None, "started_at": None,
            "finished_at": None, "last_result": None, "stopping": False,
        }

    # ------------------------------------------------------------ 状态

    def _set(self, **kw):
        with self.lock:
            self.state.update(kw)

    def snapshot(self) -> dict:
        with self.lock:
            return dict(self.state)

    # ------------------------------------------------------------ 入口

    def _begin(self, phase: str, message: str) -> bool:
        with self.lock:
            if self.state["running"]:
                return False
            self.state.update(running=True, phase=phase, done=0, total=0,
                              message=message, error=None, stopping=False,
                              started_at=time.time(), finished_at=None)
        self.cancel.clear()
        return True

    def start(self, full: bool = False, roots: list[str] | None = None) -> bool:
        if not self._begin("scanning", "正在列出文件…"):
            return False
        if roots is not None:
            self.roots = roots
        self.thread = threading.Thread(target=self._run, args=(full,), daemon=True)
        self.thread.start()
        return True

    def rematch(self) -> bool:
        """只重跑配对，不重新解码文件 —— 改配对参数时用这个。"""
        if not self._begin("matching", "正在重新配对…"):
            return False

        def run():
            try:
                self.store.log("开始重新配对")
                cfg = settings_mod.load(self.store)
                result = self._match(cfg, self.store.next_round())
                if result.get("cancelled"):
                    self._finish("cancelled", f"已停止配对：{self._match_summary(result)}", result)
                    return
                self._finish("done", f"重新配对完成：{self._match_summary(result)}", result)
            except Exception as exc:
                self._finish("error", "配对失败", error=exc)

        self.thread = threading.Thread(target=run, daemon=True)
        self.thread.start()
        return True

    def stop(self):
        """置位取消标志。真正停下来是后台线程的事，可能要等一两秒。"""
        self.cancel.set()
        with self.lock:
            if self.state["running"]:
                self.state["stopping"] = True

    # ------------------------------------------------------------ 主流程

    def _run(self, full: bool):
        started = time.monotonic()
        stage = "扫描"
        try:
            cfg = settings_mod.load(self.store)
            jobs = int(cfg["jobs"]) or min(8, max(2, (os.cpu_count() or 4)))

            # 指纹参数变了的话，库里存的指纹全部作废，只能全量重来
            sig = settings_mod.analyze_signature(cfg)
            if self.store.get_meta("analyze_signature") != sig:
                full = True
            mode = "全量扫描" if full else "增量扫描"
            self.store.log(f"开始{mode}：{'、'.join(self.roots)}")

            round_id = self.store.next_round()

            stage = "扫描目录"
            files = sorted(set(walk(self.roots, engine.AUDIO_EXTS,
                                    should_stop=self.cancel.is_set,
                                    onerror=self._directory_error)))
            if self.cancel.is_set():
                return self._finish("cancelled", "已停止扫描")
            self._set(total=len(files), message=f"找到 {len(files)} 个音频文件")

            self.store.mark_present(files)

            known = self.store.known(sig)
            todo = []
            for path in files:
                try:
                    st = os.stat(path)
                except OSError as exc:
                    self.store.log(f"无法读取文件信息：{exc.strerror}", level="error", path=path)
                    continue
                prev = known.get(path)
                # 大小和修改时间都没变就跳过，重扫一个大库基本是秒回
                if not full and prev and prev[1] == st.st_size and abs(prev[2] - st.st_mtime) < 1:
                    continue
                todo.append((path, st))

            self._set(phase="analyzing", done=0, total=len(todo),
                      message=f"本轮找到 {len(files)} 个音频文件，其中 {len(todo)} 个需要分析")
            self.store.log(f"目录扫描完成：发现 {len(files)} 个音频文件，{len(todo)} 个需要分析")

            stage = "分析音频"
            done = 0
            decoded = 0
            last_flush = time.time()
            if todo:
                def work(item):
                    path, st = item
                    if self.cancel.is_set():
                        return None
                    diagnostics = []
                    try:
                        data = engine.analyze(path, int(cfg["analyze_seconds"]),
                                              float(cfg["min_duration"]),
                                              cancel=self.cancel, on_error=diagnostics.append)
                    except engine.Cancelled:
                        # 取消的文件不写索引，仍可保留取消前已收到的诊断。
                        data = None
                    except Exception as exc:
                        data = {"error": f"{type(exc).__name__}: {exc}"}
                    error = data.get("error") if data is not None else None
                    if error:
                        self.store.log("\n".join([f"分析文件失败：{error}", *diagnostics]),
                                       level="error", path=path)
                    elif diagnostics:
                        self.store.log("\n".join(diagnostics), level="warning", path=path)
                    if data is None:
                        return None
                    self.store.upsert(path, st, data, analyze_signature=sig)
                    return data.get("decoded", False)

                with ThreadPoolExecutor(max_workers=jobs) as pool:
                    for decoded_file in pool.map(work, todo):
                        # 取消后剩下的任务会立刻返回 None，别让它们把进度冲到 100%
                        if decoded_file is None:
                            continue
                        done += 1
                        decoded += int(decoded_file)
                        if done % 5 == 0 or done == len(todo):
                            self._set(done=done)
                        # 完全相同的文件靠哈希就能认出来，不必等指纹比对。
                        # 大库分析要跑一小时，这些结果没理由让用户干等。
                        # 按时间刷而不是按文件数，否则间隔得跟着库大小调。
                        if time.time() - last_flush > 3:
                            last_flush = time.time()
                            self.store.add_pairs(
                                [engine.Candidate(a, b, 0.0)
                                 for a, b in self._exact_pairs()], round_id)

            decoded_total = int(self.store.get_meta("decoded_total", "0")) + decoded
            if decoded:
                self.store.set_meta("decoded_total", str(decoded_total))

            if self.cancel.is_set():
                self._set(done=done)          # 补上最后没来得及刷的那几个
                return self._finish("cancelled", f"已停止扫描，本轮分析了 {done} 个文件")

            self.store.mark_missing_failed_tracks()
            stage = "指纹比对"
            self.store.log("开始指纹比对")
            result = self._match(cfg, round_id)
            result["analyzed"] = len(todo)
            result["decoded_total"] = decoded_total
            result["full"] = full
            if result.get("cancelled"):
                # 指纹参数没跑完整轮，签名不能落库，否则下次会以为已经全量分析过
                self.store.log(f"已停止指纹比对：{self._match_summary(result)}")
                return self._finish(
                    "cancelled", f"已停止扫描：本轮分析 {len(todo)} 个文件，"
                    f"已找到 {result['matched']} 对相似", result)
            self.store.log(f"指纹比对完成：{self._match_summary(result)}")
            stage = "保存扫描结果"
            self.store.set_meta("analyze_signature", sig)
            self.store.set_meta("last_scan", str(time.time()))
            stats = self.store.stats()
            total = stats["tracks"]
            skipped = total - result["tracks"]
            self._finish("done", f"扫描完成：{total} 首"
                         + (f"（{skipped} 首无指纹）" if skipped else "")
                         + f"，本轮分析 {len(todo)} 个文件，"
                           f"当前 {stats['failed']} 首解析失败，{result['matched']} 对相似，"
                           f"耗时 {time.monotonic() - started:.0f} 秒", result)
        except Exception as exc:
            self._finish("error", f"{stage}失败", error=exc)

    def _directory_error(self, exc: OSError):
        self.store.log(f"无法读取目录：{exc.strerror}", level="error", path=exc.filename)

    def _finish(self, phase: str, message: str, result=None, *, error: Exception | None = None):
        detail = f"{type(error).__name__}: {error}" if error is not None else None
        if detail:
            self.store.log(f"{message}：{detail}", level="error")
        else:
            self.store.log(message)
        outcome = {"error": detail} if detail else {"last_result": result}
        self._set(running=False, phase=phase, stopping=False,
                  message=message, finished_at=time.time(), **outcome)

    # ------------------------------------------------------------ 配对

    @staticmethod
    def _match_summary(result: dict) -> str:
        return (f"{result['tracks']} 首有指纹，预筛 {result['screened']} 对，"
                f"复核 {result['verified']} 对，找到 {result['matched']} 对相似，"
                f"耗时 {result['seconds']:.1f} 秒")

    def _match(self, cfg: dict, round_id: int) -> dict:
        self._set(phase="matching", done=0, total=0, message="正在比对指纹…")

        # 精确重复先落库，指纹比对再慢也不影响这部分先显示出来
        exact = self._exact_pairs()
        self.store.add_pairs([engine.Candidate(a, b, 0.0) for a, b in exact], round_id)

        rows = self.store.matchable()
        ids = [r["id"] for r in rows]
        if len(ids) < 2:
            if self.cancel.is_set():
                return {"tracks": len(ids), "matched": len(exact), "seconds": 0.0,
                        "screened": 0, "verified": 0, "cancelled": True}
            self.store.finish_round(round_id)
            return {"tracks": len(ids), "matched": len(exact), "seconds": 0.0,
                    "screened": 0, "verified": 0}

        durations = np.array([r["duration"] for r in rows], dtype=np.float64)
        chromas = np.stack([np.frombuffer(r["chroma"], dtype="<f4") for r in rows])
        # 预筛的滑动范围跟完整比对保持一致，否则设置里那个滑块是白拖的
        offset = int(cfg["max_offset"])
        screens, screen_ok = self.store.screens(ids, engine.screen_len(offset))

        self._set(total=len(ids))

        found = [0]

        def progress(pos, total):
            self._set(done=pos,
                      message=f"比对指纹 {pos}/{total}，已找到 {found[0]} 对")

        def on_pairs(batch):
            # 边算边写，页面上就能看着结果一点点冒出来
            self.store.add_pairs(batch, round_id)
            found[0] += len(batch)

        pairs, stats = engine.find_pairs(
            ids, durations, chromas, screens, screen_ok, self.store.load_fp,
            ceiling=float(cfg["ceiling"]),
            dur_tolerance=float(cfg["dur_tolerance"]),
            dur_floor=float(cfg["dur_floor"]),
            max_offset=offset,
            chroma_min=float(cfg["chroma_min"]),
            screen_off=offset,
            progress=progress,
            on_pairs=on_pairs,
            should_stop=self.cancel.is_set,
            workers=cfg["match_jobs"] or min(2, os.cpu_count() or 1),
        )

        # 本轮没再确认的配对说明已经不成立（文件删了、参数变严了），清掉。
        # 中途停下来时绝对不能做这一步 —— 后半个库根本没比对过，
        # 清理会把库里原本好好的重复结果全删光。
        if not stats.cancelled:
            self.store.finish_round(round_id)
        matched = len({(min(p.a, p.b), max(p.a, p.b)) for p in pairs}
                      | {(min(a, b), max(a, b)) for a, b in exact})
        return {
            "tracks": len(ids), "matched": matched,
            "seconds": stats.seconds, "screened": stats.pairs_screened,
            "verified": stats.pairs_verified, "exact": len(exact),
            "cancelled": stats.cancelled,
        }

    def _exact_pairs(self) -> list[tuple[int, int]]:
        """按文件 MD5 和解码后 PCM 的 MD5 找完全相同的，链式两两相连即可。"""
        out = []
        c = self.store.conn()
        for col in ("md5", "pcm_md5"):
            rows = c.execute(
                f"SELECT {col} k, GROUP_CONCAT(id) ids FROM tracks "
                f"WHERE present=1 AND {col} IS NOT NULL "
                f"GROUP BY {col} HAVING COUNT(*) > 1").fetchall()
            for r in rows:
                got = [int(x) for x in r["ids"].split(",")]
                out.extend(itertools.pairwise(got))
        return out


# ---------------------------------------------------------------- 分组

def build_groups(store: Store, threshold: float, sort: str = "newest") -> list[dict]:
    """按阈值把配对连成组，每组挑一个推荐保留项。

    阈值是查询时才应用的 —— 配对结果按更宽的 ceiling 存着，
    所以前端拖动阈值滑块不需要重新扫描。
    """
    pairs = store.pairs_below(threshold)
    if not pairs:
        return []

    ids = {r["a"] for r in pairs} | {r["b"] for r in pairs}
    uf = engine.UnionFind(ids)
    for r in pairs:
        uf.union(r["a"], r["b"])

    # 只留还在磁盘上的
    tracks = {}
    c = store.conn()
    qs = ",".join("?" * len(ids))
    for row in c.execute(
            f"SELECT id, path, size, duration, codec, bitrate, title, artist, album "
            f"FROM tracks WHERE present=1 AND id IN ({qs})", list(ids)):
        tracks[row["id"]] = dict(row)

    # 每首歌跟组里其他成员的最小 BER，用来给它标相似率
    best: dict[int, float] = {}
    adjacency: dict[int, dict[int, float]] = {}
    discovered: dict[int, float] = {}
    for r in pairs:
        a, b, ber = r["a"], r["b"], r["ber"]
        if a not in tracks or b not in tracks:
            continue
        root = uf.find(a)
        discovered[root] = max(discovered.get(root, 0.0), r["discovered_at"])
        for x, y in ((a, b), (b, a)):
            near = adjacency.setdefault(x, {})
            near[y] = min(near.get(y, 1.0), ber)
            best[x] = min(best.get(x, 1.0), ber)

    buckets: dict[int, list[int]] = {}
    for tid in tracks:
        buckets.setdefault(uf.find(tid), []).append(tid)

    groups = []
    for members in buckets.values():
        if len(members) < 2:
            continue
        items = sorted((tracks[m] for m in members), key=engine.keeper_key)
        keeper = items[0]
        out = []
        for idx, t in enumerate(items):
            # 相似率相对「保留项」给出；如果跟保留项没有直连（是通过组内第三首
            # 串起来的），就退回它与组内任意成员的最小 BER，并标记 direct=False
            direct_ber = None if idx == 0 else adjacency.get(t["id"], {}).get(keeper["id"])
            ber = 0.0 if idx == 0 else (
                direct_ber if direct_ber is not None else best.get(t["id"], 1.0))
            out.append({
                **t,
                "keeper": idx == 0,
                "ber": round(ber, 4),
                "similarity": round(engine.similarity(ber), 4),
                "direct": idx == 0 or direct_ber is not None,
            })
        groups.append({
            "id": min(members),
            "count": len(out),
            "wasted": sum(t["size"] for t in out[1:]),
            "discovered_at": discovered.get(uf.find(members[0]), 0.0),
            "items": out,
        })

    if sort == "wasted":
        groups.sort(key=lambda g: -g["wasted"])
    else:
        groups.sort(key=lambda g: (-g["discovered_at"], -g["id"]))
    return groups
