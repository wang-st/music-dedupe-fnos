#!/usr/bin/env python3
"""使用官方 fnpack 生成两个架构独立的 FPK。"""

from __future__ import annotations

import argparse
import json
import shutil
import struct
import subprocess
import tempfile
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ARCHES = {"x86": (62, "x86_64"), "arm": (183, "aarch64")}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--arch", choices=["both", *ARCHES], default="both")
    parser.add_argument("--runtime-dir", type=Path, default=ROOT / "fnos/runtime")
    parser.add_argument("--output", type=Path, default=ROOT / "dist/fnos")
    parser.add_argument("--nosign", action="store_true", help="仅用于本地调试，不进行开发者签名。")
    args = parser.parse_args()
    fnpack = shutil.which("fnpack")
    if not fnpack:
        raise ValueError("找不到 fnpack，请先安装飞牛官方打包工具并加入 PATH。")
    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    arches = list(ARCHES) if args.arch == "both" else [args.arch]
    for arch in arches:
        validate_runtime(args.runtime_dir / arch, arch)
    args.output.mkdir(parents=True, exist_ok=True)
    source_archive = args.output / f"musicdedupe_{version}_third-party-sources"
    print(shutil.make_archive(str(source_archive), "gztar",
                              root_dir=args.runtime_dir / arches[0], base_dir="sources"))
    for arch in arches:
        output = args.output / f"musicdedupe_{version}_{arch}.fpk"
        build(fnpack, arch, version, args.runtime_dir / arch, output, args.nosign)
        print(output)


def validate_runtime(runtime, arch):
    machine, wheel_arch = ARCHES[arch]
    for name in ("ffmpeg", "ffprobe"):
        path = runtime / "bin" / name
        if not path.is_file():
            raise ValueError(f"缺少 {path}，请准备 {wheel_arch} Linux 二进制。")
        with path.open("rb") as fh:
            header = fh.read(20)
        if (len(header) != 20 or header[:6] != b"\x7fELF\x02\x01"
                or struct.unpack_from("<H", header, 18)[0] != machine):
            raise ValueError(f"{path} 不是 {wheel_arch} 的 Linux ELF64 二进制。")
    wheels = list((runtime / "wheels").glob("*.whl"))
    if len(wheels) != 1 or not wheels[0].name.startswith("numpy-2.2.6-cp312-cp312-") \
            or wheel_arch not in wheels[0].name or "manylinux" not in wheels[0].name:
        raise ValueError(f"{runtime}/wheels 需要且仅需 NumPy 2.2.6 / CPython 3.12 / {wheel_arch} 的 manylinux 轮子。")
    for name in ("THIRD_PARTY_NOTICES.txt", "SOURCE_INFO.txt"):
        path = runtime / name
        if not path.is_file() or not path.read_text().strip():
            raise ValueError(f"缺少 {path}，发布包必须附第三方许可及对应源码信息。")
    lock = json.loads((ROOT / "fnos/runtime-lock.json").read_text())
    components = runtime / "components.json"
    if (not components.is_file()
            or json.loads(components.read_text()).get("ffmpeg_profile") != lock["ffmpeg_profile"]):
        raise ValueError(f"{runtime} 尚未准备精简版 FFmpeg，请运行 fnos/prepare_runtime.py。")
    sources = [item["name"] for item in lock["files"] if item["name"].endswith(".tar.gz")]
    for name in [*sources, "build_ffmpeg.sh"]:
        if not (runtime / "sources" / name).is_file():
            raise ValueError(f"缺少 {runtime}/sources/{name}，无法单独发布对应源码。")


def build(fnpack, arch, version, runtime, output, nosign):
    with tempfile.TemporaryDirectory(prefix="musicdedupe-fpk-") as temp:
        stage = Path(temp) / "musicdedupe"
        prepare_stage(stage, arch, version, runtime)
        command = [fnpack, "build"]
        if nosign:
            command.append("--nosign")
        subprocess.run(command, cwd=stage, check=True)
        packages = [*stage.glob("*.fpk"), *stage.parent.glob("*.fpk")]
        if len(packages) != 1:
            raise ValueError("fnpack 未生成唯一的 FPK 文件。")
        shutil.move(packages[0], output)


def prepare_stage(stage, arch, version, runtime):
    payload = stage / "app"
    payload.mkdir(parents=True)
    shutil.copytree(ROOT / "app", payload / "backend/app",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store"))
    shutil.copytree(runtime, payload / "runtime", ignore=shutil.ignore_patterns("sources"))
    with (payload / "runtime/SOURCE_INFO.txt").open("a") as info:
        info.write("\nCorresponding source archive (distributed separately from the FPK):\n"
                   f"https://github.com/wang-st/music-dedupe-fnos/releases/download/v{version}/"
                   f"musicdedupe_{version}_third-party-sources.tar.gz\n")
    shutil.copyfile(ROOT / "fnos/requirements.txt", payload / "runtime/requirements.txt")
    shutil.copyfile(ROOT / "fnos/service.py", payload / "service.py")
    for name in ("LICENSE", "NOTICE"):
        shutil.copyfile(ROOT / name, payload / name)
    shutil.copyfile(ROOT / "fnos/PRIVACY.md", payload / "PRIVACY.md")
    for name in ("cmd", "config", "wizard"):
        shutil.copytree(ROOT / "fnos" / name, stage / name)
    shutil.copytree(ROOT / "fnos/ui", payload / "ui")
    for script in (stage / "cmd").iterdir():
        script.chmod(0o755)
    for size, name in ((64, "ICON.PNG"), (256, "ICON_256.PNG")):
        shutil.copyfile(payload / f"ui/images/icon_{size}.png", stage / name)
    for name in ("ffmpeg", "ffprobe"):
        (payload / "runtime/bin" / name).chmod(0o755)
    manifest = (ROOT / "fnos/manifest.in").read_text()
    for key, value in (("VERSION", version), ("PLATFORM", arch)):
        manifest = manifest.replace(f"@{key}@", value)
    (stage / "manifest").write_text(manifest)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        raise SystemExit(str(exc)) from exc
