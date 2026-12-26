"""历史回放单元测试共用夹具：构造核对差异项与月度核对结果。"""


def replay_item(key, category="payable_by_supplier", amount="100.00"):
    return {
        "key": key,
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


def replay_result(items, skipped):
    return {
        "status": "differences_found" if items else "passed",
        "items": items,
        "summary": {"total": len(items), "differences": len(items), "pending": 0},
        "coverage": {"sections": ["资金与往来"], "skipped": skipped, "note": ""},
    }
