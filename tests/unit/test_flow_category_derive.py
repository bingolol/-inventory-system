"""现金流分类派生唯一入口测试（#216）

- enums.derive_flow_category：业务事实类型 → 分类映射全表；未知事实显式报错
- 付款单来源 / 手动流水对方科目 → 业务事实类型的归集辅助
- 付款路径（固定资产购置）与手动流水（借款/资产科目）的端到端落库证据
- AST 守卫：backend/ 禁止 flow_category 分类字面量（G-40 形状的过渡守卫，
  正式扩判据留主会话协调）
"""
import ast
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from commands.base import dispatch
from commands.finance_commands import CreateCashFlowTransaction
from engine_bank import BankEngine
from errors import BusinessError, ErrorCode
from enums import (
    FlowBusinessKind,
    FlowCategory,
    derive_flow_category,
    flow_business_kind_for_counter_account,
    flow_business_kind_for_payment,
)
from operation_result import EntityType

BACKEND_DIR = Path(__file__).resolve().parents[2] / "backend"


class TestDeriveFlowCategory:
    def test_full_mapping_table(self):
        """业务事实类型 → 分类映射全表（#216 拍定口径）"""
        assert derive_flow_category(FlowBusinessKind.PAYMENT_RECEIPT) == FlowCategory.OPERATING
        assert derive_flow_category(FlowBusinessKind.PROJECT_COST) == FlowCategory.OPERATING
        assert derive_flow_category(FlowBusinessKind.BANK_FEE_INTEREST) == FlowCategory.OPERATING
        assert derive_flow_category(FlowBusinessKind.FIXED_ASSET_INTANGIBLE) == FlowCategory.INVESTING
        assert derive_flow_category(FlowBusinessKind.BORROWING) == FlowCategory.FINANCING
        assert derive_flow_category(FlowBusinessKind.PERSONAL_ADVANCE_REPAYMENT) == FlowCategory.FINANCING

    def test_unknown_kind_raises_truth_source_missing(self):
        with pytest.raises(BusinessError) as exc:
            derive_flow_category("mystery")
        assert exc.value.code == ErrorCode.TRUTH_SOURCE_FIELD_MISSING


class TestFlowBusinessKindForPayment:
    def test_fixed_asset_payment_is_investing(self):
        """固定资产购置付款 → 投资类（#216 AC：investing 证据链第一环）"""
        assert flow_business_kind_for_payment(EntityType.FIXED_ASSET.value) \
            == FlowBusinessKind.FIXED_ASSET_INTANGIBLE

    def test_intangible_asset_payment_is_investing(self):
        assert flow_business_kind_for_payment("intangible_asset") \
            == FlowBusinessKind.FIXED_ASSET_INTANGIBLE

    def test_plain_payments_are_operating(self):
        for source in ("purchase_order", EntityType.EXPENSE.value, None):
            assert flow_business_kind_for_payment(source) == FlowBusinessKind.PAYMENT_RECEIPT


class TestFlowBusinessKindForCounterAccount:
    def test_loan_accounts_are_financing(self):
        """借款科目 → 筹资（手动流水路径 financing 证据链第一环）"""
        assert flow_business_kind_for_counter_account("2001") == FlowBusinessKind.BORROWING
        assert flow_business_kind_for_counter_account("2501") == FlowBusinessKind.BORROWING

    def test_asset_accounts_are_investing(self):
        assert flow_business_kind_for_counter_account("1601") == FlowBusinessKind.FIXED_ASSET_INTANGIBLE
        assert flow_business_kind_for_counter_account("1701") == FlowBusinessKind.FIXED_ASSET_INTANGIBLE
        assert flow_business_kind_for_counter_account("6111") == FlowBusinessKind.FIXED_ASSET_INTANGIBLE

    def test_other_accounts_are_operating(self):
        for code in ("2202", "6001", "6603", "1403"):
            assert flow_business_kind_for_counter_account(code) == FlowBusinessKind.PAYMENT_RECEIPT


class TestFixedAssetPurchasePath:
    def test_fixed_asset_purchase_lands_investing(self, db):
        """固定资产购置付款端到端：付款来源 → kind → 引擎派生 → 落库 investing（#216 AC）"""
        from models import Account, BankAccount

        db.add(Account(id=1, name="派生测试", type="company", code="flowcat",
                       taxpayer_type_l3="small_scale", urban_tax_rate_tier_l3='city'))
        db.add(BankAccount(id=1, account_id=1, bank_name="测试银行",
                           account_number="FLOWCAT-1", balance_l4=Decimal("100000")))
        db.flush()

        # 与 cash_commands 付款路径相同的调用形状：kind 由付款单业务事实归集
        payment_source_type = EntityType.FIXED_ASSET.value
        tx = BankEngine(db, 1).record_transaction(
            bank_account_id=1,
            transaction_type="outflow",
            amount=Decimal("5000"),
            transaction_date=date(2026, 7, 1),
            description="购入设备",
            business_kind=flow_business_kind_for_payment(payment_source_type),
            source_type=EntityType.PAYMENT.value,
        )
        assert tx.flow_category_l2 == FlowCategory.INVESTING


class TestManualCashFlowCommand:
    """手动现金流水：分类按对方科目（业务事实）派生，命令不再收分类字面量"""

    @pytest.fixture
    def seeded(self, db):
        from models import Account

        db.add(Account(id=1, name="手动流水测试", type="company", code="flowmanual",
                       taxpayer_type_l3="small_scale", urban_tax_rate_tier_l3='city'))
        db.flush()
        return db

    def _create(self, db, *, type_, counter_account_code):
        return dispatch(CreateCashFlowTransaction(
            account_id=1, operator="测试",
            type=type_, amount=Decimal("100.00"),
            transaction_date="2026-07-10",
            counter_account_code=counter_account_code,
        ), db)

    def test_borrowing_inflow_is_financing(self, seeded):
        """借款流入（对方科目 2001 短期借款）→ financing（#216 AC）"""
        tx = self._create(seeded, type_="inflow", counter_account_code="2001")
        assert tx.flow_category_l2 == FlowCategory.FINANCING

    def test_loan_repayment_outflow_is_financing(self, seeded):
        """还款流出（对方科目 2501 长期借款）→ financing（#216 AC）"""
        tx = self._create(seeded, type_="outflow", counter_account_code="2501")
        assert tx.flow_category_l2 == FlowCategory.FINANCING

    def test_asset_purchase_outflow_is_investing(self, seeded):
        """按对方科目 1601 固定资产记账的付款 → investing"""
        tx = self._create(seeded, type_="outflow", counter_account_code="1601")
        assert tx.flow_category_l2 == FlowCategory.INVESTING

    def test_default_counter_account_is_operating(self, seeded):
        """默认对方科目 2202 应付账款 → 经营（与既有默认行为一致）"""
        tx = self._create(seeded, type_="outflow", counter_account_code="2202")
        assert tx.flow_category_l2 == FlowCategory.OPERATING


def _flow_category_literal_violations():
    """AST 扫 backend/：flow_category 分类字面量（调用点实参/变量默认值）"""
    violations = []
    for py in sorted(BACKEND_DIR.rglob("*.py")):
        rel = py.relative_to(BACKEND_DIR).as_posix()
        tree = ast.parse(py.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            # 关键字实参：flow_category="operating"
            if (isinstance(node, ast.keyword) and node.arg == "flow_category"
                    and isinstance(node.value, ast.Constant)
                    and isinstance(node.value.value, str)):
                violations.append((rel, node.lineno, f"flow_category={node.value.value!r}"))
            # 变量/dataclass 字段默认值：flow_category = "..." 或 flow_category: str = "..."
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for target in targets:
                    if (isinstance(target, ast.Name) and target.id == "flow_category"
                            and isinstance(node.value, ast.Constant)
                            and isinstance(node.value.value, str)):
                        violations.append((rel, node.lineno,
                                           f"flow_category 默认值 {node.value.value!r}"))
    return violations


def test_no_flow_category_literal_in_backend():
    """守卫：backend/ 不再出现分类字面量实参或默认值（#216 烧尽后防复发）

    G-40 现行判据（.get()/or/科目兜底）覆盖不到关键字实参与函数默认参数
    形状；此用例以测试层 AST 扫描过渡，正式扩判据留主会话协调。
    """
    violations = _flow_category_literal_violations()
    assert violations == [], (
        "backend/ 出现 flow_category 分类字面量，分类必须经 enums.derive_flow_category 派生: "
        + "; ".join(f"{rel}:{lineno} {desc}" for rel, lineno, desc in violations)
    )
