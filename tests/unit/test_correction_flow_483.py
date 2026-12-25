"""#483 更正流程：追溯视图与正式接口映射纯函数单元测试。"""
from datetime import date

from operation_result import EntityType
from services.correction_flow import (
    DATE_RULE_ORIGINAL,
    DATE_RULE_USER,
    _formal_interfaces_for,
    _month_range_keys,
    _month_start,
    _normalize_trace,
)


def _doc(kind, doc_id, *, kind_label="原单", no=None, date_str="2026-06-20",
         route="/funds/transactions", lines=None, found=True):
    return {
        "kind": kind,
        "kind_label": kind_label,
        "id": doc_id,
        "no": no if no is not None else f"{kind_label} #{doc_id}",
        "found": found,
        "date": date_str,
        "status": None,
        "status_label": None,
        "route": route if found else None,
        "route_label": f"{kind_label} #{doc_id}" if found else "未找到",
        "lines": list(lines or []),
    }


def _voucher(move_id=12, *, name="记-1", is_reversal=False):
    return {
        "kind": "voucher",
        "id": move_id,
        "name": name,
        "date": "2026-06-20",
        "state": "posted",
        "is_reversal": is_reversal,
        "source_type": EntityType.RECEIPT.value,
        "source_id": 5,
        "debit_total": "202.00",
        "credit_total": "202.00",
        "account_codes": ["1002", "1122"],
    }


def _anomaly(**overrides):
    base = {
        "key": "funds:receipt_voucher:receipt:5",
        "section": "funds",
        "category": "receipt_voucher",
        "category_label": "收款生效凭证金额",
        "root_cause": "receipt_voucher_active_after_reversal",
        "root_cause_label": "收款已冲销（存在红冲记录），但原收款凭证仍生效",
        "status": "active",
        "first_anomaly_month": "2026-06",
        "first_anomaly_date": "2026-06-20",
        "corrected_in_month": None,
        "source_document": _doc(EntityType.RECEIPT.value, 5, kind_label="收款记录"),
        "first_anomaly": {
            "expected_value": "0.00",
            "actual_value": "202.00",
            "actual_display": "202.00",
            "missing_actual": False,
            "difference_amount": "202.00",
            "difference_direction": "overstated",
            "difference_direction_label": "多计",
            "earliest_date": "2026-06-20",
            "related_transactions": [],
            "related_vouchers": [_voucher()],
            "handling_entry": {
                "label": "收款记录",
                "note": "只读核对不自动更正；请从原单入口核实后按正式业务接口处理。",
                "entries": [{"label": "查看收款 #5", "route": "/funds/transactions"}],
            },
        },
        "months": [{
            "month": "2026-06",
            "lifecycle": "new",
            "difference_amount": "202.00",
            "difference_direction": "overstated",
        }],
    }
    base.update(overrides)
    return base


def test_月份区间展开含首尾():
    assert _month_start("2026-06") == date(2026, 6, 1)
    assert _month_range_keys("2026-06", "2026-08") == ["2026-06", "2026-07", "2026-08"]
    assert _month_range_keys("2026-12", "2027-02") == ["2026-12", "2027-01", "2027-02"]


def test_追溯原单凭证_无明细行与非流水维度如实标注():
    trace = _normalize_trace(_anomaly())

    assert trace["source_document"]["found"] is True
    assert trace["source_document"]["kind"] == EntityType.RECEIPT.value
    assert trace["source_document"]["route"] == "/funds/transactions"
    assert trace["lines"] == {"items": [], "status": "not_applicable"}
    assert trace["transactions"] == {"items": [], "status": "not_recorded"}
    assert trace["vouchers"]["status"] == "found"
    voucher = trace["vouchers"]["items"][0]
    assert voucher["id"] == 12
    assert voucher["found"] is True
    assert voucher["route"] == "/finance/books?tab=journal&move_id=12"
    assert voucher["route_label"] == "凭证 #12（记-1）"
    assert trace["missing"] == []
    assert trace["complete"] is True


def test_追溯缺失凭证明确标未找到且不发假链接():
    anomaly = _anomaly(
        key="funds:cash_flow_voucher_missing:bank_entry:9",
        category="cash_flow_voucher_missing",
        category_label="现金流缺凭证",
        root_cause="cash_flow_voucher_missing",
        root_cause_label="已确认分类的流水未找到对应已过账凭证",
        source_document=_doc(
            EntityType.BANK_ENTRY.value, 9, kind_label="银行流水",
            route="/bank-accounts"),
        first_anomaly={
            "expected_value": "-202.00",
            "actual_value": None,
            "actual_display": "未找到",
            "missing_actual": True,
            "difference_amount": "202.00",
            "difference_direction": "overstated",
            "difference_direction_label": "多计",
            "earliest_date": "2026-06-20",
            "related_transactions": [{
                "kind": "bank_transaction",
                "id": 9,
                "found": True,
                "date": "2026-06-20",
                "direction": "outflow",
                "amount": "202.00",
                "signed_amount": "-202.00",
            }],
            "related_vouchers": [],
            "handling_entry": {
                "label": "银行流水",
                "note": "只读核对不自动更正；请从原单入口核实后按正式业务接口处理。",
                "entries": [{"label": "查看银行流水 #9", "route": "/bank-accounts"}],
            },
        },
    )

    trace = _normalize_trace(anomaly)

    assert trace["transactions"]["status"] == "found"
    txn = trace["transactions"]["items"][0]
    assert txn["id"] == 9
    assert txn["found"] is True
    assert txn["route"] == "/bank-accounts"
    assert trace["vouchers"] == {"items": [], "status": "missing"}
    assert len(trace["missing"]) == 1
    missing = trace["missing"][0]
    assert missing["kind"] == "voucher"
    assert missing["label"] == "应有凭证"
    assert missing["status"] == "未找到"
    assert "route" not in missing
    assert trace["complete"] is False


def test_追溯原单明细行带行号():
    lines = [
        {"product_id": 1, "product_name": "甲", "quantity": "1",
         "unit_price": "202.00", "total_price": "202.00"},
        {"product_id": 2, "product_name": "乙", "quantity": "2",
         "unit_price": "50.00", "total_price": "100.00"},
    ]
    anomaly = _anomaly(
        key="orders:sale_order_qty:sale_order:8",
        section="orders",
        category="sale_order_qty",
        root_cause="sale_order_qty_mismatch",
        source_document=_doc(
            EntityType.SALE_ORDER.value, 8, kind_label="销售单",
            route="/sales", lines=lines),
        first_anomaly={
            "expected_value": "1",
            "actual_value": "2",
            "actual_display": "2",
            "missing_actual": False,
            "difference_amount": "1",
            "difference_direction": "overstated",
            "difference_direction_label": "多计",
            "earliest_date": "2026-06-10",
            "related_transactions": [{
                "kind": "stock_move", "id": 30, "found": True,
                "date": "2026-06-10", "quantity": "2",
            }],
            "related_vouchers": [],
            "handling_entry": {
                "label": "销售单",
                "note": "只读核对不自动更正；请从原单入口核实后按正式业务接口处理。",
                "entries": [{"label": "查看销售单 #8", "route": "/sales"}],
            },
        },
    )

    trace = _normalize_trace(anomaly)

    assert trace["lines"]["status"] == "found"
    assert [row["line_no"] for row in trace["lines"]["items"]] == [1, 2]
    assert trace["lines"]["items"][0]["product_name"] == "甲"
    assert trace["transactions"]["status"] == "found"
    assert trace["transactions"]["items"][0]["route"] == "/inventory-goods?tab=inventory"
    assert trace["vouchers"]["status"] == "not_recorded"
    assert trace["complete"] is True


def test_原单未找到时追溯标未找到且无假链接():
    anomaly = _anomaly(
        source_document=_doc(
            EntityType.RECEIPT.value, None, kind_label="收款记录", found=False),
        first_anomaly={
            "expected_value": "0.00",
            "actual_value": "202.00",
            "actual_display": "202.00",
            "missing_actual": False,
            "difference_amount": "202.00",
            "difference_direction": "overstated",
            "difference_direction_label": "多计",
            "earliest_date": None,
            "related_transactions": [],
            "related_vouchers": [],
            "handling_entry": {
                "label": "收款记录",
                "note": "只读核对不自动更正；请从原单入口核实后按正式业务接口处理。",
                "entries": [],
            },
        },
    )

    trace = _normalize_trace(anomaly)

    assert trace["source_document"]["found"] is False
    assert trace["source_document"]["route"] is None
    assert trace["source_document"]["route_label"] == "未找到"
    kinds = [entry["kind"] for entry in trace["missing"]]
    assert "source_document" in kinds
    assert trace["complete"] is False


def test_正式接口映射_收款已冲销走凭证冲红():
    anomaly = _anomaly()

    normal = _formal_interfaces_for(anomaly, already_reversed=False)
    assert len(normal) == 1
    assert normal[0]["available"] is True
    assert normal[0]["kind"] == "receipt_reverse"
    assert normal[0]["method"] == "POST"
    assert normal[0]["path"] == "/api/receipts/{receipt_id}/reverse"
    assert normal[0]["resolved_path"] == "/api/receipts/5/reverse"
    assert normal[0]["date_rule"] == DATE_RULE_ORIGINAL
    assert normal[0]["requires_confirmation"] is True
    assert normal[0]["preserves_original"] is True
    assert normal[0]["audit_logged"] is True

    reversed_interfaces = _formal_interfaces_for(
        anomaly, already_reversed=True,
        voucher_targets=[{"move_id": 12, "name": "记-1"}])
    assert len(reversed_interfaces) == 1
    iface = reversed_interfaces[0]
    assert iface["available"] is True
    assert iface["kind"] == "voucher_reversal"
    assert iface["method"] == "POST"
    assert iface["path"] == "/api/finance/journal/moves/{move_id}/reverse"
    assert iface["resolved_path"] == "/api/finance/journal/moves/12/reverse"
    assert "凭证冲红" in iface["label"]
    assert iface["date_rule"] == DATE_RULE_ORIGINAL
    assert iface["target"] == {"kind": "voucher", "id": 12, "label": "凭证 #12（记-1）"}
    assert iface["requires_confirmation"] is True
    assert iface["preserves_original"] is True
    assert iface["audit_logged"] is True

    unavailable = _formal_interfaces_for(anomaly, already_reversed=True)
    assert len(unavailable) == 1
    assert unavailable[0]["available"] is False
    assert "原凭证" in unavailable[0]["reason"]


def test_正式接口映射_付款已冲销走凭证冲红():
    anomaly = _anomaly(
        key="funds:payment_voucher:payment:6",
        category="payment_voucher",
        root_cause="payment_voucher_active_after_reversal",
        source_document=_doc(EntityType.PAYMENT.value, 6, kind_label="付款记录"),
    )

    interfaces = _formal_interfaces_for(
        anomaly, already_reversed=True,
        voucher_targets=[{"move_id": 33, "name": "记-9"}])

    assert len(interfaces) == 1
    assert interfaces[0]["available"] is True
    assert interfaces[0]["kind"] == "voucher_reversal"
    assert interfaces[0]["resolved_path"] == "/api/finance/journal/moves/33/reverse"
    assert interfaces[0]["target"]["id"] == 33


def test_正式接口映射_按原单类型登记():
    cases = [
        (EntityType.EXPENSE.value, 7, "POST", "/api/expenses/7/reverse",
         DATE_RULE_ORIGINAL, 1),
        (EntityType.INVOICE.value, 8, "POST", "/api/invoices/8/reverse",
         DATE_RULE_ORIGINAL, 1),
        (EntityType.CASH_FLOW.value, 11, "POST", "/api/cash-flows/transactions/11/reverse",
         DATE_RULE_ORIGINAL, 1),
        (EntityType.OPENING_BALANCE.value, 12, "POST", "/api/opening-balances",
         DATE_RULE_USER, 1),
        (EntityType.PRODUCT.value, 3, "PUT", "/api/inventory/3",
         DATE_RULE_USER, 1),
    ]
    for kind, doc_id, method, resolved, date_rule, count in cases:
        anomaly = _anomaly(
            key=f"x:{kind}:{doc_id}",
            source_document=_doc(kind, doc_id, kind_label=kind),
        )
        interfaces = _formal_interfaces_for(anomaly)
        assert len(interfaces) == count, (kind, interfaces)
        iface = interfaces[0]
        assert iface["available"] is True, (kind, iface)
        assert iface["method"] == method, (kind, iface)
        assert iface["resolved_path"] == resolved, (kind, iface)
        assert iface["date_rule"] == date_rule, (kind, iface)
        assert iface["requires_confirmation"] is True
        assert iface["preserves_original"] is True
        assert iface["audit_logged"] is True

    sale = _formal_interfaces_for(_anomaly(
        key="x:sale", source_document=_doc(EntityType.SALE_ORDER.value, 9, kind_label="销售单")))
    assert [row["resolved_path"] for row in sale] == [
        "/api/sales/9/cancel", "/api/sales/9/return"]
    assert [row["date_rule"] for row in sale] == [DATE_RULE_ORIGINAL, DATE_RULE_USER]

    purchase = _formal_interfaces_for(_anomaly(
        key="x:purchase",
        source_document=_doc(EntityType.PURCHASE_ORDER.value, 10, kind_label="采购单")))
    assert [row["resolved_path"] for row in purchase] == [
        "/api/purchases/10/cancel", "/api/purchases/10/return"]


def test_正式接口映射_银行流水按缺凭证与冲红分流():
    manual_missing = _formal_interfaces_for(_anomaly(
        key="funds:cash_flow_voucher_missing:bank_entry:13",
        category="cash_flow_voucher_missing",
        root_cause="cash_flow_voucher_missing",
        source_document=_doc(EntityType.BANK_ENTRY.value, 13, kind_label="银行流水",
                             route="/bank-accounts"),
    ))
    assert len(manual_missing) == 1
    assert manual_missing[0]["available"] is True
    assert manual_missing[0]["kind"] == "bank_recognize"
    assert manual_missing[0]["resolved_path"] == "/api/bank-transactions/13/recognize"
    assert manual_missing[0]["date_rule"] == DATE_RULE_ORIGINAL

    mirror_missing = _formal_interfaces_for(_anomaly(
        key="funds:cash_flow_voucher_missing:bank_entry:14",
        category="cash_flow_voucher_missing",
        root_cause="cash_flow_voucher_missing",
        source_document=_doc(EntityType.BANK_ENTRY.value, 14, kind_label="银行流水",
                             route="/bank-accounts"),
    ), voucher_targets=[{"move_id": 12, "name": "记-1"}], bank_tx_is_mirror=True)
    assert mirror_missing[0]["available"] is True
    assert mirror_missing[0]["kind"] == "voucher_reversal"
    assert mirror_missing[0]["resolved_path"] == "/api/finance/journal/moves/12/reverse"

    mirror_without_target = _formal_interfaces_for(_anomaly(
        key="funds:cash_flow_voucher_missing:bank_entry:14",
        category="cash_flow_voucher_missing",
        root_cause="cash_flow_voucher_missing",
        source_document=_doc(EntityType.BANK_ENTRY.value, 14, kind_label="银行流水",
                             route="/bank-accounts"),
    ), bank_tx_is_mirror=True)
    assert mirror_without_target[0]["available"] is False

    bank_reverse = _formal_interfaces_for(_anomaly(
        key="funds:bank_flow:bank_entry:15",
        category="bank_flow",
        root_cause="bank_flow_amount_mismatch",
        source_document=_doc(EntityType.BANK_ENTRY.value, 15, kind_label="银行流水",
                             route="/bank-accounts"),
    ))
    assert bank_reverse[0]["available"] is True
    assert bank_reverse[0]["kind"] == "bank_reverse"
    assert bank_reverse[0]["resolved_path"] == "/api/bank-transactions/15/reverse"


def test_正式接口映射_无原单或汇总层级明确不可用():
    missing_doc = _formal_interfaces_for(_anomaly(
        source_document=_doc(EntityType.RECEIPT.value, None, kind_label="收款记录",
                             found=False),
    ))
    assert missing_doc[0]["available"] is False
    assert "原单未找到" in missing_doc[0]["reason"]

    ledger = _formal_interfaces_for(_anomaly(
        key="x:ledger", source_document=_doc("ledger", 1, kind_label="总账",
                                             route="/finance/books"),
    ))
    assert ledger[0]["available"] is False
    assert "不直接改写凭证" in ledger[0]["reason"]

    account = _formal_interfaces_for(_anomaly(
        key="x:bank_account", source_document=_doc("bank_account", 1, kind_label="银行账户",
                                                   route="/bank-accounts"),
    ))
    assert account[0]["available"] is False
    assert "汇总层级" in account[0]["reason"]
