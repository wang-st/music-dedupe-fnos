import hashlib
import json
import os
import zipfile

import pytest

from fnos.build import ROOT, prepare_stage
from fnos.prepare_runtime import prepare_metadata


@pytest.mark.parametrize("arch", ["x86", "arm"])
def test_prepare_fnpack_stage(tmp_path, arch):
    runtime = tmp_path / "runtime"
    (runtime / "bin").mkdir(parents=True)
    for name in ("ffmpeg", "ffprobe"):
        (runtime / "bin" / name).write_bytes(b"runtime component")
    (runtime / "sources").mkdir()
    (runtime / "sources/source.tar.gz").write_bytes(b"third party source")
    (runtime / "SOURCE_INFO.txt").write_text("Source information\n")

    stage = tmp_path / "musicdedupe"
    prepare_stage(stage, arch, "1.2.3", runtime)

    assert {path.name for path in stage.iterdir()} == {
        "manifest", "app", "cmd", "config", "wizard", "ICON.PNG", "ICON_256.PNG",
    }
    manifest = dict(line.split("=", 1) for line in (stage / "manifest").read_text().splitlines())
    manifest = {key.strip(): value.strip() for key, value in manifest.items()}
    assert manifest["version"] == "1.2.3"
    assert manifest["platform"] == arch
    assert "checksum" not in manifest
    assert (stage / "app" / manifest["desktop_uidir"] / "config").is_file()
    assert (stage / "app/backend/app/server.py").is_file()
    assert (stage / "app/service.py").is_file()
    assert (stage / "app/runtime/requirements.txt").is_file()
    assert not (stage / "app/runtime/sources").exists()
    source_info = (stage / "app/runtime/SOURCE_INFO.txt").read_text()
    assert "Source information" in source_info
    assert "/releases/download/v1.2.3/musicdedupe_1.2.3_third-party-sources.tar.gz" in source_info
    assert (runtime / "sources/source.tar.gz").is_file()
    assert (stage / "config/privilege").is_file()
    assert (stage / "config/resource").is_file()
    for name in ("app/runtime/bin/ffmpeg", "app/runtime/bin/ffprobe", "cmd/main"):
        assert os.access(stage / name, os.X_OK)
    for size, name in ((64, "ICON.PNG"), (256, "ICON_256.PNG")):
        assert (stage / name).read_bytes() == (ROOT / f"fnos/ui/images/icon_{size}.png").read_bytes()


def test_minimal_runtime_metadata_records_corresponding_sources_and_binaries(tmp_path):
    cache = tmp_path / "cache"
    cache.mkdir()
    stage = tmp_path / "stage"
    (stage / "bin").mkdir(parents=True)
    (stage / "licenses").mkdir()
    for name in ("ffmpeg", "ffprobe"):
        (stage / "bin" / name).write_bytes(name.encode())
    for name in ("ffmpeg-LGPL-3.0.txt", "GPL-3.0.txt"):
        (stage / "licenses" / name).write_text("license")

    lock = json.loads((ROOT / "fnos/runtime-lock.json").read_text())
    wheel = next(item for item in lock["files"] if "x86_64.whl" in item["name"])
    common = [item for item in lock["files"] if item["name"].endswith(".tar.gz")]
    with zipfile.ZipFile(cache / wheel["name"], "w") as archive:
        archive.writestr("numpy.dist-info/LICENSE.txt", "numpy license")
    for item in common:
        (cache / item["name"]).write_bytes(b"source archive")

    recipe = ROOT / "fnos/build_ffmpeg.sh"
    prepare_metadata(stage, "x86", lock, cache, wheel, common, "linux-builder", recipe)

    metadata = json.loads((stage / "components.json").read_text())
    assert metadata["ffmpeg_profile"] == lock["ffmpeg_profile"]
    assert metadata["binaries"]["ffmpeg"] == hashlib.sha256(b"ffmpeg").hexdigest()
    assert metadata["binaries"]["ffprobe"] == hashlib.sha256(b"ffprobe").hexdigest()
    assert (stage / "sources/build_ffmpeg.sh").read_bytes() == recipe.read_bytes()
    assert all((stage / "sources" / item["name"]).is_file() for item in common)
    assert "numpy license" in (stage / "THIRD_PARTY_NOTICES.txt").read_text()
