"""分层入口脚本的参数解析（quick / last / full 与 pytest 透传）与前端单测门禁。

回归点：文档示例 `quick -k tax` 曾因脚本用 argparse.parse_args 直接报
unrecognized arguments，导致分层透传从来没真正生效过。
前端门禁回归点：#174 后 useDashboardData 的过期断言能在 master 上长期红，
根因是整套前端单测不在任何门禁里且缺依赖时无人报错——full 必须跑 vitest、
缺依赖必须非 0 退出并打印补救命令，不许静默跳过。
"""
from __future__ import annotations

import importlib.util
import io
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "run_test_layers.py"
sys.path.insert(0, str(SCRIPT.parent))  # affected_selection 与脚本同目录


@pytest.fixture(scope="module")
def layers():
    spec = importlib.util.spec_from_file_location("run_test_layers_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_documented_passthrough_keeps_argument_order(layers):
    assert layers.parse_layer_args(["quick", "-k", "tax"]) == ("quick", ["-k", "tax"])


def test_layer_name_must_come_first(layers):
    """层名前置是原有契约（argparse choices 也这么要求），不被选项打散。"""
    with pytest.raises(SystemExit) as refused:
        layers.parse_layer_args(["--tb=short"])
    assert "未知分层" in str(refused.value)


def test_no_arguments_runs_quick(layers):
    assert layers.parse_layer_args([]) == ("quick", [])


def test_unknown_layer_is_rejected_before_running_anything(layers):
    with pytest.raises(SystemExit) as refused:
        layers.parse_layer_args(["quik", "-k", "tax"])
    assert "未知分层" in str(refused.value)


def test_layer_names_cover_the_documented_five_layers(layers):
    assert list(layers.LAYERS) == ["quick", "affected", "last", "full", "e2e"]


def test_e2e_layer_preserves_runner_arguments(layers):
    assert layers.parse_layer_args(["e2e", "base", "--fail-fast"]) == (
        "e2e", ["base", "--fail-fast"])


def test_affected_dispatches_with_changed_files(layers, monkeypatch, tmp_path):
    """affected 的参数是改动文件不是 pytest 透传；命中文件直接作为收集目标交给 pytest。"""
    import affected_selection
    seen = {}
    (tmp_path / "backend").mkdir()
    (tmp_path / "backend" / "x.py").write_text("X = 1\n", encoding="utf-8")

    def fake_run_pytest(label, args):
        seen["label"], seen["args"] = label, list(args)
        return 0

    fake = affected_selection.Impact(changed=["backend/x.py"],
                                     affected_modules=["backend/x.py"],
                                     test_files=["tests/unit/test_x.py"])
    monkeypatch.setattr(layers, "run_pytest", fake_run_pytest)
    monkeypatch.setattr(layers, "ROOT", tmp_path)
    monkeypatch.setattr(layers, "build_graph",
                        lambda root: affected_selection.DependencyGraph())
    monkeypatch.setattr(layers, "compute_impact", lambda graph, changed: fake)
    monkeypatch.setattr(sys, "argv",
                        ["run_test_layers.py", "affected", str(tmp_path / "backend" / "x.py")])
    assert layers.main() == 0
    assert seen["label"].startswith("受影响层 affected"), seen
    assert seen["args"][0] == "tests/unit/test_x.py", seen
    assert "-n" in seen["args"] and "auto" in seen["args"]
    assert "--dist" in seen["args"] and "loadscope" in seen["args"], seen


def test_affected_without_paths_prints_usage(layers):
    with pytest.raises(SystemExit) as refused:
        layers.run_affected([])
    assert "affected" in str(refused.value)


def test_affected_ground_change_falls_back_to_quick(layers, monkeypatch):
    """地基改动（命中过半/conftest）转跑 quick，而不是跑一个等价全量的假选靶。"""
    import affected_selection
    seen = {}

    def fake_run_pytest(label, args):
        seen["label"], seen["args"] = label, list(args)
        return 0

    ground = affected_selection.Impact(changed=["backend/enums.py"],
                                       affected_modules=list(layers.QUICK_TARGETS),
                                       test_files=["tests/unit/test_x.py"],
                                       is_ground=True,
                                       ground_reason="命中 300/400（75% > 50%），改的是地基模块，选靶等价全量")
    monkeypatch.setattr(layers, "run_pytest", fake_run_pytest)
    monkeypatch.setattr(layers, "build_graph", lambda root: None)
    monkeypatch.setattr(layers, "compute_impact", lambda graph, changed: ground)
    monkeypatch.setattr(sys, "argv", ["run_test_layers.py", "affected", "backend/enums.py"])
    assert layers.main() == 0
    assert "quick" in seen["label"], seen
    assert seen["args"][:2] == ["tests/unit", "tests/guard"], seen


# ── 合并门禁模式：affected --from-git <基点>（纪律 6：合并前 full → 选靶，三类例外保留）──

def test_resolve_changed_from_git_classifies_and_filters(layers, monkeypatch, tmp_path):
    """分支 diff 分类：代码/测试进选靶、frontend 单列、删除按 --diff-filter=D 精确判、
    docs 等无关文件单列（不用「磁盘不存在」判删除——干净检出里它们也不存在）。"""
    (tmp_path / "backend").mkdir()
    (tmp_path / "backend" / "x.py").write_text("X = 1\n", encoding="utf-8")

    class FakeCompleted:
        returncode = 0
        stderr = ""

        def __init__(self, stdout):
            self.stdout = stdout

    outputs = {
        ("--name-only",): FakeCompleted(
            "backend/x.py\nfrontend/src/a.js\ndocs/note.md\nbackend/old.py\n"),
        ("--name-only", "--diff-filter=D"): FakeCompleted("backend/old.py\n"),
    }

    def fake_run(cmd, **kwargs):
        return outputs[tuple(cmd[2:-1])]

    monkeypatch.setattr(layers.subprocess, "run", fake_run)
    code, frontend, deleted, ignored = layers.resolve_changed_from_git("master")

    assert code == ["backend/x.py"], code
    assert frontend == ["frontend/src/a.js"], frontend
    assert deleted == ["backend/old.py"], deleted
    assert ignored == ["docs/note.md"], ignored


def test_affected_from_git_runs_selection_then_vitest(layers, monkeypatch, tmp_path):
    """合并门禁：backend 改动走选靶（loadscope），frontend 改动追加整套 vitest，退出码合并。"""
    import affected_selection
    calls = []
    (tmp_path / "backend").mkdir()
    (tmp_path / "backend" / "x.py").write_text("X = 1\n", encoding="utf-8")
    fake = affected_selection.Impact(changed=["backend/x.py"],
                                     affected_modules=["backend/x.py"],
                                     test_files=["tests/unit/test_x.py"])
    monkeypatch.setattr(layers, "ROOT", tmp_path)
    monkeypatch.setattr(layers, "resolve_changed_from_git",
                        lambda base: (["backend/x.py"], ["frontend/src/ui.js"], [], []))
    monkeypatch.setattr(layers, "build_graph", lambda root: affected_selection.DependencyGraph())
    monkeypatch.setattr(layers, "compute_impact", lambda graph, changed: fake)

    def fake_run_pytest(label, args):
        calls.append("pytest")
        return 0

    monkeypatch.setattr(layers, "run_pytest", fake_run_pytest)
    monkeypatch.setattr(layers, "run_frontend_unit_tests", lambda: calls.append("vitest") or 0)
    monkeypatch.setattr(sys, "argv", ["run_test_layers.py", "affected", "--from-git", "master"])
    assert layers.main() == 0
    assert calls == ["pytest", "vitest"], calls


def test_affected_from_git_vitest_failure_makes_exit_nonzero(layers, monkeypatch, tmp_path):
    """vitest 红必须让合并门禁红——选靶绿不遮蔽前端红。"""
    import affected_selection
    (tmp_path / "backend").mkdir()
    (tmp_path / "backend" / "x.py").write_text("X = 1\n", encoding="utf-8")
    fake = affected_selection.Impact(changed=["backend/x.py"],
                                     affected_modules=["backend/x.py"],
                                     test_files=["tests/unit/test_x.py"])
    monkeypatch.setattr(layers, "ROOT", tmp_path)
    monkeypatch.setattr(layers, "resolve_changed_from_git",
                        lambda base: (["backend/x.py"], ["frontend/src/ui.js"], [], []))
    monkeypatch.setattr(layers, "build_graph", lambda root: affected_selection.DependencyGraph())
    monkeypatch.setattr(layers, "compute_impact", lambda graph, changed: fake)
    monkeypatch.setattr(layers, "run_pytest", lambda label, args: 0)
    monkeypatch.setattr(layers, "run_frontend_unit_tests", lambda: 1)
    monkeypatch.setattr(sys, "argv", ["run_test_layers.py", "affected", "--from-git", "master"])
    assert layers.main() != 0


def test_affected_from_git_deleted_files_hint_discipline_six(layers, monkeypatch, tmp_path, capsys):
    """分支含删除文件时必须提示人工确认票型——affected 对删除票会漏靶（纪律 6）。"""
    monkeypatch.setattr(layers, "ROOT", tmp_path)
    monkeypatch.setattr(layers, "resolve_changed_from_git",
                        lambda base: ([], [], ["backend/removed.py"], []))
    monkeypatch.setattr(sys, "argv", ["run_test_layers.py", "affected", "--from-git", "master"])
    assert layers.main() == 0
    out = capsys.readouterr().out
    assert "removed.py" in out
    assert "纪律 6" in out and "full" in out


def test_full_layer_runs_frontend_unit_gate_after_pytest(layers, monkeypatch):
    """合并层 = pytest 全量 + 前端整套单测；两步都要跑，红因不互相遮蔽。"""
    calls = []
    monkeypatch.setattr(layers, "run_pytest",
                        lambda label, args: calls.append("pytest") or 0)
    monkeypatch.setattr(layers, "run_frontend_unit_tests",
                        lambda: calls.append("vitest") or 0)
    monkeypatch.setattr(sys, "argv", ["run_test_layers.py", "full"])
    assert layers.main() == 0
    assert calls == ["pytest", "vitest"]


def test_full_layer_is_red_when_frontend_gate_fails(layers, monkeypatch):
    """前端单测失败必须让门禁退出码非 0——“失败必须变红”是加门禁的唯一目的。"""
    monkeypatch.setattr(layers, "run_pytest", lambda label, args: 0)
    monkeypatch.setattr(layers, "run_frontend_unit_tests", lambda: 1)
    monkeypatch.setattr(sys, "argv", ["run_test_layers.py", "full"])
    assert layers.main() != 0


def test_quick_layer_stays_pytest_only(layers, monkeypatch):
    """quick 不跑 vitest：日常层预算 6 分钟（纪律 7）不含前端步骤，别悄悄加厚。"""
    calls = []
    monkeypatch.setattr(layers, "run_pytest", lambda label, args: 0)
    monkeypatch.setattr(layers, "run_frontend_unit_tests", lambda: calls.append("vitest") or 0)
    monkeypatch.setattr(sys, "argv", ["run_test_layers.py", "quick"])
    assert layers.main() == 0
    assert calls == []


def test_e2e_layer_dispatches_isolated_browser_runner(layers, monkeypatch):
    seen = {}

    class Result:
        returncode = 0

    def fake_run(command, **kwargs):
        seen["command"] = command
        seen["kwargs"] = kwargs
        return Result()

    monkeypatch.setattr(layers.subprocess, "run", fake_run)
    monkeypatch.setattr(sys, "argv", ["run_test_layers.py", "e2e", "base", "--fail-fast"])
    assert layers.main() == 0
    assert seen["command"][1].endswith("run_isolated_browser_tests.py")
    assert seen["command"][2:] == ["base", "--fail-fast"]
    assert seen["kwargs"]["cwd"] == layers.ROOT


def test_e2e_layer_propagates_browser_failure(layers, monkeypatch):
    class Result:
        returncode = 1

    monkeypatch.setattr(layers.subprocess, "run", lambda *args, **kwargs: Result())
    monkeypatch.setattr(sys, "argv", ["run_test_layers.py", "e2e", "products.spec.js"])
    assert layers.main() == 1


def test_full_layer_stays_without_e2e(layers, monkeypatch):
    calls = []
    monkeypatch.setattr(layers, "run_pytest", lambda label, args: calls.append("pytest") or 0)
    monkeypatch.setattr(layers, "run_frontend_unit_tests", lambda: calls.append("vitest") or 0)
    monkeypatch.setattr(layers, "run_e2e_tests", lambda args: calls.append("e2e") or 0)
    monkeypatch.setattr(sys, "argv", ["run_test_layers.py", "full"])
    assert layers.main() == 0
    assert calls == ["pytest", "vitest"]


def test_frontend_gate_fails_loudly_without_node_modules(layers, monkeypatch, tmp_path, capsys):
    """缺 frontend/node_modules 必须非 0 + 打印补救命令，不许静默跳过（G-05 同口径）。

    新 worktree 里 node_modules 常完全不存在（不是主目录的 junction），
    这正是旧版能“绿色通过”的缺口；tmp_path 没有 vitest 目录，任何装有
    npm 的机器都应命中缺依赖分支。
    """
    monkeypatch.setattr(layers, "FRONTEND_ROOT", tmp_path)
    assert layers.run_frontend_unit_tests() != 0
    captured = capsys.readouterr()
    assert "补救" in captured.err
    assert "npm" in captured.err


def test_frontend_gate_fails_loudly_without_npm(layers, monkeypatch, capsys):
    """PATH 里没有 npm 同样必须非 0：找不到工具链不是跳过前端的理由。"""
    monkeypatch.setattr(layers.shutil, "which", lambda name: None)
    assert layers.run_frontend_unit_tests() != 0
    captured = capsys.readouterr()
    assert "补救" in captured.err

# ── #112：并行分发的依赖与分组口径必须两头都认（票面/文档/脚本一致）──

ISOLATION_REQUIREMENTS = Path(__file__).resolve().parents[2] / "tests" / "requirements-isolation.txt"
TEST_SPEC_DOC = Path(__file__).resolve().parents[2] / "docs" / "规范" / "测试规范.md"


def _captured_pytest_call(layers, monkeypatch, argv):
    """跑一次 main()，返回真正交给 pytest 的参数（断言口径而不是凭印象）。"""
    seen = {}

    def fake_run_pytest(label, args):
        seen["args"] = list(args)
        return 0

    monkeypatch.setattr(layers, "run_pytest", fake_run_pytest)
    monkeypatch.setattr(layers, "run_frontend_unit_tests", lambda: 0)
    monkeypatch.setattr(sys, "argv", argv)
    assert layers.main() == 0
    return seen["args"]


def test_isolation_requirements_declare_xdist_with_exact_version():
    """分层脚本靠 xdist 并行，依赖文件必须显式钉住它。

    现状回归点：此前文件里只有裸 pytest，本机绿是环境恰好装了 pytest-xdist 3.8.0，
    换一台干净机器 `-n auto` 会直接报未识别参数。
    """
    lines = [l.strip() for l in io.open(ISOLATION_REQUIREMENTS, encoding="utf-8").read().splitlines()
             if l.strip() and not l.strip().startswith("#")]
    pins = [l for l in lines if l.startswith("pytest-xdist")]

    assert len(pins) == 1, f"pytest-xdist 必须且只能声明一次，实际：{pins}"
    assert pins[0].startswith("pytest-xdist=="), f"必须钉死版本，实际：{pins[0]}"
    assert any(l == "pytest" or l.startswith("pytest==") for l in lines), lines


def test_full_layer_uses_the_grouping_documented_in_the_spec(layers, monkeypatch):
    """脚本 full 用 loadscope 按类分组；测试规范必须写同一条口径（票面不再要求 loadfile）。"""
    args = _captured_pytest_call(layers, monkeypatch, ["run_test_layers.py", "full"])

    assert args[:4] == ["-n", "auto", "--dist", "loadscope"], args
    spec = io.open(TEST_SPEC_DOC, encoding="utf-8").read()
    assert "--dist loadscope" in spec, "测试规范「分层执行策略」没写 full 的分组口径"
    assert "loadfile" not in spec, "测试规范里还留着 loadfile 口径，两头不认"


def test_quick_layer_keeps_default_distribution(layers, monkeypatch):
    """quick 只做进程内分摊（默认 load），不继承 full 的类分组：类内链只在场景链文件里需要。"""
    args = _captured_pytest_call(layers, monkeypatch, ["run_test_layers.py", "quick"])

    assert "-n" in args and "auto" in args
    assert "--dist" not in args, args


def test_serial_fallback_is_the_documented_switch_not_an_env_var(layers):
    """串行回退口径统一为透传 `-n 0`；曾设想的 INVENTORY_TEST_SERIAL 不得复活。"""
    source = io.open(SCRIPT, encoding="utf-8").read()

    assert "-n 0" in source, "脚本 docstring 要写清怎么强制串行，否则偶发假红无法定性"
    assert "INVENTORY_TEST_SERIAL" not in source
