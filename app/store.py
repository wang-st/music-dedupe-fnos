"""SQLite 索引。

歌一多，指纹就不能全塞内存了（2 万首 × 10KB ≈ 200MB），所以完整指纹留在库里，
只有走到最后一级验证的少数配对才按需读出来。预筛用的短指纹和色度向量才常驻内存。
"""

from __future__ import annotations

import contextlib
import logging
import os
import sqlite3
import threading
import time

import numpy as np

from . import engine

SCHEMA = """
CREATE TABLE IF NOT EXISTS tracks (
    id          INTEGER PRIMARY KEY,
    path        TEXT UNIQUE NOT NULL,
    size        INTEGER NOT NULL DEFAULT 0,
    mtime       REAL    NOT NULL DEFAULT 0,
    md5         TEXT,
    pcm_md5     TEXT,
    codec       TEXT    NOT NULL DEFAULT '',
    bitrate     INTEGER NOT NULL DEFAULT 0,
    duration    REAL    NOT NULL DEFAULT 0,
    sample_rate INTEGER NOT NULL DEFAULT 0,
    channels    INTEGER NOT NULL DEFAULT 0,
    title       TEXT    NOT NULL DEFAULT '',
    artist      TEXT    NOT NULL DEFAULT '',
    album       TEXT    NOT NULL DEFAULT '',
    fp          BLOB,
    chroma      BLOB,
    error       TEXT,
    present     INTEGER NOT NULL DEFAULT 1,
    scanned_at  REAL    NOT NULL DEFAULT 0,
    analyze_signature TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_tracks_present  ON tracks(present);
CREATE INDEX IF NOT EXISTS idx_tracks_md5      ON tracks(md5);
CREATE INDEX IF NOT EXISTS idx_tracks_pcm      ON tracks(pcm_md5);
CREATE INDEX IF NOT EXISTS idx_tracks_duration ON tracks(duration);

CREATE TABLE IF NOT EXISTS pairs (
    a     INTEGER NOT NULL,
    b     INTEGER NOT NULL,
    ber   REAL    NOT NULL,
    round INTEGER NOT NULL DEFAULT 0,
    discovered_at REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (a, b)
);
CREATE INDEX IF NOT EXISTS idx_pairs_ber ON pairs(ber);

CREATE TABLE IF NOT EXISTS activity_log (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at REAL NOT NULL,
    level      TEXT NOT NULL,
    message    TEXT NOT NULL,
    path       TEXT
);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""

TRACK_COLS = (
    "id, path, size, mtime, md5, pcm_md5, codec, bitrate, duration, "
    "sample_rate, channels, title, artist, album, error, present"
)

# 一条 SQL 里最多铺多少个 ? —— SQLite 的参数上限是 32766（部分老构建是 999），
# 超了直接报错。几万首的库真能撞上，所有 IN 子句都按这个分块。
CHUNK = 900


def chunks(seq, size: int = CHUNK):
    seq = list(seq)
    for i in range(0, len(seq), size):
        yield seq[i:i + size]


class Store:
    def __init__(self, db_path: str):
        self.db_path = db_path
        os.makedirs(os.path.dirname(db_path) or ".", exist_ok=True)
        self._local = threading.local()
        self._write_lock = threading.Lock()
        with self.conn() as c:
            c.executescript(SCHEMA)
            self._migrate(c)

    @staticmethod
    def _migrate(c: sqlite3.Connection):
        """将早期数据库升级到当前结构。"""
        cols = {r["name"] for r in c.execute("PRAGMA table_info(tracks)")}
        if "analyze_signature" not in cols:
            c.execute("ALTER TABLE tracks ADD COLUMN analyze_signature TEXT NOT NULL DEFAULT ''")
        cols = {r["name"] for r in c.execute("PRAGMA table_info(pairs)")}
        if "round" not in cols:
            c.execute("ALTER TABLE pairs ADD COLUMN round INTEGER NOT NULL DEFAULT 0")
        if "discovered_at" not in cols:
            c.execute("ALTER TABLE pairs ADD COLUMN discovered_at REAL NOT NULL DEFAULT 0")
        if not c.execute("SELECT 1 FROM meta WHERE key='log_warnings_migrated'").fetchone():
            c.execute("""
                UPDATE activity_log SET level='warning'
                WHERE level='error' AND (
                    substr(message, 1, instr(message || char(10), char(10)) - 1)
                        IN ('ffmpeg 退出码 0', 'ffprobe 退出码 0')
                    OR message LIKE '提取封面：ffmpeg %'
                    OR message LIKE '提取封面失败：%'
                )
            """)
            c.execute("INSERT OR IGNORE INTO meta (key, value) VALUES ('log_warnings_migrated', '1')")

    def conn(self) -> sqlite3.Connection:
        """每个线程一条连接 —— sqlite3 的连接不能跨线程用。"""
        c = getattr(self._local, "conn", None)
        if c is None:
            c = sqlite3.connect(self.db_path, timeout=30, isolation_level=None)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA synchronous=NORMAL")
            self._local.conn = c
        return c

    @contextlib.contextmanager
    def write(self):
        """批量写必须自己开事务。

        连接是 isolation_level=None（自动提交），executemany 在这个模式下是
        「每行一个事务」—— 实测写 6 万条配对要 0.83 秒，包一层事务只要 0.05 秒。
        """
        with self._write_lock:
            c = self.conn()
            c.execute("BEGIN")
            try:
                yield c
            except BaseException:
                c.execute("ROLLBACK")
                raise
            c.execute("COMMIT")

    # ------------------------------------------------------------ tracks

    def known(self, analyze_signature: str) -> dict[str, tuple[int, int, float]]:
        """只复用分析参数一致的文件，目录切换后仍按每个文件的版本判断。"""
        rows = self.conn().execute(
            "SELECT id, path, size, mtime FROM tracks WHERE analyze_signature=?",
            (analyze_signature,)).fetchall()
        return {r["path"]: (r["id"], r["size"], r["mtime"]) for r in rows}

    def upsert(self, path: str, st: os.stat_result, data: dict,
               analyze_signature: str = "") -> int:
        fp = data.get("fp")
        chroma = data.get("chroma")
        row = (
            path, st.st_size, st.st_mtime,
            data.get("md5"), data.get("pcm_md5"),
            data.get("codec", ""), int(data.get("bitrate") or 0),
            float(data.get("duration") or 0),
            int(data.get("sample_rate") or 0), int(data.get("channels") or 0),
            data.get("title", ""), data.get("artist", ""), data.get("album", ""),
            fp.astype("<u4").tobytes() if fp is not None else None,
            chroma.astype("<f4").tobytes() if chroma is not None else None,
            data.get("error"), time.time(), analyze_signature,
        )
        with self._write_lock:
            cur = self.conn().execute(
                """INSERT INTO tracks
                   (path, size, mtime, md5, pcm_md5, codec, bitrate, duration,
                    sample_rate, channels, title, artist, album, fp, chroma,
                    error, scanned_at, analyze_signature, present)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1)
                   ON CONFLICT(path) DO UPDATE SET
                     size=excluded.size, mtime=excluded.mtime, md5=excluded.md5,
                     pcm_md5=excluded.pcm_md5, codec=excluded.codec,
                     bitrate=excluded.bitrate, duration=excluded.duration,
                     sample_rate=excluded.sample_rate, channels=excluded.channels,
                     title=excluded.title, artist=excluded.artist, album=excluded.album,
                     fp=excluded.fp, chroma=excluded.chroma, error=excluded.error,
                     scanned_at=excluded.scanned_at, analyze_signature=excluded.analyze_signature,
                     present=1
                   RETURNING id""", row)
            return cur.fetchone()[0]

    def mark_present(self, paths: list[str]) -> None:
        """只将本轮扫描发现的文件标为在场，保留范围外的指纹缓存。"""
        with self.write() as c:
            c.execute("UPDATE tracks SET present=0")
            c.executemany("UPDATE tracks SET present=1 WHERE path=?", ((p,) for p in paths))

    def touch_present(self, path: str):
        with self._write_lock:
            self.conn().execute("UPDATE tracks SET present=1 WHERE path=?", (path,))

    def mark_missing_failed_tracks(self):
        rows = self.conn().execute(
            "SELECT id, path FROM tracks WHERE present=1 AND error IS NOT NULL").fetchall()
        missing = []
        for row in rows:
            try:
                os.stat(row["path"])
            except (FileNotFoundError, NotADirectoryError):
                missing.append((row["id"], row["path"]))
            except OSError:
                # 无法访问的文件仍需显示，权限错误不能当成文件消失。
                continue
        if missing:
            with self.write() as c:
                c.executemany(
                    "UPDATE tracks SET present=0 WHERE id=? AND path=? AND error IS NOT NULL",
                    missing)

    def load_fp(self, track_id: int) -> np.ndarray | None:
        row = self.conn().execute("SELECT fp FROM tracks WHERE id=?", (track_id,)).fetchone()
        if row is None or row["fp"] is None:
            return None
        return np.frombuffer(row["fp"], dtype="<u4").astype(np.uint32)

    def matchable(self) -> list[sqlite3.Row]:
        """有指纹、文件还在的曲目，按时长排序供比对用。"""
        return self.conn().execute(
            "SELECT id, duration, chroma FROM tracks "
            "WHERE present=1 AND fp IS NOT NULL AND chroma IS NOT NULL "
            "ORDER BY duration"
        ).fetchall()

    def screens(self, ids: list[int], length: int) -> tuple[np.ndarray, np.ndarray]:
        """取每首歌开头 length 帧做预筛矩阵；不够长的标记为不可预筛。

        用 substr 只取需要的那一截 —— 整条指纹有 10KB 上下，为了开头 1KB
        把它整个读出来，2 万首就是 200MB 的无谓搬运。
        """
        n = len(ids)
        mat = np.zeros((n, length), dtype=np.uint32)
        ok = np.zeros(n, dtype=bool)
        need = length * 4
        at = {tid: idx for idx, tid in enumerate(ids)}
        c = self.conn()
        for part in chunks(ids):
            qs = ",".join("?" * len(part))
            for row in c.execute(
                    f"SELECT id, substr(fp, 1, {need}) head FROM tracks "
                    f"WHERE fp IS NOT NULL AND length(fp) >= {need} "
                    f"AND id IN ({qs})", part):
                idx = at[row["id"]]
                mat[idx] = np.frombuffer(row["head"], dtype="<u4")
                ok[idx] = True
        return mat, ok

    def get(self, track_id: int) -> sqlite3.Row | None:
        return self.conn().execute(
            f"SELECT {TRACK_COLS} FROM tracks WHERE id=?", (track_id,)).fetchone()

    def get_path(self, track_id: int) -> str | None:
        row = self.conn().execute("SELECT path FROM tracks WHERE id=?", (track_id,)).fetchone()
        return row["path"] if row else None

    def list_tracks(self, q: str = "", sort: str = "path",
                    page: int = 1, size: int = 100, *, failed_only: bool = False) -> dict:
        order = {
            "path": "path ASC", "size": "size DESC", "duration": "duration DESC",
            "bitrate": "bitrate DESC", "title": "title ASC, path ASC",
            "artist": "artist ASC, album ASC, path ASC",
        }.get(sort, "path ASC")

        where, args = ["present=1"], []
        if failed_only:
            self.mark_missing_failed_tracks()
            where.append("error IS NOT NULL")
        if q:
            where.append("(path LIKE ? OR title LIKE ? OR artist LIKE ? OR album LIKE ?)")
            args += [f"%{q}%"] * 4
        clause = " AND ".join(where)

        c = self.conn()
        total = c.execute(f"SELECT COUNT(*) FROM tracks WHERE {clause}", args).fetchone()[0]
        rows = c.execute(
            f"SELECT {TRACK_COLS} FROM tracks WHERE {clause} "
            f"ORDER BY {order} LIMIT ? OFFSET ?",
            (*args, size, (page - 1) * size)).fetchall()
        return {"total": total, "page": page, "size": size,
                "items": [dict(r) for r in rows]}

    def stats(self) -> dict:
        c = self.conn()
        row = c.execute(
            "SELECT COUNT(*) n, COALESCE(SUM(size),0) bytes, "
            "COALESCE(SUM(duration),0) secs FROM tracks WHERE present=1").fetchone()
        bad = c.execute(
            "SELECT COUNT(*) FROM tracks WHERE present=1 AND error IS NOT NULL").fetchone()[0]
        return {"tracks": row["n"], "bytes": row["bytes"], "seconds": row["secs"],
                "failed": bad}

    def delete_rows(self, ids: list[int]):
        if not ids:
            return
        with self.write() as c:
            for part in chunks(ids):
                qs = ",".join("?" * len(part))
                c.execute(f"DELETE FROM tracks WHERE id IN ({qs})", part)
                c.execute(f"DELETE FROM pairs WHERE a IN ({qs}) OR b IN ({qs})",
                          part + part)

    # ------------------------------------------------------------ pairs

    # 配对是「边算边出」的：结果按轮次写入，算完再把上一轮的残留清掉。
    # 这样重扫时旧结果不会先消失一段时间，新结果也能一批批地立刻可见。

    def next_round(self) -> int:
        with self._write_lock:
            cur = int(self.get_meta("match_round", "0") or 0) + 1
            self.conn().execute(
                "INSERT INTO meta (key, value) VALUES ('match_round', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(cur),))
        return cur

    def add_pairs(self, pairs: list[engine.Candidate], round_id: int):
        """增量写入。同一对重复出现时取更小的 BER，保留首次发现时间。"""
        if not pairs:
            return
        discovered_at = time.time()
        with self.write() as c:
            c.executemany(
                "INSERT INTO pairs (a, b, ber, round, discovered_at) VALUES (?,?,?,?,?) "
                "ON CONFLICT(a, b) DO UPDATE SET "
                "  ber=MIN(pairs.ber, excluded.ber), round=excluded.round",
                [(min(p.a, p.b), max(p.a, p.b), p.ber, round_id, discovered_at)
                 for p in pairs])

    def finish_round(self, round_id: int):
        """本轮没再确认的配对说明已经不成立了，清掉。"""
        with self._write_lock:
            self.conn().execute("DELETE FROM pairs WHERE round != ?", (round_id,))

    def replace_pairs(self, pairs: list[engine.Candidate]):
        """一次性替换（命令行和测试用）。"""
        round_id = self.next_round()
        self.add_pairs(pairs, round_id)
        self.finish_round(round_id)

    def pairs_below(self, ber: float) -> list[sqlite3.Row]:
        return self.conn().execute(
            "SELECT a, b, ber, discovered_at FROM pairs WHERE ber <= ? ORDER BY ber",
            (ber,)).fetchall()

    # ------------------------------------------------------------ 日志

    def log(self, message: str, *, level: str = "operation", path: str | None = None):
        try:
            with self._write_lock:
                self.conn().execute(
                    "INSERT INTO activity_log (created_at, level, message, path) VALUES (?,?,?,?)",
                    (time.time(), level, message, path))
        except sqlite3.Error:
            # 日志写入失败不能让已完成的文件操作被报告为失败。
            logging.getLogger(__name__).exception("日志写入失败 [%s] %s %s", level, path or "", message)

    def list_logs(self, level: str, page: int, size: int) -> dict:
        clause, args = (" WHERE level=?", (level,)) if level else ("", ())
        c = self.conn()
        total = c.execute("SELECT COUNT(*) FROM activity_log" + clause, args).fetchone()[0]
        rows = c.execute(
            "SELECT * FROM activity_log" + clause + " ORDER BY id DESC LIMIT ? OFFSET ?",
            (*args, size, (page - 1) * size))
        return {"items": [dict(row) for row in rows], "total": total, "page": page, "size": size}

    def delete_logs(self, ids: list[int]):
        with self.write() as c:
            for part in chunks(ids):
                qs = ",".join("?" * len(part))
                c.execute(f"DELETE FROM activity_log WHERE id IN ({qs})", part)

    def clear_logs(self, level: str):
        with self._write_lock:
            if level:
                self.conn().execute("DELETE FROM activity_log WHERE level=?", (level,))
            else:
                self.conn().execute("DELETE FROM activity_log")

    # ------------------------------------------------------------ meta

    def set_meta(self, key: str, value: str):
        with self._write_lock:
            self.conn().execute(
                "INSERT INTO meta (key, value) VALUES (?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))

    def get_meta(self, key: str, default=None):
        row = self.conn().execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default
