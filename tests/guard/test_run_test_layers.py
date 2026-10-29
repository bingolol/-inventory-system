"""分层入口脚本的参数解析（quick / last / full 与 pytest 透传）。

回归点：文档示例 `quick -k tax` 曾因脚本用 argparse.parse_args 直接报
unrecognized arguments，导致分层透传从来没真正生效过。
"""
from __future__ import annotations

import importlib.util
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
