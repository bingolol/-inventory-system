"""界面测试合并门禁的正反用例：证据缺失、指纹失配、未覆盖全模块必须拦；
全模块证据与当前源码一致、以及未触及敏感路径时必须放行。"""
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import e2e_merge_gate as gate  # noqa: E402


@pytest.fixture
def source_tree(tmp_path):
    (tmp_path / "frontend" / "src").mkdir(parents=True)
    (tmp_path / "frontend" / "src" / "Products.vue").write_text("const form = {}", encoding="utf-8")
    (tmp_path / "backend" / "schemas").mkdir(parents=True)
    (tmp_path / "backend" / "schemas" / "product.py").write_text("class P: pass", encoding="utf-8")
    return tmp_path


@pytest.fixture(autouse=True)
def isolated_evidence(tmp_path, monkeypatch):
    monkeypatch.setattr(gate, "EVIDENCE", tmp_path / "evidence.json")
    return gate.EVIDENCE


def _write_evidence(path, root, modules=None, fingerprint=None):
    path.write_text(json.dumps({
        "fingerprint": fingerprint or gate.source_fingerprint(root),
        "modules": modules if modules is not None else list(gate.MODULES),
        "passed": True,
    }), encoding="utf-8")


def test_no_evidence_blocks(source_tree, isolated_evidence):
    ok, line = gate.check(source_tree, ["frontend/src/Products.vue"])
    assert ok is False
    assert "没有 e2e 通过证据" in line


def test_partial_modules_pass_and_are_reported(source_tree, isolated_evidence):
    """既有红用例不该把合并锁死；放行但照实列出覆盖范围。"""
    _write_evidence(isolated_evidence, source_tree, modules=["base", "intake"])
    ok, line = gate.check(source_tree, ["backend/schemas/product.py"])
    assert ok is True
    assert "2/8" in line and "base" in line


def test_empty_modules_blocks(source_tree, isolated_evidence):
    _write_evidence(isolated_evidence, source_tree, modules=[])
    ok, line = gate.check(source_tree, ["frontend/src/Products.vue"])
    assert ok is False
    assert "没有任何通过的模块" in line


def test_stale_fingerprint_blocks(source_tree, isolated_evidence):
    _write_evidence(isolated_evidence, source_tree)
    (source_tree / "frontend" / "src" / "Products.vue").write_text("const form = {changed: 1}", encoding="utf-8")
    ok, line = gate.check(source_tree, ["frontend/src/Products.vue"])
    assert ok is False
    assert "指纹" in line


def test_full_evidence_passes(source_tree, isolated_evidence):
    _write_evidence(isolated_evidence, source_tree)
    ok, line = gate.check(source_tree, ["frontend/src/Products.vue"])
    assert ok is True
    assert "8/8" in line


def test_non_sensitive_change_skips(source_tree, isolated_evidence):
    ok, line = gate.check(source_tree, ["docs/README.md"])
    assert ok is True
    assert "跳过" in line


def test_record_accumulates_modules(source_tree, isolated_evidence):
    gate.record(source_tree, list(gate.MODULES[:4]))
    gate.record(source_tree, list(gate.MODULES[4:]))
    assert json.loads(isolated_evidence.read_text(encoding="utf-8"))["modules"] == sorted(gate.MODULES)


def test_line_endings_do_not_change_fingerprint(source_tree):
    """同一份源码落成 CRLF 或 LF，指纹必须相同。

    core.autocrlf=true 的机器 checkout 出 CRLF、`git archive` 导出 LF：--record 与
    合并冒烟算的若是两个指纹，门禁就永远失配（#274 合并后在主目录复现）。
    """
    target = source_tree / "frontend" / "src" / "Products.vue"
    target.write_bytes(b"const form = {}\n")
    lf = gate.source_fingerprint(source_tree)
    target.write_bytes(b"const form = {}\r\n")
    assert gate.source_fingerprint(source_tree) == lf


def test_ignored_run_artifacts_do_not_change_fingerprint(source_tree):
    """界面测试落下的登录态/截图/报告被 .gitignore 忽略，不得扰动指纹。"""
    before = gate.source_fingerprint(source_tree)
    for rel in ("frontend/tests/e2e/.auth/state.json",
                "frontend/tests/e2e/test-results/失败.png",
                "frontend/tests/e2e/playwright-report/index.html"):
        target = source_tree / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("artifact", encoding="utf-8")
    assert gate.source_fingerprint(source_tree) == before


def test_new_source_file_still_changes_fingerprint(source_tree):
    """排除产物不等于放宽口径：新增源码文件仍必须改变指纹。"""
    before = gate.source_fingerprint(source_tree)
    (source_tree / "frontend" / "src" / "Orders.vue").write_text("const orders = 1", encoding="utf-8")
    assert gate.source_fingerprint(source_tree) != before
