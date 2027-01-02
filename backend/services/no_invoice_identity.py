"""无票销售和收款组合的原始请求指纹，供重放及效果核验共用。"""
import hashlib
import json
from enums import PaymentMethod
from schemas.order import NoInvoiceSaleCreate


def request_date_text(value) -> str:
    """幂等摘要沿用旧版时间戳形状，历史同键请求才能继续回读。"""
    return f"{value.isoformat()}T00:00:00"

def _request_fingerprint(data: NoInvoiceSaleCreate) -> str:
    """保留用户确认的原请求事实摘要，不用之后可变的收款状态推测原请求。"""
    facts = {
        "customer_id": data.customer_id,
        "business_date": request_date_text(data.business_date),
        "payment_status": data.payment_status,
        "items": sorted(
            (row.product_id, row.quantity, format(row.gross_unit_price.normalize(), "f"))
            for row in data.items
        ),
        "tax_rate": format(data.tax_rate.normalize(), "f") if data.tax_rate is not None else None,
        "evidence": (data.evidence or "").strip() or None,
        "notes": data.notes,
    }
    canonical = json.dumps(facts, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


ATOMIC_RECEIPT_KIND = "no_invoice_sale_with_receipt_request_v1"

def atomic_receipt_fingerprint(data):
    canonical = json.dumps([
        _request_fingerprint(data.sale),
        request_date_text(data.receipt_date),
        data.bank_account_id,
        format(data.amount, ".2f"),
        PaymentMethod.COMPANY,
    ], separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()
