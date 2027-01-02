"""提交前检查脚本的测试（#58）。

覆盖纯函数、暂存区内容读取、git 失败处理与 hook 安装/卸载；暂存语义用临时
git 仓库端到端验证，避免碰真实暂存区。
"""
from __future__ import annotations

import importlib.util
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = REPO_ROOT / "scripts"
SCRIPT = SCRIPTS_DIR / "pre_commit_check.py"
GATE = SCRIPTS_DIR / "ruff_gate.py"
CLEAN_TEST = "def test_demo():\n    assert 1 + 1 == 2\n"
VIOLATING_TEST = "def test_demo():\n    print('调试')\n    assert 1 + 1 == 2\n"


def _load():
    # 脚本 import 同目录的 ruff_gate（#227 共用实现），按文件加载时要把脚本目录放上路径
    if str(SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPTS_DIR))
    spec = importlib.util.spec_from_file_location("pre_commit_check_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run_git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def _make_repo(tmp_path: Path) -> Path:
    """复制脚本与护栏规则到临时 git 仓库，避免测试触碰真实暂存区。"""
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    (repo / "tests").mkdir()
    shutil.copy2(SCRIPT, repo / "scripts" / "pre_commit_check.py")
    # pre_commit_check 依赖同目录的 ruff_gate；真实仓库里两个文件一起存在，
    # 合成仓库只复制一个就会 ModuleNotFoundError（不是脚本的错，是现场缺件）。
    shutil.copy2(GATE, repo / "scripts" / "ruff_gate.py")
    shutil.copy2(SCRIPTS_DIR / "business_dependency_guard.py", repo / "scripts" / "business_dependency_guard.py")
    shutil.copy2(REPO_ROOT / "tests" / "__init__.py", repo / "tests" / "__init__.py")
    shutil.copytree(
        REPO_ROOT / "tests" / "guard",
        repo / "tests" / "guard",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    _run_git(repo, "init", "-q")
    _run_git(repo, "config", "user.email", "guard@example.invalid")
    _run_git(repo, "config", "user.name", "guard test")
    return repo


def _run_check(repo: Path, *args: str) -> subprocess.CompletedProcess:
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    return subprocess.run(
        [sys.executable, "scripts/pre_commit_check.py", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
    )


def _commit_base(repo: Path) -> Path:
    test_file = repo / "tests" / "integration" / "test_demo.py"
    test_file.parent.mkdir(parents=True, exist_ok=True)
    test_file.write_text(CLEAN_TEST, encoding="utf-8", newline="\n")
    _run_git(repo, "add", "tests/integration/test_demo.py")
    _run_git(repo, "commit", "-qm", "base")
    return test_file


def _remove_repo(path: Path) -> None:
    """Windows 下 git 对象是只读的，rmtree 前逐个恢复写权限。"""

    def _on_error(func, target, _error):
        try:
            os.chmod(target, stat.S_IWRITE)
            func(target)
        except OSError:
            return

    shutil.rmtree(path, onerror=_on_error)


@pytest.fixture
def repo(tmp_path):
    created = _make_repo(tmp_path)
    yield created
    _remove_repo(created)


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


def test_secret_scan_skips_directory_paths():
    """未跟踪目录（如并行 worktree 根）不能被当成文件读取并报权限错误。"""
    checks = _load()
    hits, unscanned = checks._secret_hits(["."], staged=False)
    assert hits == []
    assert unscanned == []


def test_env_secret_scan_handles_export_assignments():
    checks = _load()
    assert checks.find_secret_issues(".env", "export DB_PASSWORD=" + "Zx9Qw2Lm7Np4" + "\n")
    assert checks.find_secret_issues(".env", 'export API_TOKEN="' + "Qw8Er7Ty6Ui5" + '"\n')


def test_oversized_and_binary_files_are_reported_unscanned(tmp_path, monkeypatch):
    checks = _load()
    monkeypatch.setattr(checks, "ROOT", tmp_path)
    (tmp_path / "big.txt").write_bytes(b"a" * (checks.MAX_SECRET_SCAN_BYTES + 1))
    (tmp_path / "blob.bin").write_bytes(b"\x00abc")
    hits, unscanned = checks._secret_hits(["big.txt", "blob.bin"], staged=False)
    assert hits == []
    assert {path for path, _ in unscanned} == {"big.txt", "blob.bin"}


def test_git_listing_failure_raises_instead_of_returning_empty(monkeypatch):
    checks = _load()
    with pytest.raises(checks.CheckError):
        checks._z_paths("rev-parse", "--verify", "refs/heads/definitely-missing")
    monkeypatch.setattr(
        checks,
        "_staged_paths",
        lambda: (_ for _ in ()).throw(checks.CheckError("git 不可用")),
    )
    assert checks.run_checks(staged=True) == 1, "git 枚举失败必须返回非 0，不能当作空列表通过"


def test_staged_snapshot_read_failure_raises():
    checks = _load()
    with pytest.raises(checks.CheckError):
        checks._read_snapshot("no/such/staged-file.py", staged=True)


def test_staged_check_reads_index_when_worktree_is_clean(repo):
    """暂存违规 + 工作区干净：必须按索引内容报红，而不是读工作区放行。"""
    test_file = _commit_base(repo)
    test_file.write_text(VIOLATING_TEST, encoding="utf-8", newline="\n")
    _run_git(repo, "add", "tests/integration/test_demo.py")
    test_file.write_text(CLEAN_TEST, encoding="utf-8", newline="\n")

    result = _run_check(repo, "--staged")
    assert result.returncode != 0, result.stdout
    assert "[G-01]" in result.stdout


def test_staged_check_passes_when_index_is_clean_even_if_worktree_is_dirty(repo):
    """暂存内容干净时通过；工作区未暂存的违规不参与本次提交检查。"""
    test_file = _commit_base(repo)
    test_file.write_text(VIOLATING_TEST, encoding="utf-8", newline="\n")

    result = _run_check(repo, "--staged")
    assert result.returncode == 0, result.stdout
    assert "全部通过" in result.stdout


def _register_cleanup_entry(repo: Path) -> Path:
    """在临时仓库登记一条存量豁免，并提交一个仍带违规的登记文件。"""
    allowlist_path = repo / "tests" / "guard" / "allowlist.py"
    text = allowlist_path.read_text(encoding="utf-8")
    marker = "CLEANUP_ENTRIES: tuple[CleanupEntry, ...] = ("
    assert marker in text
    allowlist_path.write_text(text.replace(
        marker,
        "CLEANUP_ENTRIES: tuple[CleanupEntry, ...] = (\n"
        "    CleanupEntry(rule='G-01', path='tests/e2e/legacy_demo.py',\n"
        "                 ticket='#58', reason='存量豁免', max_count=1),",
    ), encoding="utf-8", newline="\n")
    legacy = repo / "tests" / "e2e" / "legacy_demo.py"
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text(VIOLATING_TEST, encoding="utf-8", newline="\n")
    _run_git(repo, "add", "tests/guard/allowlist.py", "tests/e2e/legacy_demo.py")
    _run_git(repo, "commit", "-qm", "register cleanup entry")
    return legacy


def test_staged_commit_of_unrelated_file_ignores_out_of_scope_entries(repo):
    """提交不涉及登记文件时，staged 部分扫描不得把豁免条目误判为过期。"""
    _commit_base(repo)
    _register_cleanup_entry(repo)
    unrelated = repo / "tests" / "integration" / "test_another.py"
    unrelated.write_text(CLEAN_TEST, encoding="utf-8", newline="\n")
    _run_git(repo, "add", "tests/integration/test_another.py")

    result = _run_check(repo, "--staged")
    assert result.returncode == 0, result.stdout
    assert "过期条目" not in result.stdout


def test_staged_commit_of_registered_file_still_reports_stale(repo):
    """登记文件本次被修好并暂存时，staged 扫描仍要报过期条目（burn-down 不失效）。"""
    _commit_base(repo)
    legacy = _register_cleanup_entry(repo)
    legacy.write_text(CLEAN_TEST, encoding="utf-8", newline="\n")
    _run_git(repo, "add", "tests/e2e/legacy_demo.py")

    result = _run_check(repo, "--staged")
    assert result.returncode != 0, result.stdout
    assert "过期条目" in result.stdout


def test_unscanned_file_is_reported_as_warning(repo):
    """超过扫描上限的文件不能静默跳过：通过检查但必须明确列出未扫描。"""
    _commit_base(repo)
    checks = _load()
    (repo / "big.txt").write_bytes(b"a" * (checks.MAX_SECRET_SCAN_BYTES + 1))
    _run_git(repo, "add", "big.txt")

    result = _run_check(repo, "--staged")
    assert result.returncode == 0, result.stdout
    assert "未扫描" in result.stdout
    assert "big.txt" in result.stdout


def test_install_and_uninstall_hook_use_current_worktree_script(repo, monkeypatch):
    checks = _load()
    monkeypatch.setattr(checks, "ROOT", repo)

    assert checks.install_hook() == 0
    hook = repo / ".git" / "hooks" / "pre-commit"
    content = hook.read_text(encoding="utf-8")
    assert "git rev-parse --show-toplevel" in content, "hook 必须定位当前提交所在 worktree"
    assert 'script="$root/scripts/pre_commit_check.py"' in content
    assert "缺少 scripts/pre_commit_check.py" in content, "脚本缺失时必须给出明确提示"
    assert checks.uninstall_hook() == 0
    assert not hook.exists()


# ---- 分层方向判据（import-linter）接线 ----

LAYER_CONFIG = """# 分层方向判据（合成仓库配置；中文注释复现真实仓库 .importlinter 的编码形态）。
[importlinter]
root_packages =
    backend

[importlinter:contract:layers]
name = 分层方向：低层不得 import 高层
type = layers
layers =
    backend.high
    backend.low
"""


def _layer_repo(tmp_path: Path, monkeypatch, *, low_imports_high: bool):
    """构造 backend.low / backend.high 两层最小仓库，把判据全局指向它。"""
    checks = _load()
    repo = tmp_path / "layer-repo"
    (repo / "backend").mkdir(parents=True)
    for package in ("low", "high"):
        (repo / "backend" / package).mkdir(parents=True)
        for module in ("__init__.py", "mod.py"):
            (repo / "backend" / package / module).write_text("", encoding="utf-8")
    (repo / "backend" / "__init__.py").write_text("", encoding="utf-8")
    if low_imports_high:
        (repo / "backend" / "low" / "mod.py").write_text(
            "from backend.high import mod\n", encoding="utf-8"
        )
    (repo / ".importlinter").write_text(LAYER_CONFIG, encoding="utf-8", newline="\n")
    monkeypatch.setattr(checks, "ROOT", repo)
    monkeypatch.setattr(checks, "BACKEND", repo / "backend")
    monkeypatch.setattr(checks, "_IMPORT_LINTER_CONFIG", repo / ".importlinter")
    monkeypatch.setattr(checks, "_IMPORT_LINTER_BASELINE", repo / ".importlinter_baseline.txt")
    return checks


def test_import_linter_completes_judgement_on_non_ascii_config(tmp_path, monkeypatch):
    """配置含 UTF-8 中文时判据必须完成判定：子进程默认编码不是 UTF-8 的机器上，
    import-linter 读配置即崩溃，判据拿不到结果。"""
    checks = _layer_repo(tmp_path, monkeypatch, low_imports_high=False)

    ok, detail = checks.check_import_linter(["backend/low/mod.py"])

    assert ok, detail
    assert "无法完成判定" not in detail
    assert "0 条违规全部在基线内" in detail


def test_import_linter_blocks_real_lower_to_higher_import(tmp_path, monkeypatch):
    """真违规仍然红：强制子进程 UTF-8 只修编码，判据射程不放宽。"""
    checks = _layer_repo(tmp_path, monkeypatch, low_imports_high=True)

    ok, detail = checks.check_import_linter(["backend/low/mod.py"])

    assert not ok
    assert "[新增违规] backend.low.mod -> backend.high.mod" in detail


def test_run_lint_imports_forces_utf8_and_pythonpath_on_child(monkeypatch):
    """子进程环境必须显式带 UTF-8 模式与 ROOT/BACKEND 路径；父环境的
    PYTHONUTF8=0 不许透传进来（真实仓库提交环境不可控）。"""
    checks = _load()
    monkeypatch.setenv("PYTHONUTF8", "0")
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(("other-checkout/backend", "other-checkout")))
    captured: dict[str, object] = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        captured.update(kwargs)
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    monkeypatch.setattr(checks.subprocess, "run", fake_run)

    checks._run_lint_imports()

    env = captured["env"]
    assert env["PYTHONUTF8"] == "1"
    path_parts = env["PYTHONPATH"].split(os.pathsep)
    assert path_parts[0] == str(checks.ROOT)
    assert path_parts[1] == str(checks.BACKEND)
    assert "other-checkout/backend" not in path_parts
    assert "other-checkout" not in path_parts
    assert captured["cwd"] == str(checks.ROOT)


def test_parse_lint_violations_reads_multiline_number_lists():
    """多行号列表（l.14, l.15, ...）的违规必须整条解析——解析盲区曾让
    qiaoyou_sim 三对真实违规从未进棘轮对比（修复前正则只认单行号）。"""
    checks = _load()
    output = (
        "分层方向：低层不得 import 高层\n"
        "-------------------\n"
        "\n"
        "backend.scripts is not allowed to import commands:\n"
        "\n"
        "- backend.scripts.qiaoyou_sim.helpers -> commands (l.14, l.15, l.16, l.17)\n"
        "\n"
        "- backend.scripts.qiaoyou_sim.reset_and_run_all -> commands (l.214, l.215)\n"
        "\n"
        "Contracts: 2 kept, 1 broken.\n"
    )

    violations = checks._parse_lint_violations(output)

    assert [(src, dst) for src, dst, _ in violations] == [
        ("backend.scripts.qiaoyou_sim.helpers", "commands"),
        ("backend.scripts.qiaoyou_sim.reset_and_run_all", "commands"),
    ]
    assert violations[0][2] == "14, 15, 16, 17"
    assert violations[1][2] == "214, 215"


def test_parse_lint_violations_joins_console_wrapped_entries():
    """控制台宽度折行的条目（长源名 + 多行号列表断在逗号后）必须拼接成一条解析，
    不许整条静默丢失；小节标题与汇总行不许混入条目。"""
    checks = _load()
    output = (
        "backend.scripts is not allowed to import commands:\n"
        "\n"
        "- backend.scripts.qiaoyou_sim.run_declarations_and_validate -> commands (l.14, \n"
        "l.15)\n"
        "\n"
        "Broken contracts\n"
        "----------------\n"
        "\n"
        "分层方向：低层不得 import 高层\n"
        "-------------------\n"
        "\n"
        "backend.models is not allowed to import policy:\n"
        "\n"
        "- backend.models -> policy (l.9)\n"
    )

    violations = checks._parse_lint_violations(output)

    assert [(src, dst) for src, dst, _ in violations] == [
        ("backend.scripts.qiaoyou_sim.run_declarations_and_validate", "commands"),
        ("backend.models", "policy"),
    ]
    assert violations[0][2] == "14, 15"


def test_parse_lint_violations_drops_unclosed_buffer_and_section_headers():
    """没等到 ")" 收口的畸形块不许产出违规；标题行（":" 结尾）不许并入条目。"""
    checks = _load()
    output = (
        "backend.scripts is not allowed to import commands:\n"
        "- backend.scripts.x -> commands (l.3\n"  # 折行残尾后再无收口，跟着新条目
        "\n"
        "- backend.scripts.y -> commands (l.4)\n"
    )

    violations = checks._parse_lint_violations(output)

    assert [(src, dst) for src, dst, _ in violations] == [
        ("backend.scripts.y", "commands"),
    ]


def test_real_lint_output_catches_qiaoyou_pairs_with_fixed_parser():
    """Formal scripts are now composition roots: keep the live imports and
    require the actual production config and empty violation ratchet to agree."""
    import ast

    checks = _load()
    for name in ("helpers", "reset_and_run_all", "run_declarations_and_validate"):
        source = REPO_ROOT / "backend/scripts/qiaoyou_sim" / (name + ".py")
        assert any(isinstance(node, ast.ImportFrom) and
                   (node.module == "commands" or (node.module or "").startswith("commands."))
                   for node in ast.walk(ast.parse(source.read_text(encoding="utf-8"))))
    result = checks._run_lint_imports()
    output = checks._text(result.stdout)
    assert result.returncode == 0, output + checks._text(result.stderr)
    assert checks._parse_lint_violations(output) == []
    baseline, bad = checks._parse_baseline()
    assert not bad and not baseline
    ok, detail = checks.check_import_linter(["backend/scripts/qiaoyou_sim/helpers.py"])
    assert ok, detail


def test_real_lint_output_rejects_command_importing_script_root(tmp_path, monkeypatch):
    """Exercise the real linter and parser with the reverse of the now-legal
    script -> command composition edge, not fabricated console output."""
    checks = _load()
    backend = tmp_path / "backend"
    for package in ("scripts", "commands"):
        (backend / package).mkdir(parents=True)
        (backend / package / "__init__.py").write_text("", encoding="utf-8")
    (backend / "__init__.py").write_text("", encoding="utf-8")
    helper = backend / "scripts/helper.py"
    command = backend / "commands/entry.py"
    helper.write_text("from backend.commands import entry\n", encoding="utf-8")
    command.write_text("", encoding="utf-8")
    # Same two real layer members and order from production; the synthetic
    # fixture is intentionally minimal, not a modification of production rules.
    config = tmp_path / ".importlinter"
    members = checks._layer_member_names()
    assert "backend.scripts" in members and "backend.commands" in members
    config.write_text(
        "[importlinter]\nroot_packages =\n    backend\n"
        "[importlinter:contract:layers]\nname = 分层方向\ntype = layers\n"
        "layers =\n    backend.scripts\n    backend.commands\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(checks, "ROOT", tmp_path)
    monkeypatch.setattr(checks, "BACKEND", backend)
    monkeypatch.setattr(checks, "_IMPORT_LINTER_CONFIG", config)
    result = checks._run_lint_imports()
    assert result.returncode == 0, checks._text(result.stdout)
    assert checks._parse_lint_violations(checks._text(result.stdout)) == []
    helper.write_text("", encoding="utf-8")
    command.write_text("from backend.scripts import helper\n", encoding="utf-8")
    result = checks._run_lint_imports()
    assert result.returncode != 0
    violations = checks._parse_lint_violations(checks._text(result.stdout))
    assert ("backend.commands.entry", "backend.scripts.helper", "1") in violations, checks._text(result.stdout)


def test_layer_registration_failure_cannot_be_hidden_by_clean_lint(tmp_path, monkeypatch):
    checks = _layer_repo(tmp_path, monkeypatch, low_imports_high=False)
    monkeypatch.setattr(checks, "check_layer_registration", lambda: (False, "未登记的新模块"))
    ok, _ = checks.check_import_linter(["backend/low/mod.py"])
    assert not ok
