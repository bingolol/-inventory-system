"""合并前干净 checkout 冒烟脚本的测试（#119 任务 2）。

用临时 git 仓库端到端验证：干净 HEAD 通过、违规 HEAD 报红、
"工作区已修但未提交"时冒烟仍报违规（#118 漏提交场景复刻）。
不触碰真实仓库的 HEAD 与工作区。
"""
from __future__ import annotations

import importlib.util
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "merge_smoke_check.py"
CLEAN_TEST = "def test_demo():\n    assert 1 + 1 == 2\n"
VIOLATING_TEST = "def test_demo():\n    print('调试')\n    assert 1 + 1 == 2\n"


def _load():
    spec = importlib.util.spec_from_file_location("merge_smoke_check_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run_git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def _make_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _run_git(repo, "init", "-q")
    _run_git(repo, "config", "user.email", "guard@example.invalid")
    _run_git(repo, "config", "user.name", "guard test")
    return repo


def _commit_file(repo: Path, rel: str, content: str, message: str) -> Path:
    target = repo / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8", newline="\n")
    _run_git(repo, "add", rel)
    _run_git(repo, "commit", "-qm", message)
    return target


def _rmtree_readonly(path: Path) -> None:
    """Windows 下 git 对象只读，rmtree 前逐个恢复写权限。"""

    def _on_error(func, target, _error):
        try:
            os.chmod(target, stat.S_IWRITE)
            func(target)
        except OSError:
            return

    shutil.rmtree(path, onerror=_on_error)


@pytest.fixture()
def module():
    return _load()


@pytest.fixture()
def repo(tmp_path: Path):
    made = _make_repo(tmp_path)
    yield made
    _rmtree_readonly(made)


def test_clean_head_passes(module, repo):
    _commit_file(repo, "tests/integration/test_demo.py", CLEAN_TEST, "base")
    ok, report = module.smoke(repo, "HEAD")
    assert ok, report
    assert "0 违规" in report


def test_violating_head_reports(module, repo):
    _commit_file(repo, "tests/integration/test_demo.py", VIOLATING_TEST, "bad")
    ok, report = module.smoke(repo, "HEAD")
    assert not ok
    assert "G-01" in report


def test_uncommitted_fix_still_reports_issue118_scenario(module, repo):
    """#118 复刻：HEAD 带违规、工作区已修复未提交——冒烟必须仍然报红。"""
    target = _commit_file(repo, "tests/integration/test_demo.py", VIOLATING_TEST, "bad")
    ok, report = module.smoke(repo, "HEAD")
    assert not ok and "G-01" in report
    # 工作区修复（未提交）：worktree 测试会绿，但干净 checkout 冒烟仍红
    target.write_text(CLEAN_TEST, encoding="utf-8", newline="\n")
    ok2, report2 = module.smoke(repo, "HEAD")
    assert not ok2 and "G-01" in report2


def test_missing_ref_fails_cleanly(module, repo):
    _commit_file(repo, "tests/integration/test_demo.py", CLEAN_TEST, "base")
    ok, report = module.smoke(repo, "no-such-ref")
    assert not ok
    assert "git archive" in report
