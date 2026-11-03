"""Ruff 接线自身的用例（#226）。

钉住三件事：
1. 语法错与未定义名一定拦得住——今天真实发生过"两条语句压成一行"，看 diff 看不出，
   只有 py_compile/import 才现形，烧掉并行会话两个 Turn；
2. 排除项真的生效（ARCHIVE 不拦、`.qoder` 不参与），否则门禁数字不可信；
3. 合并冒烟那一步的范围已经覆盖 `tests/`，不再只看 `backend/`。
   第 3 条在 #226 之前是放行的——这正是"判据票先复现现判据放行"的那类用例。
"""
from __future__ import annotations

import importlib.util
import re
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
PRE_COMMIT_SCRIPT = REPO_ROOT / "scripts" / "pre_commit_check.py"
SMOKE_SCRIPT = REPO_ROOT / "scripts" / "merge_smoke_check.py"
RUFF_CONFIG = REPO_ROOT / "ruff.toml"

CLEAN_MODULE = "TOTAL = 3\n\n\ndef add(left):\n    return left + TOTAL\n"
# 今天真实出现过的形状：两条语句挤在同一行，括号与缩进都正常，diff 里看不出来
SYNTAX_BROKEN = "def f():\n    a = 1        b = 2\n    return a\n"
UNDEFINED_NAME = "def g():\n    return missing_import + 1\n"
# 重复定义遮蔽：后一个 import 把前一个盖住，被盖的那个再也不会生效
REDEFINED = "import os\nimport os\n\nprint(os.sep)\n"


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _pre_commit():
    return _load(PRE_COMMIT_SCRIPT, "pre_commit_check_under_test")


def _smoke():
    return _load(SMOKE_SCRIPT, "merge_smoke_check_under_test")


def _run(files: dict[str, str]) -> tuple[bool, str]:
    module = _pre_commit()
    contents = {path: text.encode("utf-8") for path, text in files.items()}
    return module.run_ruff(contents, RUFF_CONFIG)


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


def test_archive_paths_are_excluded():
    """ARCHIVE 里的同名问题不拦：排除项必须穿过临时镜像继续生效。"""
    ok, detail = _run({"scripts/ARCHIVE/old_script.py": UNDEFINED_NAME})
    assert ok, detail


def test_qoder_worktree_copies_are_excluded():
    module = _pre_commit()
    ok, detail = module.run_ruff(
        {".qoder/worktrees/agent-x/backend/ghost.py": UNDEFINED_NAME.encode("utf-8")},
        RUFF_CONFIG,
    )
    assert ok, detail


def test_missing_config_still_checks(tmp_path):
    """合成小仓库没有 ruff.toml：既不能因缺配置报错，也不能因此放过未定义名。"""
    module = _pre_commit()
    missing = tmp_path / "ruff.toml"
    ok, detail = module.run_ruff({"backend/ok.py": CLEAN_MODULE.encode("utf-8")}, missing)
    assert ok, detail
    ok, detail = module.run_ruff({"backend/ghost.py": UNDEFINED_NAME.encode("utf-8")}, missing)
    assert not ok and "F821" in detail


def test_exclusion_lists_do_not_drift():
    """门禁传的名单与 ruff.toml 的排除项必须同源，否则裸跑和门禁两套口径。"""
    module = _pre_commit()
    config_text = RUFF_CONFIG.read_text(encoding="utf-8")
    line = next(row for row in config_text.splitlines() if row.startswith("extend-exclude"))
    listed = set(re.findall(r'"([^"]+)"', line))
    assert listed == set(module._RUFF_EXCLUDED_PARTS), (
        f"ruff.toml 排除项 {sorted(listed)} 与 pre_commit_check 名单 "
        f"{sorted(module._RUFF_EXCLUDED_PARTS)} 不一致")


def test_output_paths_stay_repository_relative():
    ok, detail = _run({"tests/bad_case.py": UNDEFINED_NAME})
    assert not ok
    assert "tests/bad_case.py" in detail.replace("\\", "/")
    assert tempfile.gettempdir() not in detail


def test_scope_skips_non_python_and_out_of_scope_files():
    module = _pre_commit()
    assert module._in_ruff_scope("backend/services/report_fill.py")
    assert module._in_ruff_scope("tests/unit/test_x.py")
    assert module._in_ruff_scope("scripts/pre_commit_check.py")
    assert not module._in_ruff_scope("frontend/src/App.vue")
    assert not module._in_ruff_scope("docs/INDEX.md")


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


def test_smoke_gate_passes_clean_checkout():
    smoke = _smoke()
    with tempfile.TemporaryDirectory() as tmp:
        dest = Path(tmp)
        for name in ("backend", "tests", "scripts"):
            (dest / name).mkdir()
            (dest / name / "ok_module.py").write_text(CLEAN_MODULE, encoding="utf-8")
            (dest / name / "legacy_bad.py").write_text(UNDEFINED_NAME, encoding="utf-8")
        # 本次只改了那个干净文件：另一个坏文件不在改动清单里，不该算到本分支头上
        assert smoke._ruff_gate(dest, [f"{name}/ok_module.py" for name in ("backend", "tests", "scripts")]) is None


def test_smoke_gate_ignores_python_outside_scopes():
    smoke = _smoke()
    with tempfile.TemporaryDirectory() as tmp:
        dest = Path(tmp)
        report = smoke._ruff_gate(dest, ["docs/notes.py", "frontend/vite.config.py"])
        assert report is None


def test_smoke_gate_still_skips_archive_even_when_touched():
    """分支真的改了归档脚本时也不拦：排除项由运行侧传入，不读被扫 ref 的配置（#227）。"""
    smoke = _smoke()
    with tempfile.TemporaryDirectory() as tmp:
        dest = Path(tmp)
        (dest / "scripts" / "ARCHIVE").mkdir(parents=True)
        (dest / "scripts" / "ARCHIVE" / "legacy.py").write_text(UNDEFINED_NAME, encoding="utf-8")
        assert smoke._ruff_gate(dest, ["scripts/ARCHIVE/legacy.py"]) is None


def test_exclusion_lists_do_not_drift_across_gates():
    """提交钩子、合并冒烟、ruff.toml 三处排除名单必须同源。"""
    pre_commit, smoke = _pre_commit(), _smoke()
    line = next(row for row in RUFF_CONFIG.read_text(encoding="utf-8").splitlines()
                if row.startswith("extend-exclude"))
    listed = set(re.findall(r'"([^"]+)"', line))
    assert set(pre_commit._RUFF_EXCLUDED_PARTS) == set(smoke._RUFF_EXCLUDED_PARTS) == listed
