"""可调参数的定义与持久化。

按「改了之后要付出什么代价」分成四档，页面据此提示用户：

  query    改完立刻生效，只是换个过滤条件重新分组
  match    要重跑配对（不用重新解码文件，2 万首约 20-150 秒）
  analyze  改的是指纹本身，必须全量重新分析所有文件（慢）
  scan     只影响运行方式，下次扫描或重新配对时生效

参数表在这里定义一次，前端直接照着渲染表单，加参数不用动前端代码。
"""

from __future__ import annotations

import contextlib
import json
import os

# name -> 定义
SCHEMA: list[dict] = [
    {
        "key": "threshold", "label": "相似率下限", "scope": "query",
        "kind": "similarity",          # 存的是 BER，页面上按相似率展示
        "min": 0.0, "max": 0.35, "step": 0.005, "default": 0.22,
        "help": "低于这个相似率就不算重复。配对结果是按更宽的「存储上限」存的，"
                "所以调这个不需要重新扫描。",
    },
    {
        "key": "ceiling", "label": "配对存储上限", "scope": "match",
        "kind": "similarity",
        "min": 0.1, "max": 0.45, "step": 0.01, "default": 0.35,
        "help": "配对阶段把 BER 低于此值的都存进库。存得越宽，事后调「相似率下限」"
                "的余地越大，但配对会慢一些、库也会大一些。",
    },
    {
        "key": "dur_tolerance", "label": "时长容差（比例）", "scope": "match",
        "kind": "ratio",
        "min": 0.0, "max": 0.5, "step": 0.01, "default": 0.06,
        "help": "两首歌时长相差在这个比例以内才会被当成候选。调大能抓到剪辑版 vs "
                "完整版，但候选对数量会急剧上升，配对明显变慢。",
    },
    {
        "key": "dur_floor", "label": "时长容差（秒，下限）", "scope": "match",
        "kind": "seconds",
        "min": 0.0, "max": 60.0, "step": 1.0, "default": 6.0,
        "help": "时长容差取「比例」和「这个秒数」里较大的那个，避免短曲子容差过小。",
    },
    {
        "key": "max_offset", "label": "对齐搜索范围（帧）", "scope": "match",
        "kind": "frames",
        "min": 5, "max": 200, "step": 1, "default": 40,
        "help": "比对时在正负这么多帧内滑动找最佳对齐（1 帧约 0.093 秒）。"
                "两个版本开头差异大（多一段前奏、报幕）时要调大。"
                "预筛也按这个范围搜，所以代价是平方级的：2 万首每轮配对，"
                "12 帧约 20 秒、40 帧约 70 秒、120 帧约 3 分半。",
    },
    {
        "key": "chroma_min", "label": "色度预筛下限", "scope": "match",
        "kind": "plain",
        "min": -1.0, "max": 0.9, "step": 0.05, "default": 0.3,
        "help": "配对前用 12 维色度向量的相关系数快速排除。调低会更保险但更慢，"
                "设成 -1 等于关掉这层预筛。",
    },
    {
        "key": "analyze_seconds", "label": "每首分析时长（秒）", "scope": "analyze",
        "kind": "seconds",
        "min": 30, "max": 900, "step": 10, "default": 240,
        "help": "只取每首歌开头这么长做指纹。调大更准也更慢，指纹体积同比增长。"
                "改这个会让已有指纹全部作废，需要全量重扫。",
    },
    {
        "key": "min_duration", "label": "跳过短于（秒）", "scope": "analyze",
        "kind": "seconds",
        "min": 0, "max": 120, "step": 1, "default": 0,
        "help": "短于这个时长的文件不做指纹（仍会出现在歌曲列表里，只是不参与查重）。"
                "适合排除铃声、间奏、语音备忘。",
    },
    {
        "key": "jobs", "label": "并行解码数", "scope": "scan",
        "kind": "plain",
        "min": 1, "max": 32, "step": 1, "default": 0,     # 0 = 跟随 CPU 核数
        "help": "同时跑多少个 ffmpeg。0 表示自动（CPU 核数，上限 8）。"
                "机器还要干别的活就调小。",
    },
    {
        "key": "match_jobs", "label": "并行比对数", "scope": "scan",
        "kind": "plain",
        "min": 0, "max": 4, "step": 1, "default": 0,
        "help": "0 表示自动（最多 2 个线程），1 表示串行。少于 200 首时使用串行。"
                "下次扫描或重新配对时生效。",
    },
]

BY_KEY = {s["key"]: s for s in SCHEMA}

# 改了会让已存指纹作废的参数
ANALYZE_KEYS = tuple(s["key"] for s in SCHEMA if s["scope"] == "analyze")

# 环境变量覆盖默认值（只在库里还没存过设置时生效）
ENV_OVERRIDE = {
    "threshold": "THRESHOLD",
    "jobs": "SCAN_JOBS",
    "analyze_seconds": "ANALYZE_SECONDS",
}


def defaults() -> dict:
    out = {s["key"]: s["default"] for s in SCHEMA}
    for key, env in ENV_OVERRIDE.items():
        raw = os.environ.get(env)
        if raw is None or raw.strip() == "":
            continue
        with contextlib.suppress(TypeError, ValueError):
            out[key] = coerce(key, float(raw))
    return out


def coerce(key: str, value):
    """夹到合法区间，整数型参数取整。"""
    spec = BY_KEY[key]
    value = float(value)
    value = max(spec["min"], min(spec["max"], value))
    if float(spec["step"]).is_integer() and float(spec["min"]).is_integer():
        return round(value)
    return value


def load(store) -> dict:
    out = defaults()
    raw = store.get_meta("settings")
    if raw:
        try:
            saved = json.loads(raw)
        except json.JSONDecodeError:
            saved = {}
        for k, v in (saved or {}).items():
            if k in BY_KEY:
                with contextlib.suppress(TypeError, ValueError):
                    out[k] = coerce(k, v)
    return out


def save(store, values: dict) -> tuple[dict, set[str]]:
    """写入设置，返回 (最新完整设置, 发生变化的 scope 集合)。"""
    current = load(store)
    changed_scopes: set[str] = set()
    changed_labels = []
    for k, v in (values or {}).items():
        if k not in BY_KEY:
            continue
        try:
            new = coerce(k, v)
        except (TypeError, ValueError):
            continue
        if new != current[k]:
            current[k] = new
            changed_scopes.add(BY_KEY[k]["scope"])
            changed_labels.append(BY_KEY[k]["label"])
    store.set_meta("settings", json.dumps(current))
    if changed_labels:
        store.log(f"已更新设置：{'、'.join(changed_labels)}")
    return current, changed_scopes


def analyze_signature(values: dict) -> str:
    """指纹参数的指纹 —— 变了就说明库里的指纹作废了。"""
    return json.dumps({k: values[k] for k in ANALYZE_KEYS}, sort_keys=True)
