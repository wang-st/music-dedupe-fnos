#!/usr/bin/env python3
"""按锁定版本准备飞牛离线组件，不在构建电脑上执行 Linux 二进制。"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import tarfile
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
ARCHES = {"x86": ("linux64", "x86_64"), "arm": ("linuxarm64", "aarch64")}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--arch", choices=["both", *ARCHES], default="both")
    parser.add_argument("--cache", type=Path, default=HERE / "runtime/.downloads")
    args = parser.parse_args()
    lock = json.loads((HERE / "runtime-lock.json").read_text())
    arches = list(ARCHES) if args.arch == "both" else [args.arch]
    files = [item for item in lock["files"]
             if not ("linux" in item["name"] or item["name"].endswith(".whl"))
             or any(ARCHES[arch][0] in item["name"] or ARCHES[arch][1] in item["name"]
                    for arch in arches)]
    args.cache.mkdir(parents=True, exist_ok=True)
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda item: download(item, args.cache), files))
    for arch in arches:
        prepare(arch, lock, args.cache)


def download(item, cache):
    path = cache / item["name"]
    if path.exists():
        with path.open("rb") as fh:
            if hashlib.file_digest(fh, "sha256").hexdigest() == item["sha256"]:
                return
    partial = path.with_name(path.name + ".part")
    digest = hashlib.sha256()
    with urllib.request.urlopen(item["url"], timeout=60) as response, partial.open("wb") as output:
        while chunk := response.read(1024 * 1024):
            output.write(chunk)
            digest.update(chunk)
    if digest.hexdigest() != item["sha256"]:
        partial.unlink()
        raise ValueError(f"{item['name']} 的 SHA-256 与锁定值不符。")
    partial.replace(path)
    print(f"已下载并校验 {item['name']}", flush=True)


def prepare(arch, lock, cache):
    platform, wheel_arch = ARCHES[arch]
    files = lock["files"]
    binary = next(item for item in files if platform + "-lgpl" in item["name"])
    wheel = next(item for item in files if item["name"].endswith(".whl") and wheel_arch in item["name"])
    common = [item for item in files if item["name"].endswith(".tar.gz")]
    root = HERE / "runtime" / arch
    for name in ("bin", "wheels", "licenses", "sources"):
        (root / name).mkdir(parents=True, exist_ok=True)
    # 顺序读取 xz 包，避免为每个可执行文件反复解压整份上游归档。
    with tarfile.open(cache / binary["name"], "r|xz") as archive:
        for member in archive:
            if member.name.endswith(("/bin/ffmpeg", "/bin/ffprobe", "/LICENSE.txt")):
                name = Path(member.name).name
                destination = root / ("licenses/ffmpeg-LGPL-3.0.txt" if name == "LICENSE.txt" else f"bin/{name}")
                with archive.extractfile(member) as source, destination.open("wb") as output:
                    shutil.copyfileobj(source, output)
                if name != "LICENSE.txt":
                    destination.chmod(0o755)
    shutil.copyfile(cache / wheel["name"], root / "wheels" / wheel["name"])
    with zipfile.ZipFile(cache / wheel["name"]) as archive:
        license_name = next(name for name in archive.namelist() if name.endswith(".dist-info/LICENSE.txt"))
        (root / "licenses/numpy-LICENSE.txt").write_bytes(archive.read(license_name))
    for item in common:
        shutil.copyfile(cache / item["name"], root / "sources" / item["name"])
        if item["name"].startswith("ffmpeg-") and "recipes" not in item["name"]:
            with tarfile.open(cache / item["name"]) as archive:
                member = next(member for member in archive.getmembers() if member.name.endswith("/COPYING.GPLv3"))
                (root / "licenses/GPL-3.0.txt").write_bytes(archive.extractfile(member).read())
    shutil.copyfile(cache / "checksums.sha256", root / "sources/upstream-checksums.sha256")
    records = [binary, wheel, *common]
    (root / "components.json").write_text(json.dumps({
        "arch": arch, "ffmpeg": lock["ffmpeg_version"], "numpy": lock["numpy_version"],
        "release": lock["ffmpeg_build_release"], "files": records,
    }, indent=2) + "\n")
    source_info = [
        f"Architecture: {arch} ({wheel_arch})",
        f"FFmpeg/ffprobe: {lock['ffmpeg_version']} / LGPL-3.0-or-later build",
        f"Upstream build release: {lock['ffmpeg_build_release']}",
        "Build requirements: Linux >= 4.18, glibc >= 2.28.",
        "Build recipes are included under sources/ffmpeg-build-recipes-*.tar.gz.",
        "Matching FFmpeg source and NumPy sdist are included under sources/.",
        "The upstream build scripts include dependency source locations and build options.",
        "FFmpeg executables are copied unchanged; the Python application invokes subprocesses.",
        "This runtime bundle does not enable or configure GPU acceleration.",
        "", "Pinned download records:",
    ]
    for item in records:
        source_info.extend([item["name"], item["url"], "SHA256 " + item["sha256"], ""])
    (root / "SOURCE_INFO.txt").write_text("\n".join(source_info))
    notices = [
        "Third-party components distributed with musicdedupe", "",
        "FFmpeg/ffprobe: copyright the FFmpeg developers and contributors.",
        "This is the upstream LGPL variant; its supplied license is reproduced below.",
        "See SOURCE_INFO.txt and the bundled build recipes for sources and dependency information.",
        "", (root / "licenses/ffmpeg-LGPL-3.0.txt").read_text(),
        "", (root / "licenses/GPL-3.0.txt").read_text(),
        "", "NumPy and bundled numerical libraries:",
        (root / "licenses/numpy-LICENSE.txt").read_text(),
    ]
    (root / "THIRD_PARTY_NOTICES.txt").write_text("\n".join(notices))
    print(f"已准备 {arch}：{root}", flush=True)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError) as exc:
        raise SystemExit(str(exc)) from exc
