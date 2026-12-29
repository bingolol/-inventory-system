"""InvoiceLinkage 单元测试 — 单一真相源派生查询

测试 crud/invoice_linkage.py 的 4 个公共函数：
- has_invoice: 单条派生查询
- bulk_has_invoice: 批量派生查询
- list_invoices: 关联发票列表
- validate_link_target: 防孤儿校验
"""
import pytest
from decimal import Decimal
from helpers import FIXED_DATE

import models
from crud.invoice_linkage import has_invoice, bulk_has_invoice, list_invoices, validate_link_target
from errors import BusinessError


@pytest.fixture
def seed_data(db):
    """创建测试基础数据：账本 + 销售单 + 采购单 + 费用"""
    account = models.Account(id=1, name="测试账本", type="company", code="test", taxpayer_type_l3="small_scale", urban_tax_rate_tier_l3='city')
    db.add(account)

    sale = models.SaleOrder(id=100, account_id=1, order_no="SO-001", total_price_l1=Decimal("1000"), sale_date_l1=FIXED_DATE, order_type='retail', payment_status='unpaid')
    purchase = models.PurchaseOrder(id=200, account_id=1, order_no="PO-001", total_price_l1=Decimal("500"), purchase_date_l1=FIXED_DATE, order_type='retail', payment_method='company', payment_status='unpaid')
    expense = models.Expense(id=300, account_id=1, category="房租", amount_l1=Decimal("2000"), expense_date_l1=FIXED_DATE, functional_category='管理费用', payment_method='company', payment_status='unpaid')
    db.add_all([sale, purchase, expense])
    db.flush()
    return {"sale_id": 100, "purchase_id": 200, "expense_id": 300}


def _add_invoice(db, invoice_no, *, direction, tax_rate, amount_without_tax,
                 tax_amount, amount_with_tax, counterparty, order_type, order_id):
    """本文件共用的发票构造：只动差异字段，必填真相源列统一显式给值。"""
    db.add(models.Invoice(
        account_id=1, invoice_no=invoice_no, direction=direction, invoice_type="ordinary",
        tax_rate_l1=Decimal(tax_rate), amount_without_tax_l1=Decimal(amount_without_tax),
        tax_amount_l1=Decimal(tax_amount), amount_with_tax_l1=Decimal(amount_with_tax),
        counterparty_name=counterparty, issue_date_l1=FIXED_DATE,
        related_order_type=order_type, related_order_id=order_id,
        certification_status_l3='n_a',
        change_type_l1='normal',
        is_red_invoice=False,
        review_status_l1='not_required',
    ))
    db.flush()


def _count_sql(db, call):
    """执行 call()，返回 (返回值, 期间执行的 SQL 条数)。"""
    from sqlalchemy import event

    engine = db.get_bind()
    counter = {"n": 0}

    def _before(conn, cursor, statement, parameters, context, executemany):
        counter["n"] += 1

    event.listen(engine, "before_cursor_execute", _before)
    try:
        result = call()
    finally:
        event.remove(engine, "before_cursor_execute", _before)
    return result, counter["n"]


class TestHasInvoice:
    def test_no_invoice_returns_false(self, db, seed_data):
        assert has_invoice(db, 1, "sale_order", 100) is False

    def test_with_invoice_returns_true(self, db, seed_data):
        _add_invoice(db, "INV-001", direction="out", tax_rate="0.13",
                     amount_without_tax="1000", tax_amount="130", amount_with_tax="1130",
                     counterparty="客户A", order_type="sale_order", order_id=100)
        assert has_invoice(db, 1, "sale_order", 100) is True

    def test_different_type_returns_false(self, db, seed_data):
        _add_invoice(db, "INV-002", direction="out", tax_rate="0.13",
                     amount_without_tax="1000", tax_amount="130", amount_with_tax="1130",
                     counterparty="客户A", order_type="sale_order", order_id=100)
        assert has_invoice(db, 1, "purchase_order", 100) is False

    def test_invalid_type_returns_false(self, db, seed_data):
        """非法类型必须走早退分支：返回 False 且**不查库**。

        只断返回值时，删掉 `order_type not in VALID_ORDER_TYPES` 守卫
        断言仍绿（EXISTS 无匹配也返回 False）；这里用 SQL 事件计数
        证明早退真的没执行查询。
        """
        assert _count_sql(db, lambda: has_invoice(db, 1, "invalid_type", 100)) == (False, 0)

    def test_expense_has_invoice(self, db, seed_data):
        _add_invoice(db, "INV-003", direction="in", tax_rate="0.06",
                     amount_without_tax="2000", tax_amount="120", amount_with_tax="2120",
                     counterparty="房东", order_type="expense", order_id=300)
        assert has_invoice(db, 1, "expense", 300) is True


class TestBulkHasInvoice:
    @pytest.mark.parametrize("ids", [
        pytest.param([], id="空列表-走not ids早退"),
        pytest.param([100], id="有 id 但无发票-走查询路径"),
    ])
    def test_empty_result_cases(self, db, seed_data, ids):
        """批量查发票关联：空列表与「有 id 但没发票」都返回空集合。

        两档走不同分支（`not ids` 早退 vs 真正查库），所以不能只留一档。
        """
        assert bulk_has_invoice(db, 1, "sale_order", ids) == set()

    def test_returns_correct_ids(self, db, seed_data):
        sale2 = models.SaleOrder(id=101, account_id=1, order_no="SO-002", total_price_l1=Decimal("500"), sale_date_l1=FIXED_DATE, order_type='retail', payment_status='unpaid')
        db.add(sale2)
        db.flush()

        _add_invoice(db, "INV-004", direction="out", tax_rate="0.13",
                     amount_without_tax="1000", tax_amount="130", amount_with_tax="1130",
                     counterparty="客户A", order_type="sale_order", order_id=100)

        result = bulk_has_invoice(db, 1, "sale_order", [100, 101])
        assert result == {100}

    def test_invalid_type_returns_empty(self, db, seed_data):
        """非法类型必须走早退分支：返回空集且**不查库**（理由同上）。"""
        assert _count_sql(db, lambda: bulk_has_invoice(db, 1, "invalid_type", [100])) == (set(), 0)


class TestListInvoices:
    def test_no_invoices_returns_empty(self, db, seed_data):
        assert list_invoices(db, 1, "sale_order", 100) == []

    def test_returns_related_invoices(self, db, seed_data):
        _add_invoice(db, "INV-005", direction="out", tax_rate="0.13",
                     amount_without_tax="1000", tax_amount="130", amount_with_tax="1130",
                     counterparty="客户A", order_type="sale_order", order_id=100)

        result = list_invoices(db, 1, "sale_order", 100)
        assert len(result) == 1
        assert result[0].invoice_no == "INV-005"


class TestValidateLinkTarget:
    def test_valid_target_passes(self, db, seed_data):
        assert validate_link_target(db, 1, "sale_order", 100) is None

    def test_nonexistent_target_raises(self, db, seed_data):
        with pytest.raises(BusinessError) as exc:
            validate_link_target(db, 1, "sale_order", 999)
        assert exc.value.code.name == "ORDER_NOT_FOUND"

    def test_invalid_type_raises(self, db, seed_data):
        with pytest.raises(BusinessError) as exc:
            validate_link_target(db, 1, "invalid_type", 100)
        # 专用错误码 + 中文单据名清单，不再吐 Python 集合字面量（#144）
        assert exc.value.code.name == "INVOICE_LINK_ORDER_TYPE_INVALID"
        assert "销售订单、采购订单、费用记录、固定资产" in exc.value.message
        assert "[" not in exc.value.message

    def test_only_an_absent_pair_means_no_link(self, db, seed_data):
        assert validate_link_target(db, 1, None, None) is None
        for invalid in ("", None):
            with pytest.raises(BusinessError) as exc:
                validate_link_target(db, 1, invalid, 100)
            assert exc.value.code.name == "INVOICE_LINK_ORDER_TYPE_INVALID"
        with pytest.raises(BusinessError) as exc:
            validate_link_target(db, 1, "sale_order", 0)
        assert exc.value.code.name == "ORDER_NOT_FOUND"
