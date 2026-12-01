"""命令行入口：不开页面也能扫描和出报告，方便放进 cron。

    python -m app.cli scan  /music --data ./data
    python -m app.cli report --data ./data --threshold 0.22
"""

from __future__ import annotations

import argparse
import os
import sys
import time

from . import engine
from . import settings as settings_mod
from .scanner import Scanner, build_groups
from .store import Store


def fmt_bytes(n: float) -> str:
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or u == "TB":
            return f"{n:.1f}{u}" if u != "B" else f"{n:.0f}B"
        n /= 1024
    return f"{n:.1f}TB"


def fmt_dur(s: float) -> str:
    return f"{int(s // 60)}:{round(s % 60):02d}" if s else "--:--"


def cmd_scan(args):
    store = Store(os.path.join(args.data, "index.db"))
    roots = [os.path.realpath(p) for p in args.dirs]
    for r in roots:
        if not os.path.isdir(r):
            sys.exit(f"目录不存在: {r}")

    # 命令行给的参数直接写进设置，跟页面共用一份，不会两边打架
    overrides = {k: v for k, v in (
        ("ceiling", args.ceiling), ("dur_tolerance", args.dur_tolerance),
        ("max_offset", args.max_offset), ("jobs", args.jobs), ("match_jobs", args.match_jobs),
        ("analyze_seconds", args.analyze_seconds),
        ("min_duration", args.min_duration), ("threshold", args.threshold),
    ) if v is not None}
    if overrides:
        settings_mod.save(store, overrides)

    scanner = Scanner(store, roots)
    scanner.start(full=args.full)
    last = ""
    while True:
        s = scanner.snapshot()
        line = f"[{s['phase']}] {s['done']}/{s['total']} {s['message']}"
        if line != last:
            print(line, flush=True)
            last = line
        if not s["running"]:
            break
        time.sleep(0.5)

    if scanner.snapshot()["error"]:
        sys.exit(scanner.snapshot()["error"])
    cmd_report(args, store)


def cmd_report(args, store: Store | None = None):
    store = store or Store(os.path.join(args.data, "index.db"))
    th = args.threshold
    if th is None:
        th = settings_mod.load(store)["threshold"]
    groups = build_groups(store, th)
    if not groups:
        print("\n没有发现重复。")
        return

    wasted = 0
    for i, g in enumerate(groups, 1):
        print(f"\n【组 {i}】 {g['count']} 个文件，可回收 {fmt_bytes(g['wasted'])}")
        for t in g["items"]:
            tag = "保留" if t["keeper"] else f"{t['similarity']*100:5.1f}%"
            kbps = f"{round(t['bitrate']/1000)}k" if t["bitrate"] else "?"
            print(f"  {tag:>7}  {fmt_dur(t['duration'])}  {t['codec']:<5} "
                  f"{kbps:>6} {fmt_bytes(t['size']):>8}  {t['path']}")
        wasted += g["wasted"]

    st = store.stats()
    print(f"\n共 {st['tracks']} 首，{len(groups)} 组重复，可回收 {fmt_bytes(wasted)}。")
    print("（命令行只出报告，删除请到页面上操作。）")


def cmd_settings(args):
    store = Store(os.path.join(args.data, "index.db"))
    if args.set:
        pairs = {}
        for item in args.set:
            if "=" not in item:
                sys.exit(f"格式应为 KEY=VALUE：{item}")
            k, v = item.split("=", 1)
            if k not in settings_mod.BY_KEY:
                sys.exit(f"未知参数 {k}，可用：{', '.join(settings_mod.BY_KEY)}")
            pairs[k] = v
        _, changed = settings_mod.save(store, pairs)
        if "analyze" in changed:
            print("注意：改了指纹参数，下次扫描会强制全量重新分析。")
        elif "match" in changed:
            print("注意：改了配对参数，需要重新配对才会生效（重新扫描即可）。")

    values = settings_mod.load(store)
    for spec in settings_mod.SCHEMA:
        print(f"  {spec['key']:<18} {values[spec['key']]:<8} "
              f"[{spec['scope']}] {spec['label']}")


def main():
    p = argparse.ArgumentParser(prog="app.cli", description="音乐查重")
    p.add_argument("--data", default="./data", help="索引库目录")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("scan", help="扫描目录并建立索引")
    s.add_argument("dirs", nargs="+")
    s.add_argument("--full", action="store_true", help="忽略缓存，重新分析所有文件")
    # 下面这些不给默认值：不传就沿用库里已存的设置（也就是页面上调过的那份）
    for key in ("jobs", "match_jobs", "ceiling", "dur_tolerance", "dur_floor", "max_offset",
                "chroma_min", "analyze_seconds", "min_duration", "threshold"):
        spec = settings_mod.BY_KEY[key]
        s.add_argument(f"--{key.replace('_', '-')}", type=float, default=None,
                       help=f"{spec['label']}（默认 {spec['default']}）")
    s.set_defaults(func=cmd_scan)

    r = sub.add_parser("report", help="按阈值输出重复报告")
    r.add_argument("--threshold", type=float, default=None,
                   help=f"误码率上限，0.22 ≈ 相似率 {engine.similarity(0.22)*100:.0f}%%")
    r.set_defaults(func=lambda a: cmd_report(a))

    m = sub.add_parser("settings", help="查看或修改设置")
    m.add_argument("--set", action="append", default=[], metavar="KEY=VALUE")
    m.set_defaults(func=cmd_settings)

    args = p.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
