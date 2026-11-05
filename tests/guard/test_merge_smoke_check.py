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
import tempfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "merge_smoke_check.py"
CLEAN_TEST = "def test_demo():\n    assert 1 + 1 == 2\n"
VIOLATING_TEST = "def test_demo():\n    print('调试')\n    assert 1 + 1 == 2\n"


def _criteria_path(report: str) -> Path:
    """从输出首行「判据来源：<path>（…）」里取出判据文件路径。"""
    first = report.splitlines()[0]
    return Path(first.split("：", 1)[1].split("（", 1)[0].strip())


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


def test_冒烟当前HEAD时界面门禁明示未评估(module, repo, monkeypatch):
    """ref==HEAD 时改动集恒为空，门禁的「跳过」不得被读成「通过」。

    在分支自己的 checkout 里冒烟恰好就是这个形态，界面门禁实际未参与评估（#274
    合并前的冒烟即如此）。结论仍是放行，但报告必须写明没评估。
    """
    _commit_file(repo, "frontend/src/App.vue", "const a = 1\n", "base")
    monkeypatch.setattr(module, "e2e_gate_check",
                        lambda dest, changed: (True, "[界面测试门禁] 本次未触及界面/契约路径，跳过"))
    ok, line = module._e2e_gate(repo, repo, "HEAD", [])
    assert ok is True
    assert "未评估" in line
    assert "跳过" not in line


def test_传分支名时界面门禁原样生效(module, repo, monkeypatch):
    """改动集非空时照常走门禁，不被「未评估」覆盖。"""
    _commit_file(repo, "frontend/src/App.vue", "const a = 1\n", "base")
    seen = []
    monkeypatch.setattr(module, "e2e_gate_check",
                        lambda dest, changed: (seen.append(list(changed)) or (True, "门禁原样输出")))
    ok, line = module._e2e_gate(repo, repo, "HEAD", ["frontend/src/App.vue"])
    assert (ok, line) == (True, "门禁原样输出")
    assert seen == [["frontend/src/App.vue"]]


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


# ---------- #215：判据必须与被冒烟的 ref 同一份 ----------

#: 造一份「ref 自己的判据」：只把带 STUB-FORBIDDEN 标记的文件判成违规。
#: 调用方的真实判据里没有 G-STUB，所以它报不报红，直接暴露冒烟读的是哪一份判据。
STUB_RULES = '''"""合成仓库内的假判据（#215 对照用例用）。"""
from pathlib import Path


class _Violation:
    def __init__(self, rule, path, line, message):
        self.rule, self.path, self.line, self.message = rule, path, line, message

    def render(self):
        return f"[{self.rule}] {self.path}:{self.line} {self.message}"


RULE_META = {"G-STUB": object()}


def scan_repo(repo_root: Path):
    found = []
    for path in sorted(repo_root.rglob("*.py")):
        rel = path.relative_to(repo_root).as_posix()
        if rel.startswith("tests/guard/"):
            continue
        if "STUB-FORBIDDEN" in path.read_text(encoding="utf-8", errors="replace"):
            found.append(_Violation("G-STUB", rel, 1, "ref 内判据自造的违规"))
    return found


'''

STUB_ALLOWLIST = '''"""合成仓库内的假豁免表：不豁免任何东西。"""
CLEANUP_ENTRIES = ()


def apply_allowlist(violations, entries, stale_scope=None):
    return list(violations), []


def acknowledged(violations, stale_scope=None):
    return list(violations), [], []


'''


def _commit_stub_criteria(repo: Path) -> None:
    """把假判据提交进临时仓库，模拟「这个 ref 自带 tests/guard」。"""
    for rel, content in (("tests/__init__.py", '""""""\n'),
                         ("tests/guard/__init__.py", '""""""\n'),
                         ("tests/guard/rules.py", STUB_RULES),
                         ("tests/guard/allowlist.py", STUB_ALLOWLIST)):
        _commit_file(repo, rel, content, f"stub criteria: {rel}")


def test_ref_内判据报红而调用方判据看不见该形态(module, repo):
    """#215 反向：ref 自带的判据造出一条真实判据没有的违规，冒烟必须报出来。

    旧写法从调用方主目录导入判据，这条 G-STUB 根本不会被执行——冒烟会「通过」。
    """
    _commit_stub_criteria(repo)
    _commit_file(repo, "tests/integration/test_demo.py",
                 "def test_demo():\n    # STUB-FORBIDDEN\n    assert 1 + 1 == 2\n", "code")

    ok, report = module.smoke(repo, "HEAD")

    assert not ok, f"ref 内判据的违规没被读到：{report}"
    assert "G-STUB" in report
    assert "同一份 checkout" in report, report


def test_ref_内判据认为干净时不借用调用方判据报红(module, repo):
    """#215 正向：业务代码在被调用方真实判据下会红，但这个 ref 的判据不拦它。

    复刻今天的形状——分支同时改判据与被扫代码时，「判据旧 + 代码新」必然假红。
    `print` 在真实判据里是 G-01，假判据不认，所以冒烟应当 0 违规。
    """
    _commit_stub_criteria(repo)
    _commit_file(repo, "tests/integration/test_demo.py", VIOLATING_TEST, "code")

    ok, report = module.smoke(repo, "HEAD")

    assert ok, f"冒烟用了调用方的判据（G-01 不该出现在这个 ref 的结果里）：{report}"
    assert "G-01" not in report
    criteria = _criteria_path(report)
    assert "同一份 checkout" in report.splitlines()[0], report
    # 判据文件必须落在临时 checkout 里，而不是调用方仓库
    assert criteria.as_posix().endswith("tests/guard/rules.py"), criteria
    assert Path(tempfile.gettempdir()) in criteria.parents, criteria
    assert not str(criteria).startswith(str(REPO_ROOT)), criteria


def test_ref_无判据时退回调用方并在首行标注(module, repo):
    """被冒烟的 ref 里没有 tests/guard（合成小仓库）才允许退回，且必须写明。"""
    _commit_file(repo, "tests/integration/test_demo.py", VIOLATING_TEST, "bad")

    ok, report = module.smoke(repo, "HEAD")

    assert not ok and "G-01" in report
    assert "退回调用方判据" in report.splitlines()[0], report.splitlines()[0]


def _current_branch(repo: Path) -> str:
    """合成仓库的默认分支名随 git 配置变（master/main），不能写死。"""
    result = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"],
                            cwd=repo, capture_output=True, text=True)
    return result.stdout.strip()


def test_changed_python_files_只列本分支改动的文件(module, repo):
    """#227 的靶子：存量债务文件必须不进清单，否则早于债务修复的分支一律假红。"""
    _commit_file(repo, "backend/legacy_debt.py", "x = 1\n", "base")
    main = _current_branch(repo)
    _run_git(repo, "checkout", "-qb", "feat")
    _commit_file(repo, "backend/touched.py", "y = 2\n", "work")
    _run_git(repo, "checkout", "-q", main)

    changed = module._changed_python_files(repo, "feat")

    assert changed == ["backend/touched.py"], changed


def test_changed_python_files_认得分叉点而非最新提交(module, repo):
    """master 之后又走的提交不该被算进这条老分支的改动里。"""
    _commit_file(repo, "backend/base.py", "a = 1\n", "base")
    main = _current_branch(repo)
    _run_git(repo, "checkout", "-qb", "feat")
    _commit_file(repo, "backend/branch_only.py", "b = 2\n", "branch work")
    _run_git(repo, "checkout", "-q", main)
    _commit_file(repo, "backend/master_only.py", "c = 3\n", "master moved on")

    changed = module._changed_python_files(repo, "feat")

    assert changed == ["backend/branch_only.py"], changed
