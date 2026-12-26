"""历史回放单元测试共用夹具：构造核对差异项与月度核对结果。"""


def replay_item(key, category="payable_by_supplier", amount="100.00"):
    return {
        "key": key,
        "key_suffix": "",
        "section": "funds",
        "category": category,
        "category_label": "分供应商应付账款余额",
        "root_cause": "payable_by_supplier_mismatch",
        "root_cause_label": "按该供应商采购单、退货与付款推导的应付余额，与总账分户余额不一致",
        "status": "difference",
        "is_difference": True,
        "earliest_date": None,
        "source_document": {
            "kind": "supplier", "id": 2, "no": "虚构供应商乙",
            "route_label": "供应商 虚构供应商乙", "date": None,
        },
        "expected_value": amount,
        "actual_value": "0.00",
        "difference_amount": amount,
        "difference_direction": "understated",
        "difference_direction_label": "少计",
        "basis": "按供应商汇总有效采购单、采购退货与订单挂账付款净额，与总账应付分户余额比较",
        "handling_entry": None,
        "related_transactions": [],
        "related_vouchers": [],
        "evidence_identity": "independent",
    }


def replay_evidence(
    key,
    *,
    category="payable_by_supplier",
    outcome="matched",
    expected="0.00",
    actual="0.00",
    as_of="2026-07-31",
    evidence_identity="independent",
    scope="按供应商汇总有效采购单、采购退货与订单挂账付款净额，与总账应付分户余额比较",
    reason=None,
    source_kind="supplier",
    source_id=2,
    section="funds",
    key_suffix="",
    ledger_id=1,
    account_id=1,
    source_refs=None,
):
    return {
        "key": key,
        "account_id": account_id,
        "ledger_id": ledger_id,
        "section": section,
        "category": category,
        "source_kind": source_kind,
        "source_id": source_id,
        "key_suffix": key_suffix,
        "as_of": as_of,
        "scope": scope,
        "outcome": outcome,
        "expected": expected,
        "actual": actual,
        "evidence_identity": evidence_identity,
        "source_refs": list(source_refs or [{"source_type": source_kind, "source_id": str(source_id)}]),
        "reason": reason,
    }


def replay_result(items, skipped, *, evidence=None, checked_categories=None):
    coverage = {"sections": ["资金与往来"], "skipped": skipped, "note": ""}
    if checked_categories is not None:
        coverage["checked_categories"] = list(checked_categories)
    return {
        "status": "differences_found" if items else "passed",
        "items": items,
        "object_results": list(evidence or []),
        "summary": {"total": len(items), "differences": len(items), "pending": 0},
        "coverage": coverage,
    }
