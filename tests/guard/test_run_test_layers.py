"""分层入口脚本的参数解析（quick / last / full 与 pytest 透传）与前端单测门禁。

回归点：文档示例 `quick -k tax` 曾因脚本用 argparse.parse_args 直接报
unrecognized arguments，导致分层透传从来没真正生效过。
前端门禁回归点：#174 后 useDashboardData 的过期断言能在 master 上长期红，
根因是整套前端单测不在任何门禁里且缺依赖时无人报错——full 必须跑 vitest、
缺依赖必须非 0 退出并打印补救命令，不许静默跳过。
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "run_test_layers.py"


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


def test_layer_names_cover_the_documented_three_layers(layers):
    assert list(layers.LAYERS) == ["quick", "last", "full"]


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
