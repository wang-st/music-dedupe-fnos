#!/usr/bin/env python3
"""按 minvr-clean 的双层 tar 格式生成两个架构独立的 FPK。"""

from __future__ import annotations

import argparse
import hashlib
import shutil
import struct
import tarfile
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
    args = parser.parse_args()
    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    arches = list(ARCHES) if args.arch == "both" else [args.arch]
    for arch in arches:
        validate_runtime(args.runtime_dir / arch, arch)
    args.output.mkdir(parents=True, exist_ok=True)
    for arch in arches:
        output = args.output / f"musicdedupe_{version}_{arch}.fpk"
        build(arch, version, args.runtime_dir / arch, output)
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


def build(arch, version, runtime, output):
    with tempfile.TemporaryDirectory(prefix="musicdedupe-fpk-") as temp:
        stage = Path(temp)
        payload = stage / "payload"
        payload.mkdir()
        shutil.copytree(ROOT / "app", payload / "backend/app",
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store"))
        shutil.copytree(runtime, payload / "runtime")
        shutil.copyfile(ROOT / "fnos/requirements.txt", payload / "runtime/requirements.txt")
        shutil.copyfile(ROOT / "fnos/service.py", payload / "service.py")
        for name in ("LICENSE", "NOTICE"):
            shutil.copyfile(ROOT / name, payload / name)
        shutil.copyfile(ROOT / "fnos/PRIVACY.md", payload / "PRIVACY.md")
        for name in ("cmd", "config", "wizard", "ui"):
            shutil.copytree(ROOT / "fnos" / name, stage / name)
        for script in (stage / "cmd").iterdir():
            script.chmod(0o755)
        for name in ("ui", "config"):
            shutil.copytree(stage / name, payload / name)
        for size, name in ((64, "ICON.PNG"), (256, "ICON_256.PNG")):
            shutil.copyfile(stage / f"ui/images/icon_{size}.png", stage / name)
        for name in ("ffmpeg", "ffprobe"):
            (payload / "runtime/bin" / name).chmod(0o755)
        archive = stage / "app.tgz"
        archive_tree(payload, archive)
        checksum = hashlib.md5(archive.read_bytes()).hexdigest()
        manifest = (ROOT / "fnos/manifest.in").read_text()
        for key, value in (("VERSION", version), ("PLATFORM", arch), ("CHECKSUM", checksum)):
            manifest = manifest.replace(f"@{key}@", value)
        (stage / "manifest").write_text(manifest)
        with tarfile.open(output, "w:gz") as fpk:
            for name in ("manifest", "ICON.PNG", "ICON_256.PNG", "cmd", "config", "ui", "wizard", "app.tgz"):
                fpk.add(stage / name, arcname=name)


def archive_tree(source, output):
    with tarfile.open(output, "w:gz") as archive:
        for path in sorted(source.iterdir()):
            archive.add(path, arcname=path.name)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError) as exc:
        raise SystemExit(str(exc)) from exc
