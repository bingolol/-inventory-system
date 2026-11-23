"""操作模板可从任意工作目录加载，不依赖旧工作区路径。"""

import subprocess
import sys
from pathlib import Path

import pytest


TEMPLATES = Path(__file__).resolve().parents[2] / "docs" / "操作" / "模板" / "templates"


@pytest.mark.parametrize("template", sorted(TEMPLATES.glob("[0-9][0-9]_*.py")), ids=lambda path: path.name)
def test_template_imports_client_from_its_own_location(template, tmp_path):
    loader = (
        "import importlib.util, sys; "
        "spec = importlib.util.spec_from_file_location('operation_template', sys.argv[1]); "
        "module = importlib.util.module_from_spec(spec); "
        "spec.loader.exec_module(module)"
    )
    result = subprocess.run(
        [sys.executable, "-I", "-c", loader, str(template)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert result.returncode == 0, result.stderr
