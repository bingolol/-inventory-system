"""凭证引擎真相源缺值即拒（#241）：12 处 .get(键, 业务值) 换成派生或抛错。

每条用例成对：缺值必须抛 TRUTH_SOURCE_FIELD_MISSING（不得静默按猜值成账），
带真实事实时科目/方向必须按事实落位（不得把正常业务一起拒掉）。
"""
import uuid
from datetime import date as date_obj
from decimal import Decimal

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from accounting_engine import AccountingError
from database import Base
from engine_journal import JournalEngine
from errors import BusinessError
from models_finance import Ledger, LedgerAccount


@pytest.fixture
def db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


@pytest.fixture
def ledger(db):
    row = Ledger(name="测试账本", type="company", code=f"ts241_{uuid.uuid4().hex[:8]}")
    db.add(row)
    db.commit()
    return row


@pytest.fixture
def accounts(db, ledger):
    seed = [
        ("1001", "库存现金", "asset"),
        ("1002", "银行存款", "asset"),
        ("1122", "应收账款", "asset_receivable"),
        ("1403", "原材料", "asset"),
        ("1405", "库存商品", "asset"),
        ("1601", "固定资产", "asset"),
        ("1602", "累计折旧", "asset"),
        ("1701", "无形资产", "asset"),
        ("1702", "累计摊销", "asset"),
        ("2202", "应付账款", "liability_payable"),
        ("2211", "应付职工薪酬", "liability"),
        ("222101", "应交增值税-销项税额", "liability"),
        ("222102", "应交增值税-进项税额", "liability"),
        ("222103", "应交增值税-小规模", "liability"),
        ("222108", "应交个人所得税", "liability"),
        ("2241", "其他应付款", "liability"),
        ("6001", "主营业务收入", "income"),
        ("6601", "管理费用", "expense"),
    ]
    result = {}
    for code, name, acct_type in seed:
        account = LedgerAccount(ledger_id=ledger.id, code=code, name=name,
                                account_type=acct_type, is_leaf=True)
        db.add(account)
        db.flush()
        result[code] = account
    db.commit()
    return result


def _purchase_source(**overrides):
    source = {
        "partner_id": 2,
        "total_with_tax": Decimal("113.00"),
        "total_without_tax": Decimal("100.00"),
        "tax_amount": Decimal("13.00"),
        "items": [{"product_id": 1, "total_price": Decimal("100.00"),
                   "total_with_tax": Decimal("113.00"), "track_inventory": True}],
        "date": date_obj(2026, 6, 16),
        "source_model": "purchase_order",
        "payment_method": "company",
        "inventory_account_code": "1405",
        "account_config": {"enable_vat_deduction": True},
    }
    source.update(overrides)
    return source


def _sale_source(**overrides):
    source = {
        "partner_id": 1,
        "total_with_tax": Decimal("113.00"),
        "total_without_tax": Decimal("100.00"),
        "tax_amount": Decimal("13.00"),
        "items": [{"product_id": 1, "quantity": 1, "unit_cost": Decimal("0"),
                   "track_inventory": False}],
        "date": date_obj(2026, 6, 15),
        "source_model": "sale_order",
        "account_config": {"taxpayer_type": "general"},
    }
    source.update(overrides)
    return source


def _payment_source(**overrides):
    source = {
        "amount": Decimal("300.00"),
        "bank_account_id": 10,
        "debit_account_code": "2202",
        "payment_method": "company",
        "partner_id": 2,
        "partner_type": "supplier",
        "date": date_obj(2026, 6, 21),
        "source_model": "payment",
    }
    source.update(overrides)
    return source


def _expense_source(**overrides):
    source = {
        "amount": Decimal("200.00"),
        "expense_account_code": "6601",
        "credit_account_code": "2202",
        "date": date_obj(2026, 6, 22),
        "source_model": "expense",
    }
    source.update(overrides)
    return source


def _build(db, move_type, source):
    return JournalEngine(db)._build(move_type, source)


def _codes(lines):
    return [line["account_code"] for line in lines]


class TestPurchasePaymentMethod:
    """payment_method 决定贷方 2202/2241：缺值不猜 company"""

    def test_missing_payment_method_rejected(self, db):
        source = _purchase_source()
        source.pop("payment_method")
        with pytest.raises(BusinessError) as exc:
            _build(db, "purchase_order", source)
        assert exc.value.code == "TRUTH_SOURCE_FIELD_MISSING"
        assert exc.value.data["field"] == "payment_method"

    def test_private_advance_posts_other_payables(self, db):
        lines, _, _ = _build(db, "purchase_order",
                             _purchase_source(payment_method="private_advance"))
        assert "2241" in _codes(lines), "个人垫付必须贷 2241 其他应付款"

    def test_company_posts_accounts_payable(self, db):
        lines, _, _ = _build(db, "purchase_order", _purchase_source())
        assert "2202" in _codes(lines), "公司采购必须贷 2202 应付账款"


class TestPurchaseInventoryAccount:
    """存货科目按采购用途登记：缺值不猜 1405"""

    def test_missing_inventory_account_rejected(self, db):
        source = _purchase_source()
        source.pop("inventory_account_code")
        with pytest.raises(BusinessError) as exc:
            _build(db, "purchase_order", source)
        assert exc.value.code == "TRUTH_SOURCE_FIELD_MISSING"
        assert exc.value.data["field"] == "inventory_account_code"

    def test_materials_posts_raw_materials(self, db):
        lines, _, _ = _build(db, "purchase_order",
                             _purchase_source(inventory_account_code="1403"))
        assert "1403" in _codes(lines), "维修/生产材料必须借 1403 原材料"

    def test_resale_posts_inventory_goods(self, db):
        lines, _, _ = _build(db, "purchase_order", _purchase_source())
        assert "1405" in _codes(lines)


class TestPurchaseVatDeduction:
    """enable_vat_deduction 决定进项税进不进成本：缺值不猜 True"""

    def test_missing_deduction_flag_rejected(self, db):
        source = _purchase_source()
        source["account_config"] = {"taxpayer_type": "general"}
        with pytest.raises(BusinessError) as exc:
            _build(db, "purchase_order", source)
        assert exc.value.code == "TRUTH_SOURCE_FIELD_MISSING"
        assert exc.value.data["field"] == "account_config.enable_vat_deduction"

    def test_not_deductible_posts_gross_cost(self, db):
        lines, _, _ = _build(db, "purchase_order",
                             _purchase_source(account_config={"enable_vat_deduction": False}))
        assert "222102" not in _codes(lines), "不抵扣时不得单列进项税"
        debit = sum(line["debit"] for line in lines)
        assert debit == Decimal("113.00"), "不抵扣时价税合计进成本"

    def test_deductible_posts_input_vat(self, db):
        lines, _, _ = _build(db, "purchase_order", _purchase_source())
        assert "222102" in _codes(lines), "可抵扣时必须单列 222102 进项税"


class TestSaleTaxpayerIdentity:
    """销项科目由纳税人身份决定：缺身份不猜 general"""

    def test_missing_identity_rejected(self, db):
        source = _sale_source()
        source.pop("account_config")
        with pytest.raises(BusinessError) as exc:
            _build(db, "sale_order", source)
        assert exc.value.code == "TRUTH_SOURCE_FIELD_MISSING"
        assert exc.value.data["field"] == "account_config"

    def test_general_uses_output_vat(self, db):
        lines, _, _ = _build(db, "sale_order", _sale_source())
        assert "222101" in _codes(lines)

    def test_small_scale_uses_small_scale_vat(self, db):
        lines, _, _ = _build(db, "sale_order",
                             _sale_source(account_config={"taxpayer_type": "small_scale"}))
        assert "222103" in _codes(lines), "小规模必须贷 222103 应交增值税-小规模"


class TestPaymentAccountsAndPartner:
    """付款借方科目与往来类型由结算对象派生：缺值不猜"""

    def test_missing_debit_account_rejected(self, db):
        source = _payment_source()
        source.pop("debit_account_code")
        with pytest.raises(BusinessError) as exc:
            _build(db, "payment", source)
        assert exc.value.code == "TRUTH_SOURCE_FIELD_MISSING"
        assert exc.value.data["field"] == "debit_account_code"

    def test_salary_debit_payroll_payable(self, db):
        lines, _, _ = _build(db, "payment", _payment_source(debit_account_code="2211"))
        assert lines[0]["account_code"] == "2211"

    def test_missing_partner_type_with_partner_rejected(self, db):
        source = _payment_source()
        source.pop("partner_type")
        with pytest.raises(BusinessError) as exc:
            _build(db, "payment", source)
        assert exc.value.code == "TRUTH_SOURCE_FIELD_MISSING"
        assert exc.value.data["field"] == "partner_type"

    def test_partner_type_flows_to_line(self, db):
        lines, _, _ = _build(db, "payment", _payment_source())
        assert lines[0]["partner_type"] == "supplier"


class TestExpenseCreditAccount:
    """费用贷方结算科目按结算事实派生：缺值不猜 2202"""

    def test_missing_credit_account_rejected(self, db):
        source = _expense_source()
        source.pop("credit_account_code")
        with pytest.raises(BusinessError) as exc:
            _build(db, "expense", source)
        assert exc.value.code == "TRUTH_SOURCE_FIELD_MISSING"
        assert exc.value.data["field"] == "credit_account_code"

    def test_payroll_credit_account(self, db):
        lines, _, _ = _build(db, "expense", _expense_source(credit_account_code="2211"))
        assert lines[1]["account_code"] == "2211"

    def test_bank_paid_expense_needs_no_credit_account(self, db):
        """有银行账户即直接付现，贷方固定 1002，不需要结算科目"""
        lines, _, _ = _build(db, "expense",
                             _expense_source(bank_account_id=10, credit_account_code=None))
        assert lines[1]["account_code"] == "1002"


class TestDepreciationContraAccount:
    """备抵科目按资产类型派生：固定资产 1602、无形资产 1702"""

    def test_missing_contra_account_rejected(self, db):
        with pytest.raises(BusinessError) as exc:
            _build(db, "depreciation", {"amount": Decimal("190.00")})
        assert exc.value.code == "TRUTH_SOURCE_FIELD_MISSING"
        assert exc.value.data["field"] == "contra_account_code"

    def test_fixed_asset_uses_accumulated_depreciation(self, db):
        lines, _, _ = _build(db, "depreciation",
                             {"amount": Decimal("190.00"), "contra_account_code": "1602"})
        assert lines[1]["account_code"] == "1602"

    def test_intangible_uses_accumulated_amortization(self, db):
        lines, _, _ = _build(db, "depreciation",
                             {"amount": Decimal("190.00"), "contra_account_code": "1702"})
        assert lines[1]["account_code"] == "1702", "无形资产摊销不得落成累计折旧"


class TestAssetDisposalAndPurchase:
    """处置与采购的原值/备抵科目、付款方式都由资产类型与结算事实决定"""

    def _disposal_source(self, **overrides):
        source = {
            "original_value": Decimal("10000.00"),
            "accumulated_depreciation": Decimal("2000.00"),
            "net_value": Decimal("8000.00"),
            "disposal_price": Decimal("0"),
            "diff": Decimal("-8000.00"),
            "date": date_obj(2026, 6, 30),
            "source_model": "fixed_asset_disposal",
            "asset_account_code": "1601",
            "contra_account_code": "1602",
        }
        source.update(overrides)
        return source

    def test_missing_asset_account_rejected(self, db):
        source = self._disposal_source()
        source.pop("asset_account_code")
        with pytest.raises(BusinessError) as exc:
            _build(db, "asset_disposal", source)
        assert exc.value.code == "TRUTH_SOURCE_FIELD_MISSING"
        assert exc.value.data["field"] == "asset_account_code"

    def test_missing_contra_account_rejected(self, db):
        source = self._disposal_source()
        source.pop("contra_account_code")
        with pytest.raises(BusinessError) as exc:
            _build(db, "asset_disposal", source)
        assert exc.value.code == "TRUTH_SOURCE_FIELD_MISSING"

    def test_intangible_disposal_uses_intangible_accounts(self, db):
        lines, _, _ = _build(db, "asset_disposal",
                             self._disposal_source(asset_account_code="1701",
                                                   contra_account_code="1702"))
        assert lines[0]["account_code"] == "1702"
        assert lines[1]["account_code"] == "1701", "无形资产处置不得贷记固定资产科目"

    def _asset_purchase_source(self, **overrides):
        source = {
            "original_value": Decimal("1000.00"),
            "tax_amount": Decimal("130.00"),
            "asset_id": 1,
            "partner_id": 1,
            "partner_type": "supplier",
            "date": date_obj(2026, 6, 15),
            "source_model": "fixed_asset_purchase",
            "payment_method": "company",
            "account_config": {"enable_vat_deduction": True},
        }
        source.update(overrides)
        return source

    def test_asset_purchase_missing_payment_method_rejected(self, db):
        source = self._asset_purchase_source()
        source.pop("payment_method")
        with pytest.raises(BusinessError) as exc:
            _build(db, "fixed_asset_purchase", source)
        assert exc.value.code == "TRUTH_SOURCE_FIELD_MISSING"
        assert exc.value.data["field"] == "payment_method"

    def test_asset_purchase_missing_deduction_rejected(self, db):
        source = self._asset_purchase_source()
        source["account_config"] = {}
        with pytest.raises(BusinessError) as exc:
            _build(db, "fixed_asset_purchase", source)
        assert exc.value.code == "TRUTH_SOURCE_FIELD_MISSING"
        assert exc.value.data["field"] == "account_config.enable_vat_deduction"

    def test_asset_purchase_private_advance_posts_other_payables(self, db):
        lines, _, _ = _build(db, "fixed_asset_purchase",
                             self._asset_purchase_source(payment_method="private_advance"))
        credit = [line for line in lines if line["credit"] > 0]
        assert credit[0]["account_code"] == "2241"
        assert credit[0]["partner_type"] == "advancer"

    def test_asset_purchase_company_posts_accounts_payable(self, db):
        lines, _, _ = _build(db, "fixed_asset_purchase", self._asset_purchase_source())
        credit = [line for line in lines if line["credit"] > 0]
        assert credit[0]["account_code"] == "2202"


_TRUTH_KEYS = (
    "payment_method", "partner_type", "debit_account_code", "credit_account_code",
    "inventory_account_code", "asset_account_code", "contra_account_code",
    "withholding_tax_account_code", "taxpayer_type", "enable_vat_deduction",
)


class TestMutationSelfCheck:
    """破坏自检：凭证引擎不得再出现「缺值猜业务值」的读法。

    实测方式（报告里贴了输出）：把 _require_truth 调用改回
    source.get("payment_method", "company") 后，本文件 3 条用例转红
    （TestPurchasePaymentMethod / TestAssetDisposalAndPurchase /
    test_missing_payment_method_rejected），恢复后 30 条全绿。

    本用例把同一事实钉在源码形状上：真回退时不必依赖人工再跑一次变异。
    """

    def test_engine_reads_truth_keys_without_business_default(self):
        import ast
        import inspect
        from engine_journal import JournalEngine

        tree = ast.parse(inspect.getsource(JournalEngine))
        offenders = []
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "get" and len(node.args) == 2):
                continue
            key = node.args[0]
            if not (isinstance(key, ast.Constant) and isinstance(key.value, str)):
                continue
            if key.value not in _TRUTH_KEYS:
                continue
            default = node.args[1]
            # 只允许 None（真·空值）与「同值自默认」（row.get(k, k)：行级没给就沿用
            # source 级同一个键，是继承不是猜业务值）。业务字面量默认一律算回退成猜值。
            if isinstance(default, ast.Constant) and default.value is None:
                continue
            if isinstance(default, ast.Name) and default.id == key.value:
                continue
            offenders.append((node.lineno, key.value, ast.unparse(default)))
        assert not offenders, (
            "凭证引擎又出现缺值猜业务值的读法（应改走 _require_truth）："
            f"{offenders}"
        )

    def test_missing_payment_method_leaves_no_voucher(self, db, ledger, accounts):
        engine = JournalEngine(db)
        source = _purchase_source()
        source.pop("payment_method")
        with pytest.raises(BusinessError) as exc:
            engine.post(ledger.id, "purchase_order", source)
        assert exc.value.code == "TRUTH_SOURCE_FIELD_MISSING"
        from models_finance import AccountMove
        assert db.query(AccountMove).count() == 0, "缺值不得留下凭证"
