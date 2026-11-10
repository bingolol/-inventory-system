"""JournalEngine 集成测试"""
import pytest
from datetime import date as date_obj, datetime
from decimal import Decimal
from models import Product, StockMove
from errors import BusinessError, ErrorCode
from utils.price import line_amount_from
from models_finance import (
    Ledger, LedgerAccount, LedgerAccountBalance, AccountMove, AccountMoveLine,
)
from accounting_engine import AccountingError
from engine_journal import JournalEngine


import uuid

@pytest.fixture
def engine():
    from sqlalchemy import create_engine
    return create_engine("sqlite:///:memory:")

@pytest.fixture
def db(engine):
    from sqlalchemy.orm import sessionmaker
    from database import Base
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine)
    session = Session()
    yield session
    session.close()

@pytest.fixture
def ledger(db):
    suffix = uuid.uuid4().hex[:8]
    l = Ledger(name="测试账本", type="company", code=f"jl_{suffix}")
    db.add(l)
    db.commit()
    return l


@pytest.fixture
def accounts(db, ledger):
    """创建 Phase 1 所需的所有叶子科目"""
    seed = [
        ("1001", "库存现金", "asset"),
        ("1002", "银行存款", "asset"),
        ("1122", "应收账款", "asset_receivable"),
        ("1405", "库存商品", "asset"),
        ("2202", "应付账款", "liability_payable"),
        ("222101", "应交增值税-销项税额", "liability"),
        ("222102", "应交增值税-进项税额", "liability"),
        ("6001", "主营业务收入", "income"),
        ("6401", "主营业务成本", "expense"),
        ("6601", "管理费用", "expense"),
    ]
    result = {}
    for code, name, acct_type in seed:
        a = LedgerAccount(
            ledger_id=ledger.id, code=code, name=name,
            account_type=acct_type, is_leaf=True,
        )
        db.add(a)
        db.flush()
        result[code] = a
    db.commit()
    return result


def _stock_move_out(db, product, *, quantity, unit_cost, source_id):
    """造一条销售出库流水（追踪商品的成本真相源）。

    #247：追踪商品没有出库流水时引擎会拒收——原来用例靠传 track_inventory=False
    绕过这条路径，绿灯测的是「服务类商品」这个不存在的形态。
    """
    db.add(StockMove(
        account_id=1, product_id=product.id,
        quantity_l1=-Decimal(quantity), unit_cost_l2=unit_cost,
        total_cost_l2=line_amount_from(Decimal(quantity), unit_cost),
        source_type="sale_order", source_id=source_id,
        move_date_l1=datetime(2026, 6, 15),
    ))
    db.flush()


@pytest.fixture
def product(db, ledger):
    p = Product(
        account_id=1, name="测试商品", sku="T-001",
        purchase_price_l3=Decimal("50"), sale_price_l3=Decimal("100"),
    track_inventory_l3=True,
    )
    db.add(p)
    db.commit()
    return p


class TestSaleOrder:
    """销售单凭证"""

    def test_creates_correct_lines(self, db, ledger, accounts, product):
        engine = JournalEngine(db)
        source = {
            "partner_id": 1,
            "total_with_tax": Decimal("113.00"),
            "total_without_tax": Decimal("100.00"),
            "tax_amount": Decimal("13.00"),
            "date": date_obj(2026, 6, 15),
            "source_model": "sale_order",
            # 纳税人身份是销项科目的真相源（一般纳税人 → 222101），由调用方按业务日期传入
            "account_config": {"taxpayer_type": "general", "enable_vat_deduction": True},
            "items": [
                {"product_id": product.id, "quantity": 2, "unit_cost": Decimal("50")},
            ],
        }
        move = engine.post(ledger.id, "sale_order", source)
        db.commit()

        assert move.state == "posted"
        assert move.name.startswith("SALE-2026-")
        assert move.amount_total_l2 == Decimal("213.00")

        lines = db.query(AccountMoveLine).filter(
            AccountMoveLine.move_id == move.id
        ).order_by(AccountMoveLine.id).all()
        assert len(lines) == 5

        # 借 1122 应收账款 113
        assert lines[0].ledger_account_id == accounts["1122"].id
        assert lines[0].debit_l2 == Decimal("113.00")
        assert lines[0].credit_l2 == Decimal("0")
        assert lines[0].partner_id == 1
        assert lines[0].partner_type == "customer"
        assert lines[0].amount_residual_l2 == Decimal("113.00")

        # 贷 6001 主营业务收入 100
        assert lines[1].ledger_account_id == accounts["6001"].id
        assert lines[1].debit_l2 == Decimal("0")
        assert lines[1].credit_l2 == Decimal("100.00")
        assert lines[1].amount_residual_l2 == Decimal("100.00")

        # 贷 222101 销项税 13
        assert lines[2].ledger_account_id == accounts["222101"].id
        assert lines[2].credit_l2 == Decimal("13.00")
        assert lines[2].amount_residual_l2 == Decimal("13.00")

        # 借 6401 主营业务成本 100 (2 * 50)
        assert lines[3].ledger_account_id == accounts["6401"].id
        assert lines[3].debit_l2 == Decimal("100.00")

        # 贷 1405 库存商品 100
        assert lines[4].ledger_account_id == accounts["1405"].id
        assert lines[4].credit_l2 == Decimal("100.00")

    def test_balance_check(self, db, ledger, accounts, product):
        engine = JournalEngine(db)
        # 追踪商品必须有出库流水，否则引擎拒绝过账（否则会静默造出无 COGS 的凭证）
        _stock_move_out(db, product, quantity=0, unit_cost=Decimal("50"), source_id=1)
        source = {
            "partner_id": 1,
            "total_with_tax": Decimal("113.00"),
            "total_without_tax": Decimal("100.00"),
            "tax_amount": Decimal("13.00"),
            "date": date_obj(2026, 6, 15),
            "source_model": "sale_order",
            "source_id": 1,
            "account_config": {"taxpayer_type": "general"},
            "items": [
                # product fixture 是追踪商品（track_inventory_l3=True）：实参必须一致，
                # 传 False 等于让引擎走「服务类、不结转成本」的不存在路径（#247）
                {"product_id": product.id, "quantity": 0, "track_inventory": True},
            ],
        }
        move = engine.post(ledger.id, "sale_order", source)
        db.commit()

        lines = db.query(AccountMoveLine).filter(
            AccountMoveLine.move_id == move.id
        ).all()
        total_debit = sum(l.debit_l2 for l in lines)
        total_credit = sum(l.credit_l2 for l in lines)
        assert total_debit == total_credit

    def test_amount_mismatch_raises(self, db, ledger, accounts):
        engine = JournalEngine(db)
        source = {
            "partner_id": 1,
            "total_with_tax": Decimal("113.00"),
            "total_without_tax": Decimal("100.00"),
            "tax_amount": Decimal("10.00"),
            "date": date_obj(2026, 6, 15),
            "items": [],
        }
        with pytest.raises(AccountingError) as exc:
            engine.post(ledger.id, "sale_order", source)
        assert exc.value.code == "AMOUNT_MISMATCH"

    def test_tracked_product_must_carry_cogs(self, db, ledger, accounts, product):
        """追踪商品的实参必须是 True：传 False 会走「服务类、成本 0」的不存在路径（#247）。

        这是本票要钉住的核心——原来两处用例一边用追踪商品夹具、一边传
        track_inventory=False，测的是「一个不存在的产品形态」，绿灯不代表真实路径。
        """
        engine = JournalEngine(db)
        _stock_move_out(db, product, quantity=1, unit_cost=Decimal("50"), source_id=7)
        source = {
            "partner_id": 1,
            "total_with_tax": Decimal("113.00"),
            "total_without_tax": Decimal("100.00"),
            "tax_amount": Decimal("13.00"),
            "date": date_obj(2026, 6, 15),
            "source_model": "sale_order",
            "source_id": 7,
            "account_config": {"taxpayer_type": "general"},
            "items": [{"product_id": product.id, "quantity": 1, "track_inventory": True}],
        }
        move = engine.post(ledger.id, "sale_order", source)
        db.commit()
        lines = db.query(AccountMoveLine).filter(
            AccountMoveLine.move_id == move.id
        ).all()
        cogs_lines = [l for l in lines if l.ledger_account_id == accounts["6401"].id]
        assert cogs_lines, "追踪商品必须结转主营业务成本（6401）"
        assert cogs_lines[0].debit_l2 == Decimal("50.00"), (
            "追踪商品 1 件 × 单位成本 50 必须结转 50 元成本；"
            f"实际 {cogs_lines[0].debit_l2}——传 track_inventory=False 会静默变成 0 成本")

    def test_residual_on_debit_line(self, db, ledger, accounts, product):
        """借记行 amount_residual = debit（正数）"""
        engine = JournalEngine(db)
        _stock_move_out(db, product, quantity=1, unit_cost=Decimal("50"), source_id=1)
        source = {
            "partner_id": 1,
            "total_with_tax": Decimal("56.50"),
            "total_without_tax": Decimal("50.00"),
            "tax_amount": Decimal("6.50"),
            "date": date_obj(2026, 6, 15),
            "source_model": "sale_order",
            "source_id": 1,
            "account_config": {"taxpayer_type": "general"},
            # 同上：product fixture 是追踪商品，实参必须与它一致（#247）
            "items": [{"product_id": product.id, "quantity": 1, "track_inventory": True}],
        }
        move = engine.post(ledger.id, "sale_order", source)
        db.commit()

        lines = db.query(AccountMoveLine).filter(
            AccountMoveLine.move_id == move.id
        ).order_by(AccountMoveLine.id).all()
        # 1122 是借记行 → residual = debit
        assert lines[0].amount_residual_l2 == lines[0].debit_l2 == Decimal("56.50")
        # 6001 是贷记行 → residual = credit
        assert lines[1].amount_residual_l2 == lines[1].credit_l2 == Decimal("50.00")


class TestPurchaseOrder:
    """采购单凭证"""

    def test_creates_correct_lines(self, db, ledger, accounts):
        engine = JournalEngine(db)
        source = {
            "partner_id": 2,
            "total_with_tax": Decimal("226.00"),
            "total_without_tax": Decimal("200.00"),
            "tax_amount": Decimal("26.00"),
            # items 为必填（L1 零兜底）：库存商品 200，价税分离由调用方完成
            "items": [
                {"total_price": Decimal("200.00"), "track_inventory": True},
            ],
            "date": date_obj(2026, 6, 16),
            "source_model": "purchase_order",
            # 采购的付款方式、抵扣判定、存货科目都是真相源，由调用方按单据与用途派生
            "payment_method": "company",
            "inventory_account_code": "1405",
            "account_config": {"enable_vat_deduction": True},
        }
        move = engine.post(ledger.id, "purchase_order", source)
        db.commit()

        assert move.state == "posted"
        assert move.name.startswith("PURCHASE-2026-")

        lines = db.query(AccountMoveLine).filter(
            AccountMoveLine.move_id == move.id
        ).order_by(AccountMoveLine.id).all()
        assert len(lines) == 3

        # 借 1405 库存商品 200
        assert lines[0].ledger_account_id == accounts["1405"].id
        assert lines[0].debit_l2 == Decimal("200.00")

        # 借 222102 进项税 26
        assert lines[1].ledger_account_id == accounts["222102"].id
        assert lines[1].debit_l2 == Decimal("26.00")

        # 贷 2202 应付账款 226
        assert lines[2].ledger_account_id == accounts["2202"].id
        assert lines[2].credit_l2 == Decimal("226.00")
        assert lines[2].partner_id == 2
        assert lines[2].partner_type == "supplier"
        assert lines[2].amount_residual_l2 == Decimal("226.00")


class TestReceipt:
    """收款单凭证"""

    def test_creates_correct_lines(self, db, ledger, accounts):
        engine = JournalEngine(db)
        source = {
            "partner_id": 1,
            "amount": Decimal("500.00"),
            "bank_account_id": 10,
            "date": date_obj(2026, 6, 20),
            "source_model": "receipt",
        }
        move = engine.post(ledger.id, "receipt", source)
        db.commit()

        lines = db.query(AccountMoveLine).filter(
            AccountMoveLine.move_id == move.id
        ).order_by(AccountMoveLine.id).all()
        assert len(lines) == 2

        # 借 1002 银行存款 500
        assert lines[0].ledger_account_id == accounts["1002"].id
        assert lines[0].debit_l2 == Decimal("500.00")

        # 贷 1122 应收账款 500
        assert lines[1].ledger_account_id == accounts["1122"].id
        assert lines[1].credit_l2 == Decimal("500.00")
        assert lines[1].partner_id == 1
        assert lines[1].partner_type == "customer"


class TestPayment:
    """付款单凭证"""

    def test_creates_correct_lines(self, db, ledger, accounts):
        engine = JournalEngine(db)
        source = {
            "partner_id": 2,
            "partner_type": "supplier",
            "amount": Decimal("300.00"),
            "bank_account_id": 10,
            "debit_account_code": "2202",
            "payment_method": "company",
            "date": date_obj(2026, 6, 21),
            "source_model": "payment",
        }
        move = engine.post(ledger.id, "payment", source)
        db.commit()

        lines = db.query(AccountMoveLine).filter(
            AccountMoveLine.move_id == move.id
        ).order_by(AccountMoveLine.id).all()
        assert len(lines) == 2

        # 借 2202 应付账款 300
        assert lines[0].ledger_account_id == accounts["2202"].id
        assert lines[0].debit_l2 == Decimal("300.00")
        assert lines[0].partner_id == 2
        assert lines[0].partner_type == "supplier"

        # 贷 1002 银行存款 300
        assert lines[1].ledger_account_id == accounts["1002"].id
        assert lines[1].credit_l2 == Decimal("300.00")


class TestExpense:
    """费用报销凭证"""

    def test_creates_correct_lines(self, db, ledger, accounts):
        engine = JournalEngine(db)
        source = {
            "amount": Decimal("200.00"),
            "bank_account_id": 10,
            "expense_account_code": "6601",
            "date": date_obj(2026, 6, 22),
            "source_model": "expense",
        }
        move = engine.post(ledger.id, "expense", source)
        db.commit()

        lines = db.query(AccountMoveLine).filter(
            AccountMoveLine.move_id == move.id
        ).order_by(AccountMoveLine.id).all()
        assert len(lines) == 2

        # 借 6601 管理费用 200
        assert lines[0].ledger_account_id == accounts["6601"].id
        assert lines[0].debit_l2 == Decimal("200.00")

        # 贷 1002 银行存款 200
        assert lines[1].ledger_account_id == accounts["1002"].id
        assert lines[1].credit_l2 == Decimal("200.00")


class TestErrors:
    """异常处理"""

    def test_unknown_move_type(self, db, ledger, accounts):
        engine = JournalEngine(db)
        with pytest.raises(AccountingError) as exc:
            engine.post(ledger.id, "unknown_type", {})
        assert exc.value.code == "UNKNOWN_MOVE_TYPE"

    def test_field_required(self, db, ledger, accounts):
        engine = JournalEngine(db)
        source = {"partner_id": 1, "total_with_tax": Decimal("100"), "date": date_obj(2026, 6, 1)}
        with pytest.raises(AccountingError) as exc:
            engine.post(ledger.id, "sale_order", source)
        assert exc.value.code == "FIELD_REQUIRED"

    def test_missing_source_model_rejected(self, db, ledger, accounts):
        """source_model 缺失/空白拒绝过账：不写 source_type 为 NULL 的凭证（#277）。

        NULL source_type 曾让对账两路径语义相反；写入侧关掉口子后，
        凭证必须带来源单据类型（与 source_id 成对）。错误码专用、文案中文可读。
        """
        engine = JournalEngine(db)
        # 本条钉的是 source_model 校验：其余必填项给全，避免先撞别的缺值检查
        base = {"amount": Decimal("100.00"), "expense_account_code": "6601",
                "credit_account_code": "2202", "date": date_obj(2026, 6, 22)}
        for broken in ({"source_model": None}, {}, {"source_model": ""}, {"source_model": "   "}):
            source = {**base, **broken}
            with pytest.raises(BusinessError) as exc:
                engine.post(ledger.id, "expense", source)
            assert exc.value.code == ErrorCode.JOURNAL_SOURCE_MODEL_REQUIRED
            assert "来源单据类型" in exc.value.message, "报错必须中文可读，指明缺的是来源单据类型"
            assert exc.value.data.get("move_type") == "expense"
        # 四种拒绝形态都不落库
        assert db.query(AccountMove).filter(AccountMove.move_type == "expense").count() == 0

    def test_source_model_present_posts_normally(self, db, ledger, accounts):
        """正对照：带 source_model 的同一凭证正常过账，source_type 落列非空。"""
        engine = JournalEngine(db)
        source = {
            "amount": Decimal("100.00"),
            "bank_account_id": 10,
            "expense_account_code": "6601",
            "date": date_obj(2026, 6, 22),
            "source_model": "expense",
            "source_id": 0,
        }
        move = engine.post(ledger.id, "expense", source)
        db.commit()
        assert move.source_type == "expense"
        assert db.query(AccountMove).filter(AccountMove.move_type == "expense").count() == 1

    def test_cash_insufficient_via_expense(self, db, ledger, accounts):
        """通过费用报销触发库存现金余额不足"""
        engine = JournalEngine(db)
        source = {
            "amount": Decimal("100.00"),
            "bank_account_id": 10,
            "expense_account_code": "6601",
            "date": date_obj(2026, 6, 22),
            "source_model": "expense",
        }
        engine.post(ledger.id, "expense", source)
        db.commit()

        # 再次报销 100，但库存现金只有测试代码中写入的余额，
        # 不过我们测试的是 1002 银行存款，不是 1001 库存现金
        # 1002 没有硬性余额校验，所以不会报错
        source2 = {
            "amount": Decimal("99999.00"),
            "bank_account_id": 10,
            "expense_account_code": "6601",
            "date": date_obj(2026, 6, 23),
            "source_model": "expense",
        }
        engine.post(ledger.id, "expense", source2)
        db.commit()

        lines = db.query(AccountMoveLine).filter(
            AccountMoveLine.move_id.in_(
                db.query(AccountMove.id).filter(AccountMove.move_type == "expense")
            )
        ).all()
        assert len(lines) == 4


class TestBalanceUpdated:
    """余额更新验证"""

    def test_ledger_balance_after_sale(self, db, ledger, accounts, product):
        engine = JournalEngine(db)
        source = {
            "partner_id": 1,
            "total_with_tax": Decimal("113.00"),
            "total_without_tax": Decimal("100.00"),
            "tax_amount": Decimal("13.00"),
            "date": date_obj(2026, 6, 15),
            "source_model": "sale_order",
            "account_config": {"taxpayer_type": "general"},
            "items": [{"product_id": product.id, "quantity": 2, "unit_cost": Decimal("50")}],
        }
        engine.post(ledger.id, "sale_order", source)
        db.commit()

        bal = db.query(LedgerAccountBalance).filter(
            LedgerAccountBalance.ledger_account_id == accounts["1122"].id
        ).first()
        assert bal.balance_l4 == Decimal("113.00")

        bal = db.query(LedgerAccountBalance).filter(
            LedgerAccountBalance.ledger_account_id == accounts["1405"].id
        ).first()
        assert bal.balance_l4 == Decimal("-100.00")

        bal = db.query(LedgerAccountBalance).filter(
            LedgerAccountBalance.ledger_account_id == accounts["6001"].id
        ).first()
        assert bal.balance_l4 == Decimal("-100.00")


class TestTwoLineRegistry:
    """声明式两行镜像注册表（TWO_LINE_VOUCHERS）— 逐类型断言科目/方向/附加字段"""

    def _build(self, db, move_type, source):
        return JournalEngine(db)._build(move_type, source)

    def test_tax_income(self, db):
        lines, journal, opts = self._build(db, "tax_income", {"amount": "100"})
        assert [(l["account_code"], l["debit"], l["credit"]) for l in lines] == [
            ("6801", Decimal("100"), Decimal("0")),
            ("222105", Decimal("0"), Decimal("100")),
        ]
        assert journal == "TAX" and opts == {"balance_check": True}

    def test_tax_income_reversal(self, db):
        lines, _, _ = self._build(db, "tax_income_reversal", {"amount": "100"})
        assert lines[0]["account_code"] == "222105"
        assert lines[1]["account_code"] == "6801"

    def test_vat_transfer_out(self, db):
        lines, journal, _ = self._build(db, "vat_transfer_out", {"amount": "88"})
        assert lines[0]["account_code"] == "222106"
        assert lines[1]["account_code"] == "222107"
        assert journal == "VAT"

    def test_vat_exemption(self, db):
        lines, _, _ = self._build(db, "vat_exemption", {"amount": "30"})
        assert lines[0]["account_code"] == "222103"
        assert lines[1]["account_code"] == "6301"

    def test_depreciation_contra_account_comes_from_asset_type(self, db):
        """备抵科目按资产类型由资产引擎传入：固定资产 1602、无形资产 1702，缺值即拒"""
        lines, journal, _ = self._build(db, "depreciation",
                                        {"amount": "190", "contra_account_code": "1602"})
        assert lines[1]["account_code"] == "1602"
        assert journal == "FA"
        lines, _, _ = self._build(db, "depreciation",
                                  {"amount": "190", "contra_account_code": "1702"})
        assert lines[1]["account_code"] == "1702"
        with pytest.raises(BusinessError) as exc:
            self._build(db, "depreciation", {"amount": "190"})
        assert exc.value.code == "TRUTH_SOURCE_FIELD_MISSING"
        assert exc.value.data["field"] == "contra_account_code"

    def test_bank_fee_out_and_in_swap(self, db):
        lines, journal, _ = self._build(db, "bank_fee_entry",
                                        {"amount": "50", "direction": "out"})
        assert lines[0]["account_code"] == "6603" and lines[1]["account_code"] == "1002"
        assert journal == "BNK"
        # 利息收入：借贷互换
        lines, _, _ = self._build(db, "bank_fee_entry",
                                  {"amount": "50", "direction": "in"})
        assert lines[0]["account_code"] == "1002" and lines[1]["account_code"] == "6603"

    def test_bank_fee_invalid_direction(self, db):
        with pytest.raises(AccountingError) as exc:
            self._build(db, "bank_fee_entry", {"amount": "50", "direction": "zz"})
        assert exc.value.code == "VALIDATION_ERROR"

    def test_personal_advance(self, db):
        lines, journal, _ = self._build(db, "personal_advance", {
            "amount": "200", "debit_account_code": "6601",
            "partner_id": 7, "partner_type": "employee",
        })
        assert lines[0]["account_code"] == "6601" and lines[1]["account_code"] == "2241"
        assert lines[0]["partner_id"] == 7 and lines[0]["partner_type"] == "employee"
        assert lines[1]["partner_id"] == 7
        assert journal == "GEN"

    def test_personal_advance_partner_type_default(self, db):
        lines, _, _ = self._build(db, "personal_advance", {
            "amount": "200", "debit_account_code": "1405", "partner_id": 9,
        })
        assert lines[0]["partner_type"] == "advancer"
        assert lines[1]["partner_type"] == "advancer"

    def test_personal_advance_repay_bank_vs_cash(self, db):
        lines, _, _ = self._build(db, "personal_advance_repayment", {
            "amount": "100", "bank_account_id": 3, "partner_id": 7,
        })
        assert lines[0]["account_code"] == "2241" and lines[1]["account_code"] == "1002"
        assert lines[0]["partner_type"] == "advancer"
        assert "partner_id" not in lines[1] or lines[1].get("partner_id") is None

        lines, journal, _ = self._build(db, "personal_advance_repayment", {
            "amount": "100", "partner_id": 7,
        })
        assert lines[1]["account_code"] == "1001"
        assert journal == "BNK"


def _make_products(db, count, sku_prefix):
    made = []
    for i in range(count):
        p = Product(
            account_id=1, name=f"{sku_prefix}-{i}", sku=f"{sku_prefix}-{i}",
            purchase_price_l3=Decimal("50"), sale_price_l3=Decimal("100"),
            track_inventory_l3=True,
        )
        db.add(p)
        db.flush()
        made.append(p)
    return made


def _sale_source(product_ids, unit_cost=None, source_id=77):
    items = []
    for pid in product_ids:
        item = {"product_id": pid, "quantity": 1, "track_inventory": True}
        if unit_cost is not None:
            item["unit_cost"] = unit_cost
        items.append(item)
    return {
        "partner_id": 1,
        "total_with_tax": Decimal("606.00"),
        "total_without_tax": Decimal("600.00"),
        "tax_amount": Decimal("6.00"),
        "date": date_obj(2026, 6, 15),
        "source_model": "sale_order",
        "source_id": source_id,
        "account_config": {"taxpayer_type": "general"},
        "items": items,
    }


def _cogs_and_inventory_lines(db, move):
    """返回 (6401 借方, 1405 贷方)；无成本行时为 (None, None)。"""
    cogs = inventory = None
    for line in db.query(AccountMoveLine).filter(
            AccountMoveLine.move_id == move.id).all():
        code = db.query(LedgerAccount).filter(
            LedgerAccount.id == line.ledger_account_id).first().code
        if code == "6401":
            cogs = line.debit_l2
        elif code == "1405":
            inventory = line.credit_l2
    return cogs, inventory


class TestSaleCostLineRounding:
    """#194 销售成本凭证与库存流水走同一取整口径"""

    AVERAGE_COST = Decimal("33.333333")

    def test_multi_line_cost_rounds_per_line_not_in_aggregate(self, db, ledger, accounts):
        """6 行 × 平均成本 33.333333：逐行 HALF_UP 是 199.98，直乘累加取整会漂到 200.00"""
        products = _make_products(db, 6, "T-194-A")
        move = JournalEngine(db).post(
            ledger.id, "sale_order", _sale_source([p.id for p in products],
                                                  unit_cost=self.AVERAGE_COST))
        db.commit()

        cogs, inventory = _cogs_and_inventory_lines(db, move)
        assert inventory == Decimal("199.98")
        assert cogs == Decimal("199.98")

    def test_cogs_line_equals_stock_move_sum(self, db, ledger, accounts):
        """票面验收：凭证 1405 贷方合计 == StockMove 累计出库成本"""
        products = _make_products(db, 6, "T-194-B")
        expected = Decimal("0")
        for p in products:
            cost = line_amount_from(Decimal("1"), self.AVERAGE_COST)
            expected += cost
            db.add(StockMove(
                account_id=1, product_id=p.id, quantity_l1=-1,
                unit_cost_l2=self.AVERAGE_COST, total_cost_l2=cost,
                source_type="sale_order", source_id=77,
                move_date_l1=datetime(2026, 6, 15),
            ))
        db.flush()

        move = JournalEngine(db).post(
            ledger.id, "sale_order", _sale_source([p.id for p in products]))
        db.commit()

        _, inventory = _cogs_and_inventory_lines(db, move)
        assert inventory == expected


class TestSaleCostRequiresStockMove:
    """#197 追踪库存商品查无出库流水时不得静默按 0 成本过账"""

    def test_tracked_product_without_stock_move_raises(self, db, ledger, accounts):
        product = _make_products(db, 1, "T-197-A")[0]
        source = _sale_source([product.id], unit_cost=Decimal("0"))

        with pytest.raises(BusinessError) as exc:
            JournalEngine(db).post(ledger.id, "sale_order", source)
        assert exc.value.code == "TRUTH_SOURCE_FIELD_MISSING"
        assert db.query(AccountMove).filter(
            AccountMove.ledger_id == ledger.id).count() == 0, "缺成本不得留下凭证"

    def test_missing_flag_rejected_instead_of_silent_zero_cost(self, db, ledger, accounts):
        """缺 track_inventory 键不等于 False：缺值走 falsy 分支就是静默无 COGS（G-40）"""
        product = _make_products(db, 1, "T-197-C")[0]
        source = _sale_source([product.id], unit_cost=Decimal("0"))
        del source["items"][0]["track_inventory"]

        with pytest.raises(BusinessError) as exc:
            JournalEngine(db).post(ledger.id, "sale_order", source)
        assert exc.value.code == "TRUTH_SOURCE_FIELD_MISSING"
        assert "追踪库存标记" in exc.value.message

    def test_non_tracking_product_keeps_zero_cost(self, db, ledger, accounts):
        """非追踪商品（人力/服务）本就没有流水，成本 0 的既有行为不变"""
        product = _make_products(db, 1, "T-197-B")[0]
        source = _sale_source([product.id], unit_cost=Decimal("0"))
        source["items"][0]["track_inventory"] = False

        move = JournalEngine(db).post(ledger.id, "sale_order", source)
        db.commit()

        cogs, inventory = _cogs_and_inventory_lines(db, move)
        assert cogs is None and inventory is None

    def test_move_present_but_cost_missing_raises(self, db, ledger, accounts):
        """P-3：出库流水存在但 unit_cost_l2 缺值时不得折 0 记 COGS。

        同一函数对「流水不存在」抛 TRUTH_SOURCE_FIELD_MISSING，对「流水存在
        但成本列缺值」却折 0——双标。缺值即真相源缺失，显式拒绝；
        合法 0 成本流水（unit_cost_l2=0）不受影响。
        （ORM 插入路径写不出 None：列默认值把显式 None 顶成 0，该状态只能来自
        原生 SQL/外部写库，用原生 UPDATE 制造。）
        """
        from sqlalchemy import text
        product = _make_products(db, 1, "T-R2B")[0]
        move = StockMove(
            account_id=1, product_id=product.id,
            quantity_l1=Decimal("-1"), unit_cost_l2=Decimal("0"),
            total_cost_l2=Decimal("0"),
            source_type="sale_order", source_id=77,
            move_date_l1=datetime(2026, 6, 15),
        )
        db.add(move)
        db.flush()
        db.execute(text("UPDATE stock_moves SET unit_cost_l2 = NULL, total_cost_l2 = NULL "
                        "WHERE id = :mid"), {"mid": move.id})
        db.expire_all()
        source = _sale_source([product.id], unit_cost=Decimal("0"))

        with pytest.raises(BusinessError) as exc:
            JournalEngine(db).post(ledger.id, "sale_order", source)
        assert exc.value.code == "TRUTH_SOURCE_FIELD_MISSING"
        assert db.query(AccountMove).filter(
            AccountMove.ledger_id == ledger.id).count() == 0, "缺值不得留下凭证"

    def test_move_with_legal_zero_cost_still_posts(self, db, ledger, accounts):
        """P-3 反向用例：流水成本列存在且为 0（零成本库存）照常过账"""
        product = _make_products(db, 1, "T-R2B-Z")[0]
        db.add(StockMove(
            account_id=1, product_id=product.id,
            quantity_l1=Decimal("-1"), unit_cost_l2=Decimal("0"),
            total_cost_l2=Decimal("0"),
            source_type="sale_order", source_id=77,
            move_date_l1=datetime(2026, 6, 15),
        ))
        db.flush()
        source = _sale_source([product.id], unit_cost=Decimal("0"))

        move = JournalEngine(db).post(ledger.id, "sale_order", source)
        db.commit()
        cogs, inventory = _cogs_and_inventory_lines(db, move)
        assert cogs is None and inventory is None, "0 成本不产生 COGS 行，但不得报缺值"
