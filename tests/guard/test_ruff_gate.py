"""Ruff 门禁接线自身的用例（#226 接线，#227 收窄与共用实现）。

钉住五件事：
1. 语法错与未定义名一定拦得住——真实发生过"两条语句压成一行"，看 diff 看不出，
   只有 py_compile/import 才现形，烧掉并行会话两个 Turn；
2. 只扫本次改动的文件：checkout 里躺着与本次无关的坏文件时不得报红
   （#227 第一版红在这里——ruff 一旦带上 --extend-exclude 就忽略显式文件清单改扫项目根，
   临时镜像才是把两种口径掰回一致的那一层）；
3. 排除项真的生效（ARCHIVE 不拦、`.qoder` 副本不参与），否则门禁数字不可信；
4. 提交钩子与合并冒烟用同一份实现，不允许两套口径；
5. 未使用导入（F401）拦得住，且显式声明过的副作用导入放行——基线 0 靠这两条一起守住。
"""
from __future__ import annotations

import importlib.util
import re
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = REPO_ROOT / "scripts"
PRE_COMMIT_SCRIPT = SCRIPTS / "pre_commit_check.py"
SMOKE_SCRIPT = SCRIPTS / "merge_smoke_check.py"
GATE_SCRIPT = SCRIPTS / "ruff_gate.py"
RUFF_CONFIG = REPO_ROOT / "ruff.toml"

CLEAN_MODULE = "TOTAL = 3\n\n\ndef add(left):\n    return left + TOTAL\n"
# 真实出现过的形状：两条语句挤在同一行，括号与缩进都正常，diff 里看不出来
SYNTAX_BROKEN = "def f():\n    a = 1        b = 2\n    return a\n"
UNDEFINED_NAME = "def g():\n    return missing_import + 1\n"
# 重复定义遮蔽：后一个 import 把前一个盖住，被盖的那个再也不会生效
REDEFINED = "import os\nimport os\n\nprint(os.sep)\n"
# 未使用导入：写了 import 却没人用（F401 基线 0 拦的就是这个）
UNUSED_IMPORT = "import json\n\n\nVALUE = 1\n"
# 导入即注册的副作用导入：显式标 noqa 才放行，靠的是声明而不是门禁开口子
SIDE_EFFECT_IMPORT = "import models  # noqa: F401  导入即向 Base.metadata 注册表定义\n"

# 未使用导入：写了 import 却没人用（F401 基线 0 拦的就是这个）
UNUSED_IMPORT = "import json\n\n\nVALUE = 1\n"
# 导入即注册的副作用导入：显式标 noqa 才放行，靠的是声明而不是门禁开口子
SIDE_EFFECT_IMPORT = "import models  # noqa: F401  导入即向 Base.metadata 注册表定义\n"



def _load(path: Path, name: str):
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _gate():
    return _load(GATE_SCRIPT, "ruff_gate_under_test")


def _pre_commit():
    return _load(PRE_COMMIT_SCRIPT, "pre_commit_check_under_test")


def _smoke():
    return _load(SMOKE_SCRIPT, "merge_smoke_check_under_test")


def _run(files: dict[str, str]) -> tuple[bool, str]:
    contents = {path: text.encode("utf-8") for path, text in files.items()}
    return _gate().run_ruff(contents, RUFF_CONFIG)


def test_clean_file_passes():
    ok, detail = _run({"backend/clean_module.py": CLEAN_MODULE})
    assert ok, detail


def test_syntax_error_is_caught():
    """今天那类坏文件的复刻：不跑 pytest、不 import，提交前就该红。"""
    ok, detail = _run({"backend/engine_bank_reconcile.py": SYNTAX_BROKEN})
    assert not ok
    assert "invalid-syntax" in detail


def test_undefined_name_is_caught():
    ok, detail = _run({"backend/commands/ghost.py": UNDEFINED_NAME})
    assert not ok
    assert "F821" in detail
    assert "missing_import" in detail


def test_redefined_import_is_caught_in_backend():
    ok, detail = _run({"backend/redefined_here.py": REDEFINED})
    assert not ok
    assert "F811" in detail


def test_unused_import_is_caught():
    """F401 基线 0：改动文件里冒出未使用导入就要红。"""
    ok, detail = _run({"backend/services/leftover.py": UNUSED_IMPORT})
    assert not ok, detail
    assert "F401" in detail
    assert "json" in detail


def test_noqa_side_effect_import_passes():
    """导入即注册的副作用导入是显式声明，不进红：noqa 是唯一开口，写原因由审查轴管。"""
    ok, detail = _run({"backend/services/registered.py": SIDE_EFFECT_IMPORT})
    assert ok, detail


def test_selected_rules_do_not_drift():
    """门禁选型与 ruff.toml 同源；语法错不进 select（ruff 的 invalid-syntax 与选型无关）。"""
    gate = _gate()
    configured = next(row for row in RUFF_CONFIG.read_text(encoding="utf-8").splitlines()
                      if row.startswith("select"))
    listed = set(re.findall(r'"([^"]+)"', configured))
    assert listed - {"E9"} == set(gate.RUFF_SELECT.split(",")), (
        f"ruff.toml select {sorted(listed)} 与 ruff_gate 选型 "
        f"{gate.RUFF_SELECT} 不一致")
    assert "F401" in listed


def test_unused_import_is_caught():
    """F401 基线 0：改动文件里冒出未使用导入就要红。"""
    ok, detail = _run({"backend/services/leftover.py": UNUSED_IMPORT})
    assert not ok, detail
    assert "F401" in detail
    assert "json" in detail


def test_noqa_side_effect_import_passes():
    """导入即注册的副作用导入是显式声明，不进红：noqa 是唯一开口，写原因由审查轴管。"""
    ok, detail = _run({"backend/services/registered.py": SIDE_EFFECT_IMPORT})
    assert ok, detail


def test_selected_rules_do_not_drift():
    """门禁选型与 ruff.toml 同源；语法错不进 select（ruff 的 invalid-syntax 与选型无关）。"""
    gate = _gate()
    configured = next(row for row in RUFF_CONFIG.read_text(encoding="utf-8").splitlines()
                      if row.startswith("select"))
    listed = set(re.findall(r'"([^"]+)"', configured))
    assert listed - {"E9"} == set(gate.RUFF_SELECT.split(",")), (
        f"ruff.toml select {sorted(listed)} 与 ruff_gate 选型 "
        f"{gate.RUFF_SELECT} 不一致")
    assert "F401" in listed


def test_archive_paths_are_excluded():
    """ARCHIVE 里的同名问题不拦：排除项必须穿过临时镜像继续生效。"""
    ok, detail = _run({"scripts/ARCHIVE/old_script.py": UNDEFINED_NAME})
    assert ok, detail


def test_qoder_worktree_copies_are_excluded():
    ok, detail = _run({".qoder/worktrees/agent-x/backend/ghost.py": UNDEFINED_NAME})
    assert ok, detail


def test_output_paths_stay_repository_relative():
    ok, detail = _run({"tests/bad_case.py": UNDEFINED_NAME})
    assert not ok
    assert "tests/bad_case.py" in detail.replace("\\", "/")
    assert tempfile.gettempdir() not in detail


def test_scope_skips_non_python_and_out_of_scope_files():
    gate = _gate()
    assert gate.in_ruff_scope("backend/services/report_fill.py")
    assert gate.in_ruff_scope("tests/unit/test_x.py")
    assert gate.in_ruff_scope("scripts/pre_commit_check.py")
    assert not gate.in_ruff_scope("frontend/src/App.vue")
    assert not gate.in_ruff_scope("docs/INDEX.md")


def test_missing_config_still_checks(tmp_path):
    """合成小仓库没有 ruff.toml：既不能因缺配置报错，也不能因此放过未定义名。"""
    gate = _gate()
    missing = tmp_path / "ruff.toml"
    ok, detail = gate.run_ruff({"backend/ok.py": CLEAN_MODULE.encode("utf-8")}, missing)
    assert ok, detail
    ok, detail = gate.run_ruff({"backend/ghost.py": UNDEFINED_NAME.encode("utf-8")}, missing)
    assert not ok and "F821" in detail


def test_two_gates_share_one_implementation():
    """提交钩子与合并冒烟必须用同一份实现，否则又是两套判据来源。

    不比函数对象身份：importlib 按文件加载会造出不同的模块实例，
    比"来自哪个文件"才是真的同源。
    """
    pre_commit, smoke = _pre_commit(), _smoke()
    expected = str(GATE_SCRIPT.resolve())
    assert Path(pre_commit.run_ruff.__globals__["__file__"]).resolve() == Path(expected)
    assert Path(smoke.run_ruff.__globals__["__file__"]).resolve() == Path(expected)


def test_exclusion_lists_do_not_drift():
    """共用实现的名单与 ruff.toml 同源，且调用方不许再养第二份名单。"""
    gate = _gate()
    line = next(row for row in RUFF_CONFIG.read_text(encoding="utf-8").splitlines()
                if row.startswith("extend-exclude"))
    listed = set(re.findall(r'"([^"]+)"', line))
    assert listed == set(gate.RUFF_EXCLUDED_PARTS), (
        f"ruff.toml 排除项 {sorted(listed)} 与 ruff_gate 名单 "
        f"{sorted(gate.RUFF_EXCLUDED_PARTS)} 不一致")
    assert not hasattr(_pre_commit(), "_RUFF_EXCLUDED_PARTS")
    assert not hasattr(_smoke(), "_RUFF_EXCLUDED_PARTS")


def test_check_ruff_reports_only_changed_python():
    """check_ruff 读的是待提交内容：改动里没有 .py 就不该惊动 ruff。"""
    module = _pre_commit()
    ok, detail = module.check_ruff(["docs/INDEX.md"], staged=False)
    assert ok and detail == ""


def test_smoke_gate_covers_tests_directory():
    """冒烟那一步此前只扫 backend/，tests/ 里的坏文件是放行的（#226 纠错项）。"""
    smoke = _smoke()
    with tempfile.TemporaryDirectory() as tmp:
        dest = Path(tmp)
        (dest / "tests").mkdir()
        (dest / "tests" / "broken.py").write_text(UNDEFINED_NAME, encoding="utf-8")
        report = smoke._ruff_gate(dest, ["tests/broken.py"])
        assert report is not None and "F821" in report


def test_smoke_gate_does_not_scan_untouched_files():
    """#227 正靶：checkout 里躺着与本次改动无关的坏文件时不得报红。

    第一版把 --extend-exclude 与真实路径混在一条命令里，ruff 直接改扫整个项目根，
    于是与本次无关的存量债务被算到每条早于债务修复的分支头上。
    """
    smoke = _smoke()
    with tempfile.TemporaryDirectory() as tmp:
        dest = Path(tmp)
        (dest / "backend").mkdir()
        (dest / "tests").mkdir()
        (dest / "scripts" / "ARCHIVE").mkdir(parents=True)
        (dest / "scripts" / "ARCHIVE" / "legacy.py").write_text(UNDEFINED_NAME, encoding="utf-8")
        (dest / "tests" / "pre_existing_bad.py").write_text(SYNTAX_BROKEN, encoding="utf-8")
        (dest / "backend" / "touched_ok.py").write_text(CLEAN_MODULE, encoding="utf-8")
        assert smoke._ruff_gate(dest, ["backend/touched_ok.py"]) is None


def test_smoke_gate_passes_clean_checkout():
    smoke = _smoke()
    with tempfile.TemporaryDirectory() as tmp:
        dest = Path(tmp)
        paths = []
        for name in ("backend", "tests", "scripts"):
            (dest / name).mkdir()
            (dest / name / "ok_module.py").write_text(CLEAN_MODULE, encoding="utf-8")
            paths.append(f"{name}/ok_module.py")
        assert smoke._ruff_gate(dest, paths) is None


def test_smoke_gate_ignores_python_outside_scopes():
    smoke = _smoke()
    with tempfile.TemporaryDirectory() as tmp:
        dest = Path(tmp)
        assert smoke._ruff_gate(dest, ["docs/notes.py", "frontend/vite.config.py"]) is None


def test_smoke_gate_still_skips_archive_even_when_touched():
    """分支真的改了归档脚本时也不拦：排除项由运行侧传入，不读被扫 ref 的配置。"""
    smoke = _smoke()
    with tempfile.TemporaryDirectory() as tmp:
        dest = Path(tmp)
        (dest / "scripts" / "ARCHIVE").mkdir(parents=True)
        (dest / "scripts" / "ARCHIVE" / "legacy.py").write_text(UNDEFINED_NAME, encoding="utf-8")
        assert smoke._ruff_gate(dest, ["scripts/ARCHIVE/legacy.py"]) is None
