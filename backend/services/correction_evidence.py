"""只读更正证据：原单、原凭证、冲红、资金来源与历史证据的独立核验。"""
from __future__ import annotations
from decimal import Decimal
from typing import Any, Optional
from account_codes import ACCOUNTS_RECEIVABLE, BANK_DEPOSITS, CASH_ON_HAND
from enums import RelatedDocumentKind
from errors import BusinessError
from models import BankTransaction, CashFlowTransaction, Payment, Receipt
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from operation_result import EntityType
from services.accounting_periods import get_ledger
from services.history_replay import replay_history
from services.reconciliation_manifest import CATEGORY_SPECS, REVERSAL_RECHECK_CATEGORIES
from source_ref import SourceRef
from utils import Q2, to_decimal
from utils.price import MONEY_TOLERANCE, ROUND_HALF_UP
from utils.date_text import iso_date as _iso_date


def _money_text(value: Any) -> str:
    return str(to_decimal(value).quantize(Q2, rounding=ROUND_HALF_UP))


def _month_of(value: Any) -> Optional[str]:
    day = _iso_date(value)
    return day[:7] if day else None


def parse_anomaly_key(anomaly_key: str) -> Optional[dict]:
    parts = str(anomaly_key or "").split(":")
    if len(parts) < 4:
        return None
    try:
        source_id = int(parts[3])
    except (TypeError, ValueError):
        return None
    return {
        "section": parts[0],
        "category": parts[1],
        "source_kind": parts[2],
        "source_id": source_id,
        "key_suffix": ":".join(parts[4:]) if len(parts) > 4 else "",
    }


def _move_view(move: AccountMove) -> dict:
    return {
        "id": move.id,
        "name": move.name,
        "date": _iso_date(move.date_l1),
        "state": move.state,
        "ledger_id": move.ledger_id,
        "source_type": move.source_type,
        "source_id": move.source_id,
        "is_reversal": bool(move.is_reversal),
        "reversed_entry_id": move.reversed_entry_id,
    }


def _lines_exact_reversal(db: Any, original_id: int, reversal_id: int) -> bool:
    original = db.query(AccountMoveLine).filter(
        AccountMoveLine.move_id == original_id).all()
    reversal = db.query(AccountMoveLine).filter(
        AccountMoveLine.move_id == reversal_id).all()
    if not original or len(original) != len(reversal):
        return False
    expected = sorted(
        (line.ledger_account_id, to_decimal(line.credit_l2), to_decimal(line.debit_l2))
        for line in original
    )
    actual = sorted(
        (line.ledger_account_id, to_decimal(line.debit_l2), to_decimal(line.credit_l2))
        for line in reversal
    )
    return actual == expected


def _account_side(db: Any, move_id: int, code: str, side: str) -> Decimal:
    rows = db.query(
        AccountMoveLine.debit_l2, AccountMoveLine.credit_l2,
    ).join(
        LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id,
    ).filter(
        AccountMoveLine.move_id == move_id,
        LedgerAccount.code == code,
    ).all()
    index = 0 if side == "debit" else 1
    return sum((to_decimal(row[index]) for row in rows), Decimal("0"))


def _mirror_original_id(description: Optional[str], prefix: str) -> Optional[int]:
    if not description or not description.startswith(prefix):
        return None
    try:
        return int(description.split("#", 1)[1].strip())
    except (IndexError, TypeError, ValueError):
        return None


def _ref_dicts(pairs: list) -> list:
    refs = []
    for source_type, source_id in pairs:
        ref = SourceRef.of(source_type, source_id)
        if ref is not None:
            refs.append(ref.to_dict())
    return refs


def _verify_receipt_voucher_resolution(
    db: Any, account_id: int, ledger: Any, key_info: dict,
) -> tuple:
    """核实收款凭证冲红：原单、原凭证、冲红关联、金额方向、账本与业务日期。

    返回 (True, 依据, None) / (False, None, 原因) / (None, None, None)。
    None 表示键指向的来源在本账套找不到，由调用方按无效键处理。
    """
    if key_info.get("source_kind") != EntityType.RECEIPT.value:
        return None, None, None
    receipt = db.query(Receipt).filter(
        Receipt.id == key_info.get("source_id"),
        Receipt.account_id == account_id,
    ).first()
    if receipt is None:
        return None, None, None
    source_document = {
        "kind": EntityType.RECEIPT.value,
        "kind_label": "收款记录",
        "id": receipt.id,
        "no": f"收款 #{receipt.id}",
        "date": _iso_date(receipt.receipt_date_l1),
        "route": "/funds/transactions",
    }
    if to_decimal(receipt.amount_l1) < 0:
        return False, None, "该差异键指向冲销镜像收款，不是原收款凭证差异"
    if ledger is None:
        return False, None, "本账套尚未建立总账，无法核实原凭证与冲红关系"
    mirror = db.query(Receipt).filter(
        Receipt.account_id == account_id,
        Receipt.amount_l1 < 0,
        Receipt.description == f"冲销收款 #{receipt.id}",
    ).order_by(Receipt.id.asc()).first()
    if mirror is None:
        return False, None, "未找到该收款的冲销记录，不能凭查询为空认定已清除"
    originals = db.query(AccountMove).filter(
        AccountMove.ledger_id == ledger.id,
        AccountMove.source_type == EntityType.RECEIPT.value,
        AccountMove.source_id == receipt.id,
        AccountMove.is_reversal == False,  # noqa: E712
        AccountMove.state == "posted",
    ).order_by(AccountMove.id.asc()).all()
    if not originals:
        return False, None, "未找到已过账的原收款凭证，无法核实冲红关系"
    original = originals[-1]
    reversals = db.query(AccountMove).filter(
        AccountMove.ledger_id == ledger.id,
        AccountMove.is_reversal == True,  # noqa: E712
        AccountMove.reversed_entry_id == original.id,
        AccountMove.state == "posted",
    ).order_by(AccountMove.id.asc()).all()
    if not reversals:
        return False, None, "原收款凭证仍生效或未找到已过账的冲红凭证，冲红未生效"
    reversal = reversals[-1]
    if (
        reversal.reversed_entry_id != original.id
        or reversal.source_type != EntityType.RECEIPT.value
        or reversal.source_id != receipt.id
    ):
        return False, None, "冲红凭证与原收款凭证来源不一致"
    amount_ok = (
        _lines_exact_reversal(db, original.id, reversal.id)
        and abs(
            _account_side(db, original.id, ACCOUNTS_RECEIVABLE, "credit")
            - to_decimal(receipt.amount_l1)
        ) <= MONEY_TOLERANCE
    )
    if not amount_ok:
        return False, None, "冲红凭证金额方向与原凭证不互为相反"
    if original.ledger_id != ledger.id or reversal.ledger_id != ledger.id:
        return False, None, "原凭证或冲红凭证不属于当前账套总账"
    if (
        original.date_l1 is None or reversal.date_l1 is None
        or reversal.date_l1 < original.date_l1
    ):
        return False, None, "冲红凭证缺少业务日期或日期早于原凭证"
    resolved_month = _month_of(reversal.date_l1)
    affected_months = sorted({
        month for month in (
            _month_of(original.date_l1),
            _month_of(reversal.date_l1),
            _month_of(mirror.receipt_date_l1),
        ) if month
    })
    section = key_info.get("section") or CATEGORY_SPECS["receipt_voucher"]["section"]
    object_key = key_info.get("key") or (
        f"{section}:receipt_voucher:{EntityType.RECEIPT.value}:{receipt.id}"
    )
    evidence = {
        "checked_month": resolved_month,
        "as_of": _iso_date(reversal.date_l1),
        "scope": "原收款凭证与已过账冲红凭证逐笔核对",
        "object": {
            "key": object_key,
            "section": section,
            "category": "receipt_voucher",
            "source_kind": EntityType.RECEIPT.value,
            "source_id": receipt.id,
        },
        "evidence_identity": "independent",
        "outcome": "verified_resolved",
        "basis": "reversal_recheck",
        "category": "receipt_voucher",
        "source_document": source_document,
        "original_voucher": _move_view(original),
        "reversal_voucher": _move_view(reversal),
        "amount": _money_text(receipt.amount_l1),
        "direction": "reversed",
        "ledger_id": ledger.id,
        "business_date": _iso_date(original.date_l1),
        "reversal_date": _iso_date(reversal.date_l1),
        "resolved_month": resolved_month,
        "affected_months": affected_months,
        "checks": {
            "source_found": True,
            "voucher_link": True,
            "amount_direction": True,
            "ledger": True,
            "business_date": True,
            "affected_months": bool(affected_months),
        },
        "source_refs": _ref_dicts([(EntityType.RECEIPT.value, receipt.id)]),
        "conclusion": "原收款凭证已由已过账冲红凭证反向，金额方向一致，原凭证保留",
    }
    return True, evidence, None


def _verify_cash_flow_voucher_missing(
    db: Any, account_id: int, ledger: Any, key_info: dict,
) -> tuple:
    """核实已确认分类流水缺凭证：逐项区分冲销镜像流水与独立流水。"""
    kind = key_info.get("source_kind")
    source_id = key_info.get("source_id")
    category = "cash_flow_voucher_missing"
    section = key_info.get("section") or CATEGORY_SPECS[category]["section"]
    mirror_receipt = None
    if kind == EntityType.BANK_ENTRY.value:
        tx = db.query(BankTransaction).filter(
            BankTransaction.id == source_id,
            BankTransaction.account_id == account_id,
        ).first()
        if tx is None:
            return None, None, None
        source_document = {
            "kind": kind,
            "kind_label": "银行流水",
            "id": tx.id,
            "no": tx.reference_no or f"银行流水 #{tx.id}",
            "date": _iso_date(tx.transaction_date_l1),
            "route": "/bank-accounts",
        }
        amount = to_decimal(tx.amount_l1)
        direction = tx.transaction_type
        flow_date = tx.transaction_date_l1
        account_code = BANK_DEPOSITS
        if tx.source_type == EntityType.RECEIPT.value and tx.source_id is not None:
            doc = db.query(Receipt).filter(
                Receipt.id == tx.source_id,
                Receipt.account_id == account_id,
            ).first()
            if doc is not None and to_decimal(doc.amount_l1) < 0:
                mirror_receipt = doc
    elif kind == EntityType.CASH_FLOW.value:
        flow = db.query(CashFlowTransaction).filter(
            CashFlowTransaction.id == source_id,
            CashFlowTransaction.account_id == account_id,
        ).first()
        if flow is None:
            return None, None, None
        source_document = {
            "kind": kind,
            "kind_label": "现金流水",
            "id": flow.id,
            "no": f"现金流水 #{flow.id}",
            "date": _iso_date(flow.transaction_date_l1),
            "route": "/cash-flows",
        }
        amount = to_decimal(flow.amount_l1)
        direction = flow.type
        flow_date = flow.transaction_date_l1
        account_code = CASH_ON_HAND
    else:
        return None, None, None
    if ledger is None:
        return False, None, "本账套尚未建立总账，无法核实流水与凭证关系"
    object_key = key_info.get("key") or f"{section}:{category}:{kind}:{source_id}"
    base = {
        "scope": "已确认分类流水与对应凭证逐笔核对",
        "object": {
            "key": object_key,
            "section": section,
            "category": category,
            "source_kind": kind,
            "source_id": source_id,
        },
        "evidence_identity": "independent",
        "outcome": "verified_resolved",
        "basis": "reversal_recheck",
        "category": category,
        "source_document": source_document,
        "amount": _money_text(amount),
        "direction": direction,
        "ledger_id": ledger.id,
    }
    flow_view = {
        "kind": kind,
        "id": source_id,
        "date": _iso_date(flow_date),
        "direction": direction,
        "amount": _money_text(amount),
    }
    if mirror_receipt is not None:
        original_id = _mirror_original_id(mirror_receipt.description, "冲销收款 #")
        if original_id is None:
            return False, None, "镜像收款缺少原收款标识，无法核实冲红关系"
        verified, receipt_evidence, reason = _verify_receipt_voucher_resolution(
            db, account_id, ledger, {
                "section": section,
                "source_kind": EntityType.RECEIPT.value,
                "source_id": original_id,
            })
        if verified is None:
            return False, None, "未找到镜像收款对应的原收款记录，无法核实冲红关系"
        if not verified:
            return False, None, reason or "原收款凭证冲红关系未核实"
        original_move_id = receipt_evidence["original_voucher"]["id"]
        reversal_move_id = receipt_evidence["reversal_voucher"]["id"]
        bank_in = _account_side(db, original_move_id, account_code, "debit")
        bank_out = _account_side(db, reversal_move_id, account_code, "credit")
        amount_ok = (
            direction == "outflow"
            and abs(amount - abs(to_decimal(mirror_receipt.amount_l1)))
            <= MONEY_TOLERANCE
            and abs(bank_in - amount) <= MONEY_TOLERANCE
            and abs(bank_out - amount) <= MONEY_TOLERANCE
        )
        if not amount_ok:
            return False, None, "镜像流水方向金额与原收款凭证及冲红凭证不一致"
        original_date = receipt_evidence.get("business_date")
        reversal_date = receipt_evidence.get("reversal_date")
        if (
            _iso_date(flow_date) != original_date
            or reversal_date is None or original_date is None
            or reversal_date < original_date
        ):
            return False, None, "镜像流水业务日期与原收款凭证日期不一致"
        resolved_month = receipt_evidence.get("resolved_month")
        evidence = {
            **base,
            "checked_month": resolved_month,
            "as_of": reversal_date,
            "flow": flow_view,
            "mirror_receipt": {
                "id": mirror_receipt.id,
                "original_receipt_id": original_id,
                "amount": _money_text(mirror_receipt.amount_l1),
            },
            "original_voucher": receipt_evidence["original_voucher"],
            "reversal_voucher": receipt_evidence["reversal_voucher"],
            "business_date": receipt_evidence.get("business_date"),
            "reversal_date": reversal_date,
            "resolved_month": resolved_month,
            "affected_months": receipt_evidence.get("affected_months") or [],
            "checks": {
                "source_found": True,
                "voucher_link": True,
                "amount_direction": True,
                "ledger": True,
                "business_date": True,
                "affected_months": bool(receipt_evidence.get("affected_months")),
            },
            "source_refs": receipt_evidence.get("source_refs") or [],
            "conclusion": (
                "冲销镜像流水已对应原收款凭证的已过账冲红凭证，"
                "方向金额与业务日期一致"
            ),
        }
        return True, evidence, None
    vouchers = db.query(AccountMove).filter(
        AccountMove.ledger_id == ledger.id,
        AccountMove.source_type == kind,
        AccountMove.source_id == source_id,
        AccountMove.is_reversal == False,  # noqa: E712
        AccountMove.state == "posted",
    ).order_by(AccountMove.id.asc()).all()
    if not vouchers:
        return False, None, "未找到该流水的已过账凭证，不能凭查询为空认定已清除"
    voucher = vouchers[-1]
    if direction == "inflow":
        side_ok = abs(
            _account_side(db, voucher.id, account_code, "debit") - amount
        ) <= MONEY_TOLERANCE
    else:
        side_ok = abs(
            _account_side(db, voucher.id, account_code, "credit") - amount
        ) <= MONEY_TOLERANCE
    if not side_ok:
        return False, None, "凭证金额方向与流水方向金额不一致"
    if _iso_date(voucher.date_l1) != _iso_date(flow_date):
        return False, None, "凭证业务日期与流水日期不一致"
    resolved_month = _month_of(voucher.date_l1)
    evidence = {
        **base,
        "checked_month": resolved_month,
        "as_of": _iso_date(voucher.date_l1),
        "flow": flow_view,
        "voucher": _move_view(voucher),
        "business_date": _iso_date(voucher.date_l1),
        "resolved_month": resolved_month,
        "affected_months": sorted({
            month for month in (_month_of(voucher.date_l1), _month_of(flow_date))
            if month
        }),
        "checks": {
            "source_found": True,
            "voucher_link": True,
            "amount_direction": True,
            "ledger": True,
            "business_date": True,
            "affected_months": True,
        },
        "source_refs": _ref_dicts([(kind, source_id)]),
        "conclusion": "该流水已生成已过账凭证，金额方向与业务日期一致",
    }
    return True, evidence, None


def verify_reversal_resolution(
    db: Any, account_id: int, ledger: Any, anomaly_key: str,
) -> tuple:
    key_info = parse_anomaly_key(anomaly_key)
    if key_info is None or key_info["category"] not in REVERSAL_RECHECK_CATEGORIES:
        return None, None, None
    key_info["key"] = anomaly_key
    if key_info["category"] == "receipt_voucher":
        return _verify_receipt_voucher_resolution(db, account_id, ledger, key_info)
    if key_info["source_kind"] not in (
        EntityType.BANK_ENTRY.value, EntityType.CASH_FLOW.value,
    ):
        return None, None, None
    return _verify_cash_flow_voucher_missing(db, account_id, ledger, key_info)


def source_exists(db: Any, account_id: int, key_info: dict) -> bool:
    kind = key_info.get("source_kind")
    source_id = key_info.get("source_id")
    if kind == EntityType.RECEIPT.value:
        return db.query(Receipt.id).filter(
            Receipt.id == source_id,
            Receipt.account_id == account_id,
        ).first() is not None
    if kind == EntityType.PAYMENT.value:
        return db.query(Payment.id).filter(
            Payment.id == source_id,
            Payment.account_id == account_id,
        ).first() is not None
    if kind == EntityType.BANK_ENTRY.value:
        return db.query(BankTransaction.id).filter(
            BankTransaction.id == source_id,
            BankTransaction.account_id == account_id,
        ).first() is not None
    if kind == EntityType.CASH_FLOW.value:
        return db.query(CashFlowTransaction.id).filter(
            CashFlowTransaction.id == source_id,
            CashFlowTransaction.account_id == account_id,
        ).first() is not None
    if kind == RelatedDocumentKind.LEDGER:
        ledger = get_ledger(db, account_id)
        return ledger is not None and ledger.id == source_id
    return False


def lookback_anomaly(
    db: Any, account_id: int, anomaly_key: str, end_month: Optional[str],
) -> Optional[dict]:
    """请求范围内没看到键时向前回查历史，只用于取证，不扩大输出月份。"""
    try:
        replay = replay_history(db, account_id, end_month=end_month)
    except BusinessError:
        return None
    for row in replay.get("anomalies") or []:
        if row.get("key") == anomaly_key:
            return row
    return None
