"""销售凭证与红冲回归 — 自 test_audit_fixes.py 拆分（#120 S-1）

覆盖：
  #10 record_sale 3% 税率覆盖 (P0)
  #11 退货成本回归（移动加权平均法用原始 unit_cost）
  #12 红字发票重复冲红整单 (P0)
  #85 红字发票部分冲红按红字发票日期解析身份
"""
import pytest
from itertools import count
from datetime import datetime, date
from decimal import Decimal

from models import (
    Account, Product, SaleOrder, SaleItem, Inventory, StockMove, Invoice,
)
from models_finance import (
    Ledger, LedgerAccount, AccountMove, AccountMoveLine,
)
from tests.factories import ensure_identity_baseline, seed_sale_outbound
from engine_finance import FinanceEngine
from engine_inventory import InventoryEngine
from finance_integration import CHART_OF_ACCOUNTS
from commands.orders import ReverseInvoice
from enums import OrderStatus, OrderType, PaymentStatus, InvoiceDirection, InvoiceType

_RETURN_SEQ = count(900001)


# ═══════════════════════════════════════════════════════════
# 公共 fixture 与辅助
# ═══════════════════════════════════════════════════════════

@pytest.fixture
def small_scale_account(db):
    """小规模纳税人账本"""
    a = Account(id=1, name="小规模测试", type="company", code="ss-test",
                taxpayer_type_l3="small_scale", urban_tax_rate_tier_l3='city')
    db.add(a)
    db.flush()
    ensure_identity_baseline(db, a)
    db.commit()
    return a


@pytest.fixture
def general_account(db):
    """一般纳税人账本"""
    a = Account(id=2, name="一般纳税人测试", type="company", code="gn-test",
                taxpayer_type_l3="general", urban_tax_rate_tier_l3='city')
    db.add(a)
    db.flush()
    ensure_identity_baseline(db, a)
    db.commit()
    return a


@pytest.fixture
def ledger(db, small_scale_account):
    l = Ledger(id=1, name="小规模账本", type="company", code="ss-test",
               taxpayer_type_l3="small_scale")
    db.add(l)
    db.commit()
    return l


@pytest.fixture
def ledger_general(db, general_account):
    l = Ledger(id=2, name="一般纳税人账本", type="company", code="gn-test",
               taxpayer_type_l3="general")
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
    # 初始库存
    inv = Inventory(account_id=1, product_id=1, quantity_l4=100,
                    average_cost_l4=Decimal("100"), total_value_l4=Decimal("10000"))
    db.add(inv)
    db.flush()
    # AS-03: 库存真相源为 StockMove，必须保留一条期初流水与 Inventory 缓存一致
    db.add(StockMove(
        account_id=1, product_id=1,
        quantity_l1=Decimal("100"), unit_cost_l2=Decimal("100"),
        total_cost_l2=Decimal("10000"), source_type="inventory_adjustment",
        source_id=0, move_date_l1=datetime(2026, 1, 1),
    ))
    db.commit()
    return p


def _make_sale_order(db, account_id=1, customer_id=1, order_id=1,
                     tax_rate=Decimal("0.01"), unit_price=Decimal("200"),
                     quantity=10, unit_cost=Decimal("100")):
    """快速创建已完成的销售单"""
    line_total = (unit_price * quantity).quantize(Decimal("0.01"))
    tax_amount = (line_total * tax_rate).quantize(Decimal("0.01"))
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
    db.commit()
    return so


def _get_line_map(db, move_id):
    """获取凭证分录 {code: {debit, credit}}"""
    lines = db.query(AccountMoveLine).filter(
        AccountMoveLine.move_id == move_id
    ).all()
    result = {}
    for line in lines:
        la = db.query(LedgerAccount).filter(
            LedgerAccount.id == line.ledger_account_id
        ).first()
        if la:
            result[la.code] = {
                "debit": Decimal(str(line.debit_l2)),
                "credit": Decimal(str(line.credit_l2)),
            }
    return result


# ═══════════════════════════════════════════════════════════
# #10: record_sale 3% 税率覆盖 (P0)
# ═══════════════════════════════════════════════════════════

class TestFix10RecordSaleTaxRate:
    """验证小规模纳税人销售凭证税率正确（1% 而非 3%）"""

    @pytest.mark.parametrize("unit_price, quantity, expected_1122, wrong_3pct", [
        pytest.param(Decimal("200"), 10, Decimal("2020.00"), Decimal("2060.00"),
                     id="200x10"),
        pytest.param(Decimal("1000"), 1, Decimal("1010.00"), Decimal("1030.00"),
                     id="1000x1"),
    ])
    def test_small_scale_uses_item_tax_rate_not_3pct(
        self, db, small_scale_account, ledger, full_accts, product,
        unit_price, quantity, expected_1122, wrong_3pct,
    ):
        """小规模销售：item.tax_rate=1% 时按 1% 计销项，不得按 3%。

        两档只有金额与数量不同，断言语义相同；
        第二档额外钉住「不等于 3% 口径的应收」，第一档靠 222103 的精确值已覆盖。
        """
        so = _make_sale_order(
            db, tax_rate=Decimal("0.01"),
            unit_price=unit_price, quantity=quantity,
        )

        fin = FinanceEngine(db, account_id=1)
        seed_sale_outbound(db, so, so.items[0], Decimal("100"))
        fin.record_sale(so)
        db.flush()

        move = db.query(AccountMove).filter(
            AccountMove.source_type == "sale_order",
            AccountMove.source_id == so.id,
        ).first()
        assert move is not None

        codes = _get_line_map(db, move.id)
        revenue = (unit_price * quantity).quantize(Decimal("0.01"))
        tax_1pct = (revenue * Decimal("0.01")).quantize(Decimal("0.01"))

        assert codes["6001"]["credit"] == revenue
        assert codes["222103"]["credit"] == tax_1pct
        assert codes["1122"]["debit"] == expected_1122
        assert codes["1122"]["debit"] != wrong_3pct

    def test_general_taxpayer_unchanged(
        self, db, general_account, ledger_general, product
    ):
        """回归：一般纳税人税率不受影响（13%）"""
        # 为一般纳税人创建科目
        for code, name, atype in CHART_OF_ACCOUNTS:
            la = LedgerAccount(ledger_id=ledger_general.id, code=code, name=name,
                               account_type=atype, is_leaf=True)
            db.add(la)
        db.flush()

        # 一般纳税人的库存和商品
        p = Product(id=2, account_id=2, name="一般纳税人商品", sku="G-001",
                    purchase_price_l3=Decimal("100"), sale_price_l3=Decimal("200"),
                    track_inventory_l3=True)
        db.add(p)
        inv = Inventory(account_id=2, product_id=2, quantity_l4=100,
                        average_cost_l4=Decimal("100"), total_value_l4=Decimal("10000"))
        db.add(inv)
        db.commit()

        so = SaleOrder(
            id=10, account_id=2, order_no="SO-GN-001", customer_id=1,
            order_type=OrderType.RETAIL, payment_status=PaymentStatus.UNPAID,
            status=OrderStatus.COMPLETED, total_price_l1=Decimal("2260.00"),
            tax_amount_l1=Decimal("260.00"),
            sale_date_l1=datetime(2026, 6, 15),
        )
        db.add(so)
        db.flush()
        si = SaleItem(
            order_id=so.id, product_id=2, quantity_l1=10,
            unit_price_l1=Decimal("200"), tax_rate_l1=Decimal("0.13"),
            total_price_l1=Decimal("2000.00"),
        )
        si.set_calculated_cost(Decimal("100"))
        db.add(si)
        db.commit()

        fin = FinanceEngine(db, account_id=2)
        seed_sale_outbound(db, so, so.items[0], Decimal("100"))
        fin.record_sale(so)
        db.flush()

        move = db.query(AccountMove).filter(
            AccountMove.source_type == "sale_order",
            AccountMove.source_id == so.id,
        ).first()
        assert move is not None

        lines = db.query(AccountMoveLine).filter(
            AccountMoveLine.move_id == move.id
        ).all()
        codes = {}
        for line in lines:
            la = db.query(LedgerAccount).filter(
                LedgerAccount.id == line.ledger_account_id,
                LedgerAccount.ledger_id == ledger_general.id,
            ).first()
            if la:
                codes[la.code] = {
                    "debit": Decimal(str(line.debit_l2)),
                    "credit": Decimal(str(line.credit_l2)),
                }

        # 一般纳税人 13% 税率不变
        assert codes["222101"]["credit"] == Decimal("260.00")  # 2000 × 13%
        assert codes["1122"]["debit"] == Decimal("2260.00")    # 2000 + 260


# ═══════════════════════════════════════════════════════════
# #11 回归：退货成本用原始 unit_cost（不应用 average_cost）
# ═══════════════════════════════════════════════════════════

class TestRegression11ReturnCostUsesOriginalUnitCost:
    """验证退货成本使用原始 StockMove.unit_cost（移动加权平均法）"""

    def test_return_uses_original_cost_not_current_average(
        self, db, small_scale_account, ledger, full_accts, product
    ):
        """退货应按原销售时的出库成本冲回"""
        eng = InventoryEngine(db)

        # T1: 出库 10 件，average_cost = 100
        so1 = SaleOrder(
            id=1, account_id=1, order_no="SO-1", customer_id=1,
            order_type=OrderType.RETAIL, payment_status=PaymentStatus.UNPAID,
            status=OrderStatus.COMPLETED, total_price_l1=Decimal("2000"),
            sale_date_l1=datetime(2026, 6, 10),
        )
        db.add(so1)
        db.flush()
        si1 = SaleItem(
            order_id=1, product_id=1, quantity_l1=10,
            unit_price_l1=Decimal("200"), tax_rate_l1=Decimal("0.01"),
            total_price_l1=Decimal("2000"),
        )
        db.add(si1)
        db.commit()

        unit_cost_1 = eng.outbound(
            account_id=1, product_id=1, quantity=10,
            source_type="sale_order", source_id=1,
            move_date=datetime(2026, 6, 10),
        )
        si1.set_calculated_cost(unit_cost_1)
        db.flush()

        original_cost = unit_cost_1  # 100

        # T2: 采购 50 件单价 150，average_cost 变化
        eng.inbound(
            account_id=1, product_id=1, quantity=50,
            unit_price=Decimal("150"),
            source_type="purchase_order", source_id=2,
            move_date=datetime(2026, 6, 12),
        )
        db.flush()

        # 验证 average_cost 已变化
        inv = db.query(Inventory).filter(
            Inventory.account_id == small_scale_account.id, Inventory.product_id == 1
        ).first()
        assert inv.average_cost_l4 != original_cost  # 不再是 100

        # T3: 退货 3 件 — 应用原始 unit_cost
        return_id = next(_RETURN_SEQ)
        eng.reverse(
            account_id=1, product_id=1, quantity=3,
            unit_cost=Decimal("0"),  # 自动从原 StockMove 取
            source_type="sale_order", source_id=1,
            source_id_override=return_id,
        )
        db.flush()

        # 验证红冲流水用了原始成本
        rev_move = db.query(StockMove).filter(
            StockMove.source_type == "sale_order_reversal",
            StockMove.source_id == return_id,
        ).first()
        assert rev_move is not None
        # 成本应为原始出库成本（100），而非当前 average_cost
        # 红冲流水 quantity 和 unit_cost 均为负数，取 abs 比较
        assert abs(rev_move.unit_cost_l2) == original_cost
        # 修复 #12: ref_source_id 应记录原销售单 ID
        assert rev_move.ref_source_id == 1


# ═══════════════════════════════════════════════════════════
# #12: 红字发票重复冲红整单 (P0) — 集成测试
# ═══════════════════════════════════════════════════════════

class TestFix12RedInvoiceNoDoubleReverse:
    """验证部分退货后红字发票冲红不重复冲红整单"""

    def test_red_invoice_after_partial_return_no_double_reverse(
        self, db, small_scale_account, ledger, full_accts, product
    ):
        """部分退货后做红字发票冲红，不应重复冲红整单"""
        # 1. 创建销售单 + 凭证 + 库存出库
        so = _make_sale_order(
            db, order_id=1, tax_rate=Decimal("0.01"),
            unit_price=Decimal("200"), quantity=10,
        )
        fin = FinanceEngine(db, account_id=1)
        eng_inv = InventoryEngine(db)
        for item in so.items:
            uc = eng_inv.outbound(
                account_id=1, product_id=item.product_id,
                quantity=item.quantity_l1,
                source_type="sale_order", source_id=so.id,
            )
            item.set_calculated_cost(uc)
        db.flush()
        fin.record_sale(so)
        db.flush()

        # 2. 部分退货 3 件
        from commands.orders._sale import return_sale_order
        return_sale_order(
            db=db, account_id=1, order_id=1,
            return_date="2026-06-20",
            reason="部分退货测试",
            items=[{"product_id": 1, "quantity": 3}],
            operator="user",
        )
        db.flush()

        # 验证部分退货凭证存在
        sale_return_moves = db.query(AccountMove).filter(
            AccountMove.source_type == "sale_return",
        ).all()
        assert len(sale_return_moves) == 1

        # 3. 创建发票并关联销售单
        invoice = Invoice(
            account_id=1, invoice_no="INV-TEST-001",
            direction=InvoiceDirection.OUT, invoice_type=InvoiceType.ORDINARY,
            tax_rate_l1=Decimal("0.03"),
            amount_without_tax_l1=Decimal("2000"),
            tax_amount_l1=Decimal("60"),
            amount_with_tax_l1=Decimal("2060"),
            issue_date_l1=date(2026, 6, 15),
            counterparty_name="测试客户",
            related_order_type="sale_order",
            related_order_id=1,
        certification_status_l3='n_a',
        change_type_l1='normal',
        is_red_invoice=False,
        review_status_l1='not_required',
        )
        db.add(invoice)
        db.commit()

        # 4. 用户先独立录入红字发票
        red_invoice = Invoice(
            account_id=1, invoice_no="INV-TEST-001-RED",
            direction=InvoiceDirection.OUT, invoice_type=InvoiceType.ORDINARY,
            tax_rate_l1=Decimal("0.03"),
            amount_without_tax_l1=Decimal("-2000"),
            tax_amount_l1=Decimal("-60"),
            amount_with_tax_l1=Decimal("-2060"),
            issue_date_l1=date(2026, 6, 15),
            counterparty_name="测试客户",
            related_order_type="sale_order",
            related_order_id=1,
            is_red_invoice=True,
            related_original_invoice_id=invoice.id,
        certification_status_l3='n_a',
        change_type_l1='normal',
        review_status_l1='not_required',
        )
        db.add(red_invoice)
        db.commit()

        # 5. 红字发票冲红
        rev_cmd = ReverseInvoice(
            account_id=1, original_invoice_id=invoice.id,
            red_invoice_id=red_invoice.id,
            reason="红字发票测试",
        operator="user")
        rev_cmd.account_id = 1
        rev_cmd.operator = "test"
        from commands.orders._invoice import ReverseInvoiceHandler
        rev_handler = ReverseInvoiceHandler()
        result = rev_handler.handle(rev_cmd, db)
        db.flush()

        # 5. 验证：不应有整单冲红凭证
        sale_order_reversals = db.query(AccountMove).filter(
            AccountMove.source_type == "sale_order",
            AccountMove.is_reversal == True,
        ).all()

        # 已有部分退货时，红字发票冲红必须**只冲剩余部分**，不得整单冲红。
        # 原断言写 `<= 1`，会放过「1 条整单冲红」——那正是本用例要防的重复冲红形态。
        # 实测该场景下整单冲红为 0，所以钉死 == 0。
        assert sale_order_reversals == [], (
            f"已有部分退货，不应整单冲红 sale_order，实际 {len(sale_order_reversals)} 条："
            f"{[(m.id, m.name) for m in sale_order_reversals]}"
        )

        # 6. 验证：部分退货凭证保持 sale_return（退货操作合成键）；红字发票
        # 冲红凭证走发票族，source_id=红票 id（#337）
        return_moves = db.query(AccountMove).filter(
            AccountMove.source_type == "sale_return",
        ).all()
        assert len(return_moves) == 1
        red_voucher_moves = db.query(AccountMove).filter(
            AccountMove.source_type == "invoice",
            AccountMove.source_id == red_invoice.id,
        ).all()
        assert len(red_voucher_moves) == 1

    def test_red_invoice_without_partial_return_full_reverse(
        self, db, small_scale_account, ledger, full_accts, product
    ):
        """无部分退货时，红字发票冲红应整单冲红"""
        # 1. 创建销售单 + 凭证 + 库存出库
        so = _make_sale_order(
            db, order_id=2, tax_rate=Decimal("0.01"),
            unit_price=Decimal("200"), quantity=10,
        )
        fin = FinanceEngine(db, account_id=1)
        eng_inv = InventoryEngine(db)
        for item in so.items:
            uc = eng_inv.outbound(
                account_id=1, product_id=item.product_id,
                quantity=item.quantity_l1,
                source_type="sale_order", source_id=so.id,
            )
            item.set_calculated_cost(uc)
        db.flush()
        fin.record_sale(so)
        db.flush()

        # 2. 创建发票
        invoice = Invoice(
            account_id=1, invoice_no="INV-TEST-002",
            direction=InvoiceDirection.OUT, invoice_type=InvoiceType.ORDINARY,
            tax_rate_l1=Decimal("0.03"),
            amount_without_tax_l1=Decimal("2000"),
            tax_amount_l1=Decimal("60"),
            amount_with_tax_l1=Decimal("2060"),
            issue_date_l1=date(2026, 6, 15),
            counterparty_name="测试客户",
            related_order_type="sale_order",
            related_order_id=2,
        certification_status_l3='n_a',
        change_type_l1='normal',
        is_red_invoice=False,
        review_status_l1='not_required',
        )
        db.add(invoice)
        db.commit()

        # 3. 用户先独立录入红字发票
        red_invoice = Invoice(
            account_id=1, invoice_no="INV-TEST-002-RED",
            direction=InvoiceDirection.OUT, invoice_type=InvoiceType.ORDINARY,
            tax_rate_l1=Decimal("0.03"),
            amount_without_tax_l1=Decimal("-2000"),
            tax_amount_l1=Decimal("-60"),
            amount_with_tax_l1=Decimal("-2060"),
            issue_date_l1=date(2026, 6, 15),
            counterparty_name="测试客户",
            related_order_type="sale_order",
            related_order_id=2,
            is_red_invoice=True,
            related_original_invoice_id=invoice.id,
        certification_status_l3='n_a',
        change_type_l1='normal',
        review_status_l1='not_required',
        )
        db.add(red_invoice)
        db.commit()

        # 4. 红字发票冲红（无部分退货）
        rev_cmd = ReverseInvoice(
            account_id=1, original_invoice_id=invoice.id,
            red_invoice_id=red_invoice.id,
            reason="整单红冲测试",
        operator="user")
        rev_cmd.account_id = 1
        rev_cmd.operator = "test"
        from commands.orders._invoice import ReverseInvoiceHandler
        rev_handler = ReverseInvoiceHandler()
        result = rev_handler.handle(rev_cmd, db)
        db.flush()

        # 4. 验证：应有 1 条 sale_order 整单冲红
        sale_order_reversals = db.query(AccountMove).filter(
            AccountMove.source_type == "sale_order",
            AccountMove.is_reversal == True,
        ).all()
        assert len(sale_order_reversals) == 1, \
            f"无部分退货时应整单冲红，期望 1 条，实际 {len(sale_order_reversals)} 条"

        # 5. 验证库存回退
        rev_stock_moves = db.query(StockMove).filter(
            StockMove.source_type == "sale_order_reversal",
            StockMove.source_id == 2,
        ).all()
        assert len(rev_stock_moves) == 1
        assert rev_stock_moves[0].quantity_l1 > 0  # 出库红冲为正


# ═══════════════════════════════════════════════════════════
# #85: 红字发票部分冲红按红字发票日期解析身份
# ═══════════════════════════════════════════════════════════

class TestReverseInvoiceIdentity:
    """部分冲红身份取红字发票日期，不读账本当前类型。"""

    def test_partial_reversal_uses_identity_at_red_invoice_date(
        self, db, small_scale_account, ledger, full_accts, product
    ):
        from services.taxpayer_history import record_type_change

        # 1. 小规模期间销售 + 凭证 + 库存出库
        so = _make_sale_order(
            db, order_id=3, tax_rate=Decimal("0.01"),
            unit_price=Decimal("200"), quantity=10,
        )
        eng_inv = InventoryEngine(db)
        for item in so.items:
            uc = eng_inv.outbound(
                account_id=1, product_id=item.product_id,
                quantity=item.quantity_l1,
                source_type="sale_order", source_id=so.id,
            )
            item.set_calculated_cost(uc)
        db.flush()
        FinanceEngine(db, account_id=1).record_sale(so)
        db.flush()

        # 2. 先部分退货 3 件（6/18，仍为小规模）
        from commands.orders._sale import return_sale_order
        return_sale_order(
            db=db, account_id=1, order_id=so.id, return_date="2026-06-18",
            reason="部分退货测试", items=[{"product_id": 1, "quantity": 3}],
            operator="user",
        )
        db.flush()

        # 3. 6/20 起登记为一般纳税人，账本当前类型变为 general
        record_type_change(
            db, small_scale_account, "general",
            effective_date=date(2026, 6, 20), basis="测试：6/20 起一般纳税人")
        db.flush()
        assert small_scale_account.taxpayer_type_l3 == "general"

        # 4. 红字发票日期 6/15，早于切换日
        invoice = Invoice(
            account_id=1, invoice_no="INV-TEST-003",
            direction=InvoiceDirection.OUT, invoice_type=InvoiceType.ORDINARY,
            tax_rate_l1=Decimal("0.01"),
            amount_without_tax_l1=Decimal("2000"),
            tax_amount_l1=Decimal("20"),
            amount_with_tax_l1=Decimal("2020"),
            issue_date_l1=date(2026, 6, 15),
            counterparty_name="测试客户",
            related_order_type="sale_order",
            related_order_id=so.id,
        certification_status_l3='n_a',
        change_type_l1='normal',
        is_red_invoice=False,
        review_status_l1='not_required',
        )
        db.add(invoice)
        db.commit()
        red_invoice = Invoice(
            account_id=1, invoice_no="INV-TEST-003-RED",
            direction=InvoiceDirection.OUT, invoice_type=InvoiceType.ORDINARY,
            tax_rate_l1=Decimal("0.01"),
            amount_without_tax_l1=Decimal("-2000"),
            tax_amount_l1=Decimal("-20"),
            amount_with_tax_l1=Decimal("-2020"),
            issue_date_l1=date(2026, 6, 15),
            counterparty_name="测试客户",
            related_order_type="sale_order",
            related_order_id=so.id,
            is_red_invoice=True,
            related_original_invoice_id=invoice.id,
        certification_status_l3='n_a',
        change_type_l1='normal',
        review_status_l1='not_required',
        )
        db.add(red_invoice)
        db.commit()

        # 5. 红字发票冲红剩余 7 件
        rev_cmd = ReverseInvoice(
            account_id=1, original_invoice_id=invoice.id,
            red_invoice_id=red_invoice.id, reason="红字发票身份测试", operator="user")
        rev_cmd.account_id = 1
        rev_cmd.operator = "test"
        from commands.orders._invoice import ReverseInvoiceHandler
        ReverseInvoiceHandler().handle(rev_cmd, db)
        db.flush()

        # 部分退货凭证保持 sale_return（退货操作合成键）；红票级联凭证走发票族，
        # source_id=红票 id（#337）
        return_moves = db.query(AccountMove).filter(
            AccountMove.source_type == "sale_return",
        ).all()
        assert len(return_moves) == 1
        cascade_moves = db.query(AccountMove).filter(
            AccountMove.source_type == "invoice",
            AccountMove.source_id == red_invoice.id,
        ).order_by(AccountMove.id.asc()).all()
        assert len(cascade_moves) == 1
        codes = _get_line_map(db, cascade_moves[-1].id)
        assert codes["222103"]["debit"] > 0
        assert "222101" not in codes
