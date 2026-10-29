"""提交前检查脚本的纯函数测试（#58）。

只测路径/文本判定，不跑 git；hook 安装与整链路在文档中给出人工验证命令。
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "pre_commit_check.py"


def _load():
    spec = importlib.util.spec_from_file_location("pre_commit_check_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_artifact_scan_blocks_runtime_outputs_but_keeps_source():
    checks = _load()
    hits = checks._artifact_hits(
        [
            "backend/port.txt",
            "test_reverse_flow_result.json",
            "tmp/audit.db",
            "frontend/test-results/run.xml",
            "backend/reports.py",
            "tests/guard/rules.py",
        ]
    )
    assert {path for path, _ in hits} == {
        "backend/port.txt",
        "test_reverse_flow_result.json",
        "tmp/audit.db",
        "frontend/test-results/run.xml",
    }


def test_secret_scan_detects_tokens_and_assignments():
    checks = _load()
    aws_key = "AKIA" + "ABCDEFGHIJKLMNOP"
    assert checks.find_secret_issues("demo.py", f"key = {aws_key}\n")
    assignment = "api_key = " + '"' + "a" * 32 + '"'
    assert checks.find_secret_issues("demo.py", assignment + "\n")


def test_secret_scan_ignores_placeholders_and_plain_config():
    checks = _load()
    assert not checks.find_secret_issues("demo.py", 'api_key = "your_api_key_here_1234567890"\n')
    assert not checks.find_secret_issues(".env", "VITE_API_BASE_URL=http://localhost:8000\n")
    assert not checks.find_secret_issues(".env", "DB_PASSWORD=your_password_here\n")


def test_env_secret_scan_requires_secret_like_key_and_value():
    checks = _load()
    assert checks.find_secret_issues(".env", "DB_PASSWORD=" + "Zx9Qw2Lm7Np4" + "\n")
