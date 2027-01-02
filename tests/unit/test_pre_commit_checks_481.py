"""#481 写入提交前检查：受影响对象收集与局部核对口径单元测试。"""
from types import SimpleNamespace

import pytest

from errors import BusinessError
from rules import runtime_checks
from rules.runtime_checks import (
    PRE_COMMIT_RULE_ID,
    RUNTIME_CHECKS,
    check_pre_commit,
    validate_rules_runtime,
)
from commands.pre_commit_guard import run_pre_commit_checks
from services.pre_commit_checks import (
    TOUCHED_KEY,
    TRACKED_TABLES,
    _collect_source,
    _compare_amount,
    _effective_settlement,
    build_affected,
    clear_touched,
    has_affected_objects,
    note_flush,
    reset_touched,
)


def test_收集器只记录受管表并跨多次flush累加():
    assert "sale_orders" in TRACKED_TABLES
    assert "operation_logs" not in TRACKED_TABLES
    assert "audit_logs" not in TRACKED_TABLES

    session = SimpleNamespace(info={TOUCHED_KEY: {}}, new=[], dirty=[], deleted=[])
    order = SimpleNamespace(__tablename__="sale_orders", id=5)
    log = SimpleNamespace(__tablename__="operation_logs", id=9)
    unsaved = SimpleNamespace(__tablename__="inventory", id=None)
    session.new = [order, log, unsaved]
    note_flush(session)
    assert session.info[TOUCHED_KEY] == {
        "sale_orders": {"ids": {5}, "deleted": set()},
    }

    dirty_inventory = SimpleNamespace(__tablename__="inventory", id=3)
    session.new = []
    session.dirty = [dirty_inventory]
    note_flush(session)
    assert session.info[TOUCHED_KEY]["inventory"] == {
        "ids": {3}, "deleted": set(),
    }

    deleted_receipt = SimpleNamespace(__tablename__="receipts", id=7)
    session.dirty = []
    session.deleted = [deleted_receipt]
    note_flush(session)
    assert session.info[TOUCHED_KEY]["receipts"] == {
        "ids": {7}, "deleted": {7},
    }

    untouched = SimpleNamespace(info={}, new=[order], dirty=[], deleted=[])
    note_flush(untouched)
    assert untouched.info == {}


def test_未开启收集或无写入时不检查(db):
    assert run_pre_commit_checks(db) is None

    reset_touched(db)
    assert run_pre_commit_checks(db) is None

    clear_touched(db)
    assert db.info.get(TOUCHED_KEY) is None


def test_空范围不算有受影响对象():
    assert has_affected_objects({}) is False
    assert has_affected_objects({"account_id": 1}) is False
    assert has_affected_objects({"account_id": 1, "products": [2]}) is True


def test_来源类型映射到受影响对象():
    keys = (
        "sale_orders", "purchase_orders", "sale_returns", "purchase_returns",
        "receipts", "payments", "cash_flows", "invoices", "expenses",
        "fixed_assets", "bank_transactions", "opening_balances",
    )
    affected = {key: set() for key in keys}
    _collect_source(affected, "sale_order", 11)
    _collect_source(affected, "sale_order_reversal", 12)
    _collect_source(affected, "purchase_order_reversal", 13)
    _collect_source(affected, "receipt", 14)
    _collect_source(affected, "bank_entry", 15)
    _collect_source(affected, "unknown_kind", 99)
    _collect_source(affected, None, 100)
    assert affected["sale_orders"] == {11, 12}
    assert affected["purchase_orders"] == {13}
    assert affected["receipts"] == {14}
    assert affected["bank_transactions"] == {15}
    assert 99 not in affected["sale_orders"]


def test_无凭证时生效结算返回未找到而不是零(db):
    assert _effective_settlement(db, 1, "receipt", 1, "1122", "credit") is None


def test_金额比较_缺失不补零且零对零不算差异():
    violations = []
    _compare_amount(
        violations, actual=None, expected=0,
        category="c", object_type="t", object_id=1,
        label="测试", missing_label="未找到凭证",
    )
    assert violations == []

    _compare_amount(
        violations, actual=None, expected=100,
        category="c", object_type="t", object_id=2,
        label="测试", missing_label="未找到凭证",
    )
    assert len(violations) == 1
    assert violations[0].detail["actual"] is None
    assert violations[0].detail["expected"] == "100.00"

    violations.clear()
    _compare_amount(
        violations, actual=90, expected=100,
        category="c", object_type="t", object_id=3,
        label="测试", missing_label="未找到凭证",
    )
    assert len(violations) == 1
    assert "差 -10.00" in violations[0].message


def test_提交前检查入口复用规则校验结构且不扩充规则全集():
    assert PRE_COMMIT_RULE_ID not in RUNTIME_CHECKS
    assert len(RUNTIME_CHECKS) == 8
    assert validate_rules_runtime(None, PRE_COMMIT_RULE_ID, {"affected": None}) == []


def test_提交前检查自身异常按违规返回(db, monkeypatch):
    def _boom(db_session, affected, snapshot=None):
        raise RuntimeError("检查器故障")

    monkeypatch.setattr(
        "services.pre_commit_checks.collect_violations", _boom,
    )
    violations = check_pre_commit(
        db, {"affected": {"products": [1]}, "snapshot": {}})
    assert len(violations) == 1
    assert violations[0].rule_id == PRE_COMMIT_RULE_ID
    assert "提交前检查执行失败" in violations[0].message
    # Error-AP1：异常原文只进日志，不得出现在用户可见文案与修复提示里
    assert "检查器故障" not in violations[0].message
    assert "RuntimeError" not in violations[0].fix_hint
    assert "RuntimeError" not in violations[0].message


def test_缺少L4快照按违规返回(db):
    violations = check_pre_commit(db, {"affected": {"products": [1]}})
    assert len(violations) == 1
    assert violations[0].rule_id == PRE_COMMIT_RULE_ID
    assert "L4 快照" in violations[0].message


def test_拦截入口抛统一业务错误(db):
    affected = {"account_id": 1, "products": [1]}
    monkeypatch_violation = runtime_checks._make_violation(
        PRE_COMMIT_RULE_ID, "库存不一致", detail={"category": "inventory_quantity"},
    )
    original = runtime_checks.validate_rules_runtime
    runtime_checks.validate_rules_runtime = lambda *a, **k: [monkeypatch_violation]
    try:
        with pytest.raises(BusinessError) as exc:
            runtime_checks.enforce_pre_commit(db, affected)
    finally:
        runtime_checks.validate_rules_runtime = original
    error = exc.value
    assert error.code.value == "RULE_VIOLATION"
    assert error.data["stage"] == "pre_commit"
    assert error.data["affected_scope"] == affected
    assert error.data["violations"][0]["rule_id"] == PRE_COMMIT_RULE_ID
    assert "库存不一致" in error.data["details"]


def test_空touched构建范围不查询全账(db):
    affected = build_affected(db, {})
    assert affected["account_id"] is None
    assert has_affected_objects(affected) is False
    assert all(affected[key] == [] for key in (
        "sale_orders", "purchase_orders", "products", "receipts",
        "payments", "moves", "invoices",
    ))
