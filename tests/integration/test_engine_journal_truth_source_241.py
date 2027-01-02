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
    from services.journal_layout import JournalLayoutBuilder
    return JournalLayoutBuilder(db).build(move_type, source)


def _codes(lines):
    return [line["account_code"] for line in lines]


class TestMissingTruthKeysRejected:
    """缺值即拒族（#241）：各单据族必填真相源键缺失时必须抛
    TRUTH_SOURCE_FIELD_MISSING，且报错定位到缺失的那个键。
    「带真实事实按事实落位」的正例留在各主题类。"""

    @pytest.mark.parametrize(
        "get_source,move_type,field",
        [
            (_purchase_source, "purchase_order", "payment_method"),
            (_purchase_source, "purchase_order", "inventory_account_code"),
            (_sale_source, "sale_order", "account_config"),
            (_payment_source, "payment", "debit_account_code"),
            (_payment_source, "payment", "partner_type"),
            (_expense_source, "expense", "credit_account_code"),
        ],
        ids=["purchase-payment_method", "purchase-inventory_account",
             "sale-account_config", "payment-debit_account",
             "payment-partner_type", "expense-credit_account"],
    )
    def test_missing_truth_key_rejected(self, db, get_source, move_type, field):
        source = get_source()
        source.pop(field)
        with pytest.raises(BusinessError) as exc:
            _build(db, move_type, source)
        assert exc.value.code == "TRUTH_SOURCE_FIELD_MISSING"
        assert exc.value.data["field"] == field


class TestPurchasePaymentMethod:
    """payment_method 决定贷方 2202/2241：缺值不猜 company"""

    @pytest.mark.parametrize("payment_method, expected_code, label", [
        pytest.param("private_advance", "2241", "个人垫付必须贷 2241 其他应付款",
                     id="private_advance-2241"),
        # 用哨兵表示「不传该键」，让 builder 的默认值生效——
        # 传 None 是「显式给空值」，会被 _require_truth 拒，与缺省语义不同
        pytest.param("__default__", "2202", "公司采购必须贷 2202 应付账款",
                     id="company-2202"),
    ])
    def test_payment_method_picks_credit_account(self, db, payment_method,
                                                 expected_code, label):
        overrides = ({} if payment_method == "__default__"
                     else {"payment_method": payment_method})
        lines, _, _ = _build(db, "purchase_order", _purchase_source(**overrides))
        assert expected_code in _codes(lines), label


class TestPurchaseInventoryAccount:
    """存货科目按采购用途登记：缺值不猜 1405"""

    @pytest.mark.parametrize("inventory_account_code, expected_code, label", [
        pytest.param("1403", "1403", "维修/生产材料必须借 1403 原材料",
                     id="materials-1403"),
        pytest.param("__default__", "1405", "转售必须借 1405 库存商品",
                     id="resale-1405"),
    ])
    def test_inventory_account_picks_debit_account(self, db, inventory_account_code,
                                                   expected_code, label):
        overrides = ({} if inventory_account_code == "__default__"
                     else {"inventory_account_code": inventory_account_code})
        lines, _, _ = _build(db, "purchase_order", _purchase_source(**overrides))
        assert expected_code in _codes(lines), label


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

    @pytest.mark.parametrize("account_config, expected_code, label", [
        pytest.param("__default__", "222101", "一般纳税人贷 222101 应交增值税-销项",
                     id="general-222101"),
        pytest.param({"taxpayer_type": "small_scale"}, "222103",
                     "小规模必须贷 222103 应交增值税-小规模",
                     id="small_scale-222103"),
    ])
    def test_taxpayer_type_picks_output_vat_account(self, db, account_config,
                                                    expected_code, label):
        overrides = ({} if account_config == "__default__"
                     else {"account_config": account_config})
        lines, _, _ = _build(db, "sale_order", _sale_source(**overrides))
        assert expected_code in _codes(lines), label


class TestPaymentAccountsAndPartner:
    """付款借方科目与往来类型由结算对象派生：缺值不猜"""

    def test_salary_debit_payroll_payable(self, db):
        lines, _, _ = _build(db, "payment", _payment_source(debit_account_code="2211"))
        assert lines[0]["account_code"] == "2211"

    def test_partner_type_flows_to_line(self, db):
        lines, _, _ = _build(db, "payment", _payment_source())
        assert lines[0]["partner_type"] == "supplier"


class TestExpenseCreditAccount:
    """费用贷方结算科目按结算事实派生：缺值不猜 2202"""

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

    @pytest.mark.parametrize("contra_account_code, label", [
        pytest.param("1602", "固定资产用累计折旧 1602", id="fixed_asset-1602"),
        pytest.param("1702", "无形资产摊销不得落成累计折旧",
                     id="intangible-1702"),
    ])
    def test_contra_account_follows_asset_type(self, db, contra_account_code, label):
        lines, _, _ = _build(db, "depreciation",
                             {"amount": Decimal("190.00"),
                              "contra_account_code": contra_account_code})
        assert lines[1]["account_code"] == contra_account_code, label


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

    @pytest.mark.parametrize("missing_field", [
        pytest.param("asset_account_code", id="缺原值科目"),
        pytest.param("contra_account_code", id="缺备抵科目"),
    ])
    def test_missing_disposal_account_rejected(self, db, missing_field):
        """处置凭证两个关键科目都走 _require_truth：缺哪个就点名哪个。"""
        source = self._disposal_source()
        source.pop(missing_field)
        with pytest.raises(BusinessError) as exc:
            _build(db, "asset_disposal", source)
        assert exc.value.code == "TRUTH_SOURCE_FIELD_MISSING"
        assert exc.value.data["field"] == missing_field, exc.value.data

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

    @pytest.mark.parametrize("payment_method, expected_code, expected_partner", [
        pytest.param("private_advance", "2241", "advancer",
                     id="private_advance-2241"),
        pytest.param("__default__", "2202", "supplier", id="company-2202"),
    ])
    def test_asset_purchase_credit_account_follows_payment_method(
            self, db, payment_method, expected_code, expected_partner):
        overrides = ({} if payment_method == "__default__"
                     else {"payment_method": payment_method})
        lines, _, _ = _build(db, "fixed_asset_purchase",
                             self._asset_purchase_source(**overrides))
        credit = [line for line in lines if line["credit"] > 0]
        assert credit[0]["account_code"] == expected_code
        # 两档的往来对象类型都是显式事实：垫付档由引擎定为 advancer，
        # 公司档取自 source 的 partner_type（缺值即拒，不猜 supplier）
        assert credit[0]["partner_type"] == expected_partner


_TRUTH_KEYS = (
    "payment_method", "partner_type", "debit_account_code", "credit_account_code",
    "inventory_account_code", "asset_account_code", "contra_account_code",
    "withholding_tax_account_code", "taxpayer_type", "enable_vat_deduction",
)


class TestMutationSelfCheck:
    """破坏自检：凭证引擎不得再出现「缺值猜业务值」的读法。

    本用例把该事实钉在源码形状上：_require_truth 之外任何对真相源键的
    .get(键, 业务字面量) 读法都会被判红，缺值回退不依赖人工跑变异才发现。
    """

    def test_engine_reads_truth_keys_without_business_default(self):
        import ast
        import inspect
        from services.journal_layout import JournalLayoutBuilder

        tree = ast.parse(inspect.getsource(JournalEngine) + "\n" + inspect.getsource(JournalLayoutBuilder))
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
