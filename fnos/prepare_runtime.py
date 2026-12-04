#!/usr/bin/env python3
"""构建精简版 FFmpeg，并按锁定版本准备飞牛离线组件。"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import tempfile
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
ARCHES = {"x86": ("linux/amd64", "x86_64"), "arm": ("linux/arm64", "aarch64")}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--arch", choices=["both", *ARCHES], default="both")
    parser.add_argument("--cache", type=Path, default=HERE / "runtime/.downloads")
    args = parser.parse_args()
    lock = json.loads((HERE / "runtime-lock.json").read_text())
    arches = list(ARCHES) if args.arch == "both" else [args.arch]
    files = [item for item in lock["files"]
             if not item["name"].endswith(".whl")
             or any(ARCHES[arch][1] in item["name"] for arch in arches)]
    if not shutil.which("docker"):
        raise ValueError("请安装并启动 Docker，使用 Linux 容器构建目标架构的 FFmpeg。")
    args.cache.mkdir(parents=True, exist_ok=True)
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda item: download(item, args.cache), files))
    for arch in arches:
        prepare(arch, lock, args.cache)


def download(item, cache):
    path = cache / item["name"]
    runtime = HERE / "runtime"
    candidates = [path, *runtime.glob(f"*/sources/{item['name']}"),
                  *runtime.glob(f"*/wheels/{item['name']}")]
    for candidate in candidates:
        if not candidate.is_file():
            continue
        with candidate.open("rb") as fh:
            if hashlib.file_digest(fh, "sha256").hexdigest() != item["sha256"]:
                continue
        if candidate != path:
            shutil.copyfile(candidate, path)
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
    wheel = next(item for item in files if item["name"].endswith(".whl") and wheel_arch in item["name"])
    common = [item for item in files if item["name"].endswith(".tar.gz")]
    source = next(item for item in common if item["name"].startswith("ffmpeg-"))
    root = HERE / "runtime" / arch
    image = f"quay.io/pypa/manylinux_2_28_{wheel_arch}"
    recipe = HERE / "build_ffmpeg.sh"
    root.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=f".prepare-{arch}-", dir=root.parent) as temp:
        stage = Path(temp) / arch
        stage.mkdir()
        subprocess.run([
            "docker", "run", "--rm", "--platform", platform,
            "-v", f"{(cache / source['name']).resolve()}:/ffmpeg-source.tar.gz:ro",
            "-v", f"{recipe}:/build_ffmpeg.sh:ro",
            "-v", f"{stage}:/output",
            image, "sh", "/build_ffmpeg.sh", "/ffmpeg-source.tar.gz", "/output",
        ], check=True)
        prepare_metadata(stage, arch, lock, cache, wheel, common, image, recipe)
        # 新组件完整准备好后才替换旧运行目录，避免旧的全量构建材料混进新包。
        if root.exists():
            shutil.rmtree(root)
        stage.rename(root)
    print(f"已准备 {arch}：{root}", flush=True)


def prepare_metadata(root, arch, lock, cache, wheel, common, image, recipe):
    profile = lock["ffmpeg_profile"]
    for name in ("wheels", "sources"):
        (root / name).mkdir(exist_ok=True)
    shutil.copyfile(cache / wheel["name"], root / "wheels" / wheel["name"])
    with zipfile.ZipFile(cache / wheel["name"]) as archive:
        license_name = next(name for name in archive.namelist() if name.endswith(".dist-info/LICENSE.txt"))
        (root / "licenses/numpy-LICENSE.txt").write_bytes(archive.read(license_name))
    for item in common:
        shutil.copyfile(cache / item["name"], root / "sources" / item["name"])
    shutil.copyfile(recipe, root / "sources/build_ffmpeg.sh")
    records = [wheel, *common]
    binary_hashes = {}
    for name in ("ffmpeg", "ffprobe"):
        with (root / "bin" / name).open("rb") as fh:
            binary_hashes[name] = hashlib.file_digest(fh, "sha256").hexdigest()
    (root / "components.json").write_text(json.dumps({
        "arch": arch, "ffmpeg": lock["ffmpeg_version"], "numpy": lock["numpy_version"],
        "ffmpeg_profile": profile, "image": image, "files": records, "binaries": binary_hashes,
    }, indent=2) + "\n")
    source_info = [
        f"Architecture: {arch} ({ARCHES[arch][1]})",
        f"FFmpeg/ffprobe: {lock['ffmpeg_version']} / LGPL-3.0-or-later / {profile}",
        f"Build image: {image}",
        "Runtime uses glibc >= 2.28 and the system zlib; see ffmpeg-linked-libraries.txt.",
        "Build recipe: build_ffmpeg.sh in the separate third-party source archive; configure options: ffmpeg-buildconf.txt.",
        "Matching FFmpeg source and NumPy sdist are distributed separately from the FPK.",
        "The Python application invokes FFmpeg executables as subprocesses.",
        "The profile disables network protocols and GPU/video acceleration, retaining audio decoding, filtering, metadata and cover images.",
        "", "Built binary SHA256:",
        *[f"{name} {digest}" for name, digest in binary_hashes.items()],
        "", "Pinned download records:",
    ]
    for item in records:
        source_info.extend([item["name"], item["url"], "SHA256 " + item["sha256"], ""])
    (root / "SOURCE_INFO.txt").write_text("\n".join(source_info))
    notices = [
        "Third-party components distributed with musicdedupe", "",
        "FFmpeg/ffprobe: copyright the FFmpeg developers and contributors.",
        "This is a project-specific LGPL v3 build; its licenses are reproduced below.",
        "See SOURCE_INFO.txt and the separately distributed build recipe for sources and dependency information.",
        "", (root / "licenses/ffmpeg-LGPL-3.0.txt").read_text(),
        "", (root / "licenses/GPL-3.0.txt").read_text(),
        "", "NumPy and bundled numerical libraries:",
        (root / "licenses/numpy-LICENSE.txt").read_text(),
    ]
    (root / "THIRD_PARTY_NOTICES.txt").write_text("\n".join(notices))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        raise SystemExit(str(exc)) from exc
