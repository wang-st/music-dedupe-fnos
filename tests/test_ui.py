"""通过 Node 标准库执行页面的实际脚本，不依赖前端构建或测试框架。"""

import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.skipif(shutil.which("node") is None, reason="页面脚本回归测试需要 Node.js")
@pytest.mark.parametrize("scenario", ["change-scan-scope", "finishes-during-startup", "permanent-delete"])
def test_scan_page(scenario):
    root = Path(__file__).resolve().parent.parent
    result = subprocess.run([
        "node", str(root / "tests/ui/scan_scope.cjs"),
        str(root / "app/static/index.html"), scenario,
    ], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
