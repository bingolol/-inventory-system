"""税计提回归 — 自 test_audit_fixes.py 拆分（#120 S-1）

覆盖：
  #1  月结所得税补提失效 (P1)
  #4  小规模免税规则错乱 (P1，含 H-5 空转断言修复)
"""
import pytest
from datetime import datetime, date
from decimal import Decimal

from models import Account, Product, Invoice
from models_finance import Ledger, LedgerAccount, AccountMove, AccountMoveLine
from tests.factories import ensure_identity_baseline, seed_qualification_fact
from engine_finance import FinanceEngine
from tests.factories import seed_sale_outbound
from test_support.period_source import explicit_test_period_id
from engine_tax import TaxAccrualEngine
from errors import BusinessError, ErrorCode
from finance_integration import CHART_OF_ACCOUNTS
from enums import InvoiceDirection, InvoiceType, OrderType, PaymentStatus, OrderStatus


# ═══════════════════════════════════════════════════════════
# 公共 fixture 与辅助
# ═══════════════════════════════════════════════════════════

@pytest.fixture
def small_scale_account(db):
    """小规模纳税人账本

    小微资格事实齐备（2026 Q2 预缴口径已核实符合）：本文件的判据是月结补提与
    免税结转，属期无资格事实会被所得税资格闸（P0-2 接线后按待核）阻断计提。
    """
    a = Account(id=1, name="小规模测试", type="company", code="ss-test",
                taxpayer_type_l3="small_scale", urban_tax_rate_tier_l3='city')
    db.add(a)
    db.flush()
    ensure_identity_baseline(db, a)
    seed_qualification_fact(db, a.id, caliber="prepayment", year=2026, quarter=2,
                            employee_count=10)
    db.commit()
    return a


@pytest.fixture
def ledger(db, small_scale_account):
    l = Ledger(id=1, account_uid=small_scale_account.ledger_uid, name="小规模账本", type="company", code="ss-test",
               taxpayer_type_l3="small_scale")
    db.add(l)
    db.commit()
    return l


@pytest.fixture
def full_accts(db, ledger):
    """创建全部科目（含 1901 待处理财产损溢）"""
    result = {}
    for code, name, atype in CHART_OF_ACCOUNTS:
        la = LedgerAccount(ledger_id=ledger.id, code=code, name=name,
                           account_type=atype, is_leaf=True)
        db.add(la)
        db.flush()
        result[code] = la
    db.commit()
    return result


@pytest.fixture
def product(db, small_scale_account):
    p = Product(id=1, account_id=1, name="测试商品", sku="T-001",
                purchase_price_l3=Decimal("100"), sale_price_l3=Decimal("200"),
                track_inventory_l3=True)
    db.add(p)
    db.flush()
    db.commit()
    return p


def _make_sale_order(db, account_id=1, customer_id=1, order_id=1,
                     tax_rate=Decimal("0.01"), unit_price=Decimal("200"),
                     quantity=10, unit_cost=Decimal("100")):
    """快速创建已完成的销售单"""
    line_total = (unit_price * quantity).quantize(Decimal("0.01"))
    tax_amount = (line_total * tax_rate).quantize(Decimal("0.01"))
    from models import SaleOrder, SaleItem
    so = SaleOrder(
        id=order_id, account_id=account_id, order_no=f"SO-TEST-{order_id}",
        customer_id=customer_id, order_type=OrderType.RETAIL,
        payment_status=PaymentStatus.UNPAID, status=OrderStatus.COMPLETED,
        total_price_l1=line_total + tax_amount,
        tax_amount_l1=tax_amount,
        sale_date_l1=datetime(2026, 6, 15),
    )
    db.add(so)
    db.flush()
    si = SaleItem(
        order_id=so.id, product_id=1, quantity_l1=quantity,
        unit_price_l1=unit_price, tax_rate_l1=tax_rate,
        total_price_l1=(unit_price * quantity).quantize(Decimal("0.01")),
    )
    si.set_calculated_cost(unit_cost)
    db.add(si)
    seed_sale_outbound(db, so, si, unit_cost)
    db.commit()
    return so


# ═══════════════════════════════════════════════════════════
# #1: 月结所得税补提失效 (P1)
# ═══════════════════════════════════════════════════════════

class TestFix1MonthlyCloseSupplement:
    """验证月结可以补提所得税差额"""

    def test_income_tax_supplement_after_initial_close(
        self, db, small_scale_account, ledger, full_accts, product
    ):
        """首次月结后利润变动，第二次月结应补提差额"""
        # 先创建一笔销售（有利润）
        so = _make_sale_order(
            db, tax_rate=Decimal("0.01"),
            unit_price=Decimal("200"), quantity=10,
        )
        fin = FinanceEngine(db, account_id=1)
        fin.record_sale(so)
        db.flush()

        # 第一次月结：源期已明确，且错日期/无源不允许写任何凭证。
        engine = TaxAccrualEngine(db)
        source_period_id = explicit_test_period_id(db, 1, "2026-06")
        wrong_period_id = explicit_test_period_id(db, 1, "2026-07")
        before = (db.query(AccountMove).count(), db.query(AccountMoveLine).count())
        for wrong in (None, wrong_period_id):
            with pytest.raises(BusinessError) as rejected:
                engine.execute(account_id=1, period="2026-06", is_prior_year=False, account_period_id=wrong)
            assert rejected.value.code is ErrorCode.DATA_INTEGRITY_ERROR
            assert (db.query(AccountMove).count(), db.query(AccountMoveLine).count()) == before
        result1 = engine.execute(account_id=1, period="2026-06", is_prior_year=False, account_period_id=source_period_id)
        db.flush()

        # 首次应计提所得税
        assert result1["status"] == "ok"
        assert result1["target_income_tax"] > 0

        # 再创建一笔销售（增加利润）
        from models import SaleOrder, SaleItem
        so2 = SaleOrder(
            id=2, account_id=1, order_no="SO-TEST-002", customer_id=1,
            order_type=OrderType.RETAIL, payment_status=PaymentStatus.UNPAID,
            status=OrderStatus.COMPLETED, total_price_l1=Decimal("5000.00"),
            sale_date_l1=datetime(2026, 6, 20),
        )
        db.add(so2)
        db.flush()
        si2 = SaleItem(
            order_id=so2.id, product_id=1, quantity_l1=25,
            unit_price_l1=Decimal("200"), tax_rate_l1=Decimal("0.01"),
            total_price_l1=Decimal("5000.00"),
        )
        si2.set_calculated_cost(Decimal("100"))
        db.add(si2)
        seed_sale_outbound(db, so2, si2, Decimal("100"))
        db.commit()
        fin.record_sale(so2)
        db.flush()

        # 第二次月结 — 应补提差额（修复后）
        result2 = engine.execute(account_id=1, period="2026-06", is_prior_year=False, account_period_id=explicit_test_period_id(db, 1, "2026-06"))
        db.flush()

        # 修复后：第二次也应成功，且必须**真的补提差额**。
        # 原断言只写 `>=`：target 相等（差额没补）也绿，等于没验「补提」。
        assert result2["status"] == "ok"
        assert result2["target_income_tax"] > result1["target_income_tax"], (
            f"利润增加后目标应上调：{result1['target_income_tax']} → "
            f"{result2['target_income_tax']}")
        # 差额必须落成凭证：tax_income 计提凭证的累计金额 == 新目标
        posted_moves = db.query(AccountMove).filter(
            AccountMove.source_type == "tax_income",
            AccountMove.is_reversal == False,
        ).all()
        # 差额必须落成凭证：tax_income 计提凭证的借方合计 == 新目标
        posted_moves = db.query(AccountMove).filter(
            AccountMove.source_type == "tax_income",
            AccountMove.is_reversal == False,
        ).all()
        assert posted_moves, "第二次月结应补提所得税凭证"
        accrued = sum(
            (line.debit_l2 or Decimal("0"))
            for move in posted_moves
            for line in db.query(AccountMoveLine).filter(
                AccountMoveLine.move_id == move.id).all()
        )
        assert Decimal(str(accrued)).quantize(Decimal("0.01")) == \
            Decimal(str(result2["target_income_tax"])).quantize(Decimal("0.01")), (
                f"累计计提借方 {accrued} 应等于新目标 {result2['target_income_tax']}")


# ═══════════════════════════════════════════════════════════
# #4: 小规模免税规则错乱 (P1)
# ═══════════════════════════════════════════════════════════

class TestFix4SmallScaleExemption:
    """验证小规模免税区分普票和专票"""

    def test_exemption_separates_ordinary_and_special(
        self, db, small_scale_account, ledger, full_accts, product
    ):
        """季度≤30万：普票1%销项税转出免税，专票1%留缴"""
        # 创建销售（产生销项税，按1%记账）
        so = _make_sale_order(
            db, tax_rate=Decimal("0.01"),
            unit_price=Decimal("200"), quantity=10,
        )
        fin = FinanceEngine(db, account_id=1)
        fin.record_sale(so)
        db.flush()

        # 创建发票记录（普票 + 专票）
        ordinary_inv = Invoice(
            account_id=1, invoice_no="INV-ORD-001",
            direction=InvoiceDirection.OUT, invoice_type=InvoiceType.ORDINARY,
            tax_rate_l1=Decimal("0.01"), amount_without_tax_l1=Decimal("1500"),
            tax_amount_l1=Decimal("15"), amount_with_tax_l1=Decimal("1515"),
            issue_date_l1=date(2026, 6, 10), counterparty_name="客户A",
        certification_status_l3='n_a',
        change_type_l1='normal',
        is_red_invoice=False,
        review_status_l1='not_required',
        )
        special_inv = Invoice(
            account_id=1, invoice_no="INV-SPC-001",
            direction=InvoiceDirection.OUT, invoice_type=InvoiceType.SPECIAL,
            tax_rate_l1=Decimal("0.01"), amount_without_tax_l1=Decimal("500"),
            tax_amount_l1=Decimal("5"), amount_with_tax_l1=Decimal("505"),
            issue_date_l1=date(2026, 6, 15), counterparty_name="客户B",
        certification_status_l3='n_a',
        change_type_l1='normal',
        is_red_invoice=False,
        review_status_l1='not_required',
        )
        db.add(ordinary_inv)
        db.add(special_inv)
        db.commit()

        # 月结（6月是季度末月）
        engine = TaxAccrualEngine(db)
        result = engine.execute(account_id=1, period="2026-06", is_prior_year=False, account_period_id=explicit_test_period_id(db, 1, "2026-06"))
        db.flush()

        assert result["status"] == "ok"
        # 验证减免凭证存在（H-5 修复：原两层 if 使断言可能空转通过、零校验）
        exemption_moves = db.query(AccountMove).filter(
            AccountMove.ledger_id == ledger.id,
            AccountMove.source_type == "vat_exemption",
        ).all()
        assert exemption_moves, "季度末应产生减免结转凭证（vat_exemption）"
        assert all(move.account_period_id == explicit_test_period_id(db, 1, "2026-06")
                   for move in exemption_moves)
        lines_map = {}
        from models_finance import LedgerAccount as LA, AccountMoveLine as AML
        for line in db.query(AML).filter(AML.move_id == exemption_moves[0].id).all():
            la = db.query(LA).filter(LA.id == line.ledger_account_id).first()
            if la:
                lines_map[la.code] = line
        assert "222103" in lines_map, "减免凭证应包含 222103 销项税额转出分录"
        exemption_amt = Decimal(str(lines_map["222103"].debit_l2))
        # 只转出普票 1% 部分（1500 × 1% = 15），专票 5 留缴。
        # 原来只断 `> 0` 与 `<= 20` 的区间：转出全额 20（专票也一起转）
        # 同样通过，「专票留缴」这条业务规则没被钉住。
        assert exemption_amt == Decimal("15.00"), (
            f"减免转出应为普票部分 15.00（专票 5 留缴），实际 {exemption_amt}")
        # 这条减免凭证里 222103 只有借方（转出），贷方为 0；
        # 专票 5 是否留缴由上面的 15.00 精确值证明（全额转出会是 20）。
        assert Decimal(str(lines_map["222103"].credit_l2)) == Decimal("0"), (
            lines_map["222103"].credit_l2)

    def test_income_tax_base_includes_same_month_vat_exemption(
        self, db, small_scale_account, ledger, full_accts, product
    ):
        """季度末月减免结转（贷 6301 营业外收入）须计入同期所得税税基"""
        so = _make_sale_order(
            db, tax_rate=Decimal("0.01"),
            unit_price=Decimal("200"), quantity=10,
        )
        FinanceEngine(db, account_id=1).record_sale(so)
        db.add(Invoice(
            account_id=1, invoice_no="INV-ORD-002",
            direction=InvoiceDirection.OUT, invoice_type=InvoiceType.ORDINARY,
            tax_rate_l1=Decimal("0.01"), amount_without_tax_l1=Decimal("2000"),
            tax_amount_l1=Decimal("20"), amount_with_tax_l1=Decimal("2020"),
            issue_date_l1=date(2026, 6, 10), counterparty_name="客户A",
            certification_status_l3='n_a', change_type_l1='normal',
            is_red_invoice=False, review_status_l1='not_required',
        ))
        db.commit()

        result = TaxAccrualEngine(db).execute(account_id=1, period="2026-06", is_prior_year=False, account_period_id=explicit_test_period_id(db, 1, "2026-06"))
        db.flush()

        # 收入 2000 - 成本 1000 + 普票减免转入营业外收入 20 = 1020；小型微利实际税负 5% → 51.00
        assert result["status"] == "ok"
        assert Decimal(str(result["cumulative_profit"])).quantize(Decimal("0.01")) == Decimal("1020.00")
        assert Decimal(str(result["target_income_tax"])).quantize(Decimal("0.01")) == Decimal("51.00")
