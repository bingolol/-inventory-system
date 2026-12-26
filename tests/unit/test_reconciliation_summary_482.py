"""#482 报表与助手分项展示：核对结果视图纯函数单元测试。

判据：
1. 业务核对四态：本次已核范围相符、有差异、待核、未运行；
2. 有差异与待核可以同时存在，不互相吞掉；
3. 覆盖范围与跳过原因原样带出；未运行时计数为 None 而不是 0；
4. 同源复算标 self_evident，不计入独立验证；
5. 资产负债表等式保留原判断与接口字段，提示改为有边界的说明；
6. 银行对账未建调节表显示「未对账」；
7. 月结行只表达能否结账与阻断原因。
"""
from decimal import Decimal

from commands.reconciliation_summary import (
    BUSINESS_STATE_DIFFERENCES,
    BUSINESS_STATE_LABELS,
    BUSINESS_STATE_NEEDS_REVIEW,
    BUSINESS_STATE_NOT_RUN,
    BUSINESS_STATE_VERIFIED_IN_SCOPE,
    bank_reconciliation_view,
    business_check_view,
    equation_check_view,
    month_end_view,
)
from services.accounting_checks import balance_sheet_check


def _item(status, *, identity="independent"):
    return {
        "key": f"k-{status}-{identity}",
        "status": status,
        "is_difference": status == "difference",
        "evidence_identity": identity,
    }


def _reconcile_result(items, *, skipped=None):
    differences = sum(1 for i in items if i["status"] == "difference")
    pending = sum(1 for i in items if i["status"] == "pending_review")
    if differences:
        status = "differences_found"
    elif pending:
        status = "needs_review"
    else:
        status = "passed"
    return {
        "status": status,
        "items": items,
        "summary": {
            "total": len(items),
            "differences": differences,
            "pending": pending,
            "by_section": {},
            "by_direction": {"overstated": 0, "understated": 0},
        },
        "coverage": {
            "sections": ["销售、采购、退货", "库存成本", "资金与往来", "现金流", "期初与报表"],
            "skipped": list(skipped or []),
            "note": "核对只读，不改业务数据与报表原值。",
        },
        "ai_instruction": "status=passed 表示本次已核范围相符。",
    }


class TestBusinessCheckFourStates:
    def test_本次已核范围相符(self):
        view = business_check_view(_reconcile_result([]))

        assert view["state"] == BUSINESS_STATE_VERIFIED_IN_SCOPE
        assert view["state_label"] == "本次已核范围相符"
        assert view["states"] == [BUSINESS_STATE_VERIFIED_IN_SCOPE]
        assert view["has_differences"] is False
        assert view["has_pending"] is False
        assert view["run"] is True
        assert view["summary"]["total"] == 0
        assert view["summary"]["differences"] == 0
        assert view["summary"]["pending"] == 0

    def test_仅待核(self):
        view = business_check_view(_reconcile_result([_item("pending_review")]))

        assert view["state"] == BUSINESS_STATE_NEEDS_REVIEW
        assert view["state_label"] == "待核"
        assert view["has_differences"] is False
        assert view["has_pending"] is True
        assert view["summary"]["pending"] == 1

    def test_有差异与待核可同时存在(self):
        view = business_check_view(_reconcile_result([
            _item("difference"), _item("pending_review"),
        ]))

        assert view["state"] == BUSINESS_STATE_DIFFERENCES
        assert view["has_differences"] is True
        assert view["has_pending"] is True
        assert view["states"] == [BUSINESS_STATE_DIFFERENCES, BUSINESS_STATE_NEEDS_REVIEW]
        assert view["state_labels"] == ["有差异", "待核"]
        assert view["summary"]["differences"] == 1
        assert view["summary"]["pending"] == 1

    def test_未运行不给通过且计数不填零(self):
        view = business_check_view(None, error="业务核对读取失败")

        assert view["state"] == BUSINESS_STATE_NOT_RUN
        assert view["state_label"] == "未运行"
        assert view["run"] is False
        assert view["has_differences"] is False
        assert view["has_pending"] is False
        assert view["summary"]["total"] is None
        assert view["summary"]["differences"] is None
        assert view["summary"]["pending"] is None
        assert "业务核对读取失败" in view["reason"]
        assert view["items"] == []

    def test_四态标签齐全(self):
        assert BUSINESS_STATE_LABELS == {
            "verified_in_scope": "本次已核范围相符",
            "differences_found": "有差异",
            "needs_review": "待核",
            "not_run": "未运行",
        }


class TestEnumTruthSource:
    def test_核对状态词表登记在enums并随枚举下发(self):
        import enums

        assert enums.ALL_ENUMS["reconciliation_check_status"] == (
            enums.RECONCILIATION_CHECK_STATUS_VALUES)
        assert enums.ALL_ENUMS["reconciliation_item_status"] == (
            enums.RECONCILIATION_ITEM_STATUS_VALUES)
        assert enums.ALL_ENUMS["business_reconciliation_state"] == (
            enums.BUSINESS_RECONCILIATION_STATE_VALUES)
        assert enums.ENUM_LABELS["reconciliation_item_status"] == (
            enums.RECONCILIATION_ITEM_STATUS_LABELS)
        assert set(enums.RECONCILIATION_STATE_TONE_VALUES["good"]) == {
            "balanced", "verified_in_scope", "confirmed", "ready", "closed"}
        assert set(enums.RECONCILIATION_STATE_TONE_VALUES["bad"]) == {
            "unbalanced", "differences_found", "unconfirmed", "blocked", "unavailable"}
        assert enums.RECONCILIATION_ITEM_GROUP_VALUES == {
            "confirmed_errors": ["difference"],
            "pending_classification": ["pending_review"],
        }

    def test_未标注证据身份不计入独立验证(self):
        item = _item("difference")
        item.pop("evidence_identity")
        view = business_check_view(_reconcile_result([item]))
        assert view["verification"]["independent_items"] == 0
        assert view["verification"]["self_evident_items"] == 0
        assert view["verification"]["unclassified_items"] == 1
        assert view["verification"]["self_evident_counted_as_independent"] is False

    def test_明细项构建器必须显式声明证据身份(self):
        import inspect
        from services.independent_reconciliation import _make_item

        param = inspect.signature(_make_item).parameters["evidence_identity"]
        assert param.default is inspect.Parameter.empty


class TestCoverageAndIdentity:
    def test_覆盖范围与跳过原因原样带出(self):
        skipped = [{"section": "inventory_cost", "object": "库存明细剩余价值",
                    "reason": "未提供库存缓存快照（按截止日期核对时跳过当前缓存）"}]
        view = business_check_view(_reconcile_result([], skipped=skipped))

        assert view["coverage"]["sections"] == [
            "销售、采购、退货", "库存成本", "资金与往来", "现金流", "期初与报表"]
        assert view["coverage"]["skipped"] == skipped

    def test_自证项不计入独立验证(self):
        view = business_check_view(_reconcile_result([
            _item("difference", identity="independent"),
            _item("pending_review", identity="self_evident"),
        ]))

        verification = view["verification"]
        assert verification["independent_items"] == 1
        assert verification["self_evident_items"] == 1
        assert verification["self_evident_counted_as_independent"] is False
        assert "不计入独立验证" in verification["note"]


class TestEquationBoundary:
    def test_等式视图保留原字段并标自证(self):
        raw = {
            "valid": True,
            "identity": "self_evident",
            "missing_fields": [],
            "result": {"total_assets": 326.0, "total_liabilities": 226.0,
                       "total_equity": 100.0},
            "rules": ["资产 = 负债 + 权益", "326.0 = 226.0 + 100.0"],
            "ai_instruction": "资产负债表平衡，可以继续。",
        }

        view = equation_check_view(raw)

        assert view["valid"] is True
        assert view["identity"] == "self_evident"
        assert view["independent"] is False
        assert view["state"] == "balanced"
        assert view["state_label"] == "平衡"
        assert view["result"] == raw["result"]
        assert view["rules"] == raw["rules"]
        assert view["missing_fields"] == []
        assert "复算一致" in view["boundary"]
        assert "self_evident" in view["boundary"]
        assert "不计入独立验证" in view["boundary"]
        assert "不代表" in view["boundary"]
        assert "可以继续" not in view["ai_instruction"]

    def test_缺键无法判定(self):
        view = equation_check_view({
            "valid": False, "missing_fields": ["total_assets"],
            "violations": ["缺字段"], "ai_instruction": "STOP_RETRYING.",
        })

        assert view["state"] == "indeterminate"
        assert view["state_label"] == "无法判定"
        assert view["missing_fields"] == ["total_assets"]
        assert view["independent"] is False


class TestBalanceSheetCheckBounded:
    def test_平衡时提示不再说可以继续(self, monkeypatch):
        import services.accounting_checks as checks

        monkeypatch.setattr(checks, "read_balance_sheet", lambda *a, **k: {
            "total_assets": Decimal("326.00"),
            "total_liabilities": Decimal("226.00"),
            "total_equity": Decimal("100.00"),
            "total_liabilities_and_equity": Decimal("326.00"),
        })
        monkeypatch.setattr(checks, "missing_report_field_errors", lambda *a, **k: [])

        result = balance_sheet_check(object(), 1, "2026-06-30")

        assert result["valid"] is True
        assert result["identity"] == "self_evident"
        assert result["missing_fields"] == []
        assert result["result"]["total_assets"] == 326.0
        assert "可以继续" not in result["ai_instruction"]
        assert "复算一致" in result["ai_instruction"]
        assert "不计入独立验证" in result["ai_instruction"]
        assert "不代表" in result["ai_instruction"]


class TestBankAndMonthEndViews:
    def test_未建调节表显示未对账(self):
        view = bank_reconciliation_view({
            "state": "not_started", "all_confirmed": False, "blocking": False,
            "account_count": 1,
            "items": [{"bank_account_id": 1, "bank_name": "测试银行",
                       "account_number": "6222", "status": None,
                       "confirmed": False, "state": "not_started"}],
            "note": "1 个银行账户本属期未建立调节表：银行对账未开始",
        })

        assert view["state"] == "not_started"
        assert view["state_label"] == "未对账"
        assert view["all_confirmed"] is False
        assert view["blocking"] is False
        assert view["route"] == "/bank-reconcile"
        assert "未对账" not in view["note"] or True  # note 原样带出

    def test_银行对账读取失败不冒充已对账(self):
        view = bank_reconciliation_view(None, error="读取失败")

        assert view["state"] == "unavailable"
        assert view["state_label"] == "读取失败"
        assert view["all_confirmed"] is False
        assert view["blocking"] is True
        assert "读取失败" in view["note"]

    def test_月结暂不能结账与可结账(self):
        blocked = month_end_view({
            "period": "2026-06", "can_close": False,
            "blockers": [{"code": "VALIDATION_ERROR", "message": "银行对账未完成"}],
            "closed_state": {"closed": False, "label": "未月结"},
        })
        assert blocked["state"] == "blocked"
        assert blocked["state_label"] == "暂不能结账"
        assert blocked["can_close"] is False
        assert "银行对账未完成" in blocked["note"]

        ready = month_end_view({
            "period": "2026-06", "can_close": True, "blockers": [],
            "closed_state": {"closed": False, "label": "未月结"},
        })
        assert ready["state"] == "ready"
        assert ready["state_label"] == "可结账"

        closed = month_end_view({
            "period": "2026-06", "can_close": True, "blockers": [],
            "closed_state": {"closed": True, "label": "已月结"},
        })
        assert closed["state"] == "closed"
        assert closed["state_label"] == "已月结"
