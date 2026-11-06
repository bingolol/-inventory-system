"""受影响选靶的映射规则钉住（样例树，不枚举真实仓库——扫描型用例的环境差异坑见纪律 11）。

回归点：`from routers import export` 形态不展开别名时，routers 层在依赖图里
全部漏映射（原型实测：routers/export.py 影响集 0 命中，修展开后 36 个文件）。
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
SPEC = importlib.util.spec_from_file_location(
    "affected_selection_under_test", SCRIPTS / "affected_selection.py")
asel = importlib.util.module_from_spec(SPEC)
sys.modules["affected_selection_under_test"] = asel  # dataclass 延迟注解要求已注册
SPEC.loader.exec_module(asel)

SAMPLES = {
    "backend/b.py": "thing = 1\n",
    "backend/a.py": "from b import thing\n\ndef use():\n    return thing\n",
    "backend/c.py": "OTHER = 2\n",
    "backend/pref.py": "from backend.b import thing\n",
    "backend/pkg/__init__.py": "",
    "backend/pkg/mod.py": "X = 1\n",
    "backend/user.py": "from pkg import mod\n\ndef run():\n    return mod.X\n",
    "tests/conftest.py": "import pytest\n",
    "tests/test_a.py": "from a import use\n\ndef test_a():\n    assert use() == 1\n",
    "tests/test_c.py": "from c import OTHER\n\ndef test_c():\n    assert OTHER == 2\n",
    "tests/test_c2.py": "import c\n\ndef test_c2():\n    assert c.OTHER == 2\n",
    "tests/helpers.py": "def h():\n    return 1\n",
    "tests/test_h.py": "from tests.helpers import h\n\ndef test_h():\n    assert h() == 1\n",
}


def _graph(tmp_path: Path):
    for rel, text in SAMPLES.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return asel.build_graph(str(tmp_path))


def test_from_import_of_concrete_module_expands_alias(tmp_path):
    """`from pkg import mod` 必须把 mod 解析成独立模块——漏展开则 routers 层全盲。"""
    graph = _graph(tmp_path)
    impact = asel.compute_impact(graph, ["backend/pkg/mod.py"])

    assert "backend/user.py" in impact.affected_modules, impact.affected_modules
    assert "backend/pkg/mod.py" in impact.affected_modules


def test_prefixed_import_form_is_mapped(tmp_path):
    """`from backend.b import thing`（带根前缀形态）也要认。"""
    graph = _graph(tmp_path)
    impact = asel.compute_impact(graph, ["backend/b.py"])

    assert "backend/pref.py" in impact.affected_modules, impact.affected_modules


def test_changed_module_selects_direct_and_indirect_importers(tmp_path):
    """改 b → 直接依赖者 a 与间接（a 的测试）都命中；无关的 c 系不命中。"""
    graph = _graph(tmp_path)
    impact = asel.compute_impact(graph, ["backend/b.py"])

    assert impact.test_files == ["tests/test_a.py"], impact.test_files
    assert not impact.is_ground


def test_independent_module_selects_all_its_import_forms(tmp_path):
    graph = _graph(tmp_path)
    impact = asel.compute_impact(graph, ["backend/c.py"])

    assert impact.test_files == ["tests/test_c.py", "tests/test_c2.py"], impact.test_files


def test_change_without_test_coverage_reports_empty_selection(tmp_path):
    """mod/user 无任何测试 import：命中 0 是对的结果，调用方据此提示跑 quick 兜底。"""
    graph = _graph(tmp_path)
    impact = asel.compute_impact(graph, ["backend/pkg/mod.py"])

    assert impact.test_files == []
    assert "backend/user.py" in impact.affected_modules
    assert not impact.is_ground


def test_changed_test_helper_selects_importing_tests(tmp_path):
    """改 tests 共享工装 → 命中所有 import 它的测试。"""
    graph = _graph(tmp_path)
    impact = asel.compute_impact(graph, ["tests/helpers.py"])

    assert impact.test_files == ["tests/test_h.py"], impact.test_files


def test_changed_test_file_runs_itself(tmp_path):
    graph = _graph(tmp_path)
    impact = asel.compute_impact(graph, ["tests/test_a.py"])

    assert impact.test_files == ["tests/test_a.py"]


def test_conftest_change_is_ground(tmp_path):
    graph = _graph(tmp_path)
    impact = asel.compute_impact(graph, ["tests/conftest.py"])

    assert impact.is_ground
    assert "conftest" in impact.ground_reason


def test_shared_dependency_does_not_amplify_through_closure(tmp_path):
    """口径钉住：conftest 依赖只在「改动模块本身就是共享地基」时触发全量。

    conftest 依赖 b；改 a（闭包含 b）不得因撞上 shared 而放大成全量——
    否则业务模块经依赖链几乎都能到 main，affected 层对业务改动整体失效。
    间接行为变化由收口 quick 兜底。
    """
    root = tmp_path / "amplify"
    for rel, text in SAMPLES.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    (root / "tests" / "conftest.py").write_text("from b import thing\n", encoding="utf-8")

    graph = asel.build_graph(str(root))
    assert "backend/b.py" in graph.shared  # 前置：b 确实是共享依赖

    impact = asel.compute_impact(graph, ["backend/a.py"])
    assert not impact.is_ground, impact.ground_reason
    assert impact.test_files == ["tests/test_a.py"], impact.test_files

    direct = asel.compute_impact(graph, ["backend/b.py"])
    assert direct.is_ground  # 改共享地基本身才全量


def test_ground_threshold_is_exported_and_half(tmp_path):
    """阈值契约：命中过半（>50%）判地基。样例树只留 test_a 一个测试文件，
    改 b 命中 1/1（100%）必须触发地基转 quick。"""
    assert asel.GROUND_HIT_RATIO == 0.5
    small = tmp_path / "g"
    for rel, text in SAMPLES.items():
        if rel.startswith(("tests/test_c", "tests/test_h")):
            continue  # 只留 a 系两个测试 → 改 b 命中 2/3
        path = small / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    graph = asel.build_graph(str(small))
    impact = asel.compute_impact(graph, ["backend/b.py"])

    assert impact.is_ground, impact.test_files
    assert "转跑 quick" in impact.ground_reason or "地基" in impact.ground_reason
