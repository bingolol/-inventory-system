"""Independent cash-flow check over a specified period; report values are actual comparison evidence, never the expected value."""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, time
from decimal import Decimal
from typing import Optional
import models
from account_codes import BANK_DEPOSITS, CASH_ON_HAND
from domain.ledger_sign import signed_by_side
from crud.finance._snapshot import LedgerSnapshot
from crud.finance.cash_flow_classifier import classify_confirmed_bank_transaction, classify_confirmed_cash_flow
from enums import PaymentMethod, RelatedDocumentKind, ReportSourceMode, TransactionType
from errors import BusinessError, ErrorCode
from operation_result import EntityType
from services.observation_period import SKIP_KIND_KEY_FACT_MISSING, SKIP_KIND_READ_FAILURE
from reports.cash_flow_credibility import cash_flow_credibility
from reports.definitions.cash_flow import CASH_FLOW
from reports.engine import ReportEngine
from utils import end_of_day, to_decimal
from utils.price import MONEY_TOLERANCE
from services.reconciliation_types import SECTION_CASH_FLOW, SECTION_LABELS
from services.reconciliation_format import DIRECTION_OVERSTATED, DIRECTION_UNDERSTATED, ITEM_DIFFERENCE, ITEM_PENDING, _ZERO, _direction, _format_money, _handling, _independent_item, _iso_date, _ledger_doc, _parse_money, _section_status, _item_summary
from services.reconciliation_facts import ReconciliationFacts


def _signed_flow_amount(direction: str, amount) -> Decimal:
    value = to_decimal(amount)
    return value if direction == TransactionType.INFLOW else -value

def _parse_reversal_doc_id(description: Optional[str], prefix: str) -> Optional[int]:
    text = (description or "").strip()
    if not text.startswith(prefix):
        return None
    tail = text[len(prefix):].strip()
    if not tail.isdigit():
        return None
    return int(tail)

def _flow_voucher_expectation(*, kind: str, signed_amount: Decimal, is_reversed: bool) -> Decimal:
    """流水应有凭证净影响：现金流水冲红后归零；银行流水冲销是独立镜像行，各自对应正向/冲红凭证。"""
    if kind == EntityType.CASH_FLOW.value and is_reversed:
        return _ZERO
    return signed_amount

def _diff_breakdown(diff: Decimal, components: list) -> tuple:
    explained = sum((to_decimal(row["amount"]) for row in components), _ZERO)
    residual = _parse_money(to_decimal(diff) - explained)
    return _parse_money(explained), residual, abs(residual) <= MONEY_TOLERANCE

def _date_of(value) -> Optional[date]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return None

def _move_within_end(move, end_dt: datetime) -> bool:
    day = move.date_l1
    if day is None:
        return False
    if isinstance(day, datetime):
        return day <= end_dt
    if isinstance(day, date):
        return datetime.combine(day, time.min) <= end_dt
    return False

def _move_monetary_effect(ctx: ReconciliationFacts, move) -> Decimal:
    total = _ZERO
    for line in ctx.lines_by_move.get(move.id, []):
        code = ctx.account_codes.get(line.ledger_account_id)
        if code not in (CASH_ON_HAND, BANK_DEPOSITS):
            continue
        total += signed_by_side(to_decimal(line.debit_l2), to_decimal(line.credit_l2), "net")
    return total

def _bank_flow_doc(tx) -> dict:
    return {
        "kind": EntityType.BANK_ENTRY.value,
        "kind_label": "银行流水",
        "id": tx.id,
        "no": tx.reference_no or f"银行流水 #{tx.id}",
        "found": True,
        "date": _iso_date(tx.transaction_date_l1),
        "status": None,
        "status_label": None,
        "route": "/bank-accounts",
        "route_label": f"银行流水 #{tx.id}",
        "lines": [],
    }

def _cash_flow_doc(flow) -> dict:
    return {
        "kind": EntityType.CASH_FLOW.value,
        "kind_label": "现金流水",
        "id": flow.id,
        "no": f"现金流水 #{flow.id}",
        "found": True,
        "date": _iso_date(flow.transaction_date_l1),
        "status": None,
        "status_label": None,
        "route": "/cash-flows",
        "route_label": f"现金流水 #{flow.id}",
        "lines": [],
    }

def _bank_flow_voucher_moves(
    ctx: ReconciliationFacts,
    tx,
    *,
    originals_by_key: dict,
    reversal_by_original: dict,
    repayment_by_tx: dict,
    seen: Optional[set] = None,
) -> tuple:
    """返回（该银行流水对应的凭证列表, 是否缺少应有凭证）。

    正向流水找同来源的正向凭证；冲销镜像流水找原凭证的冲红凭证；
    手录流水没有来源，若经利息/手续费识别过账则凭证挂在 bank_entry + 流水 id。
    """
    st = tx.source_type
    sid = tx.source_id
    if st == EntityType.REVERSAL.value:
        orig = ctx.bank_tx_by_id.get(sid)
        if orig is None:
            return [], True
        seen = set() if seen is None else seen
        if tx.id in seen or orig.id in seen:
            return [], True
        seen.add(tx.id)
        orig_moves, _ = _bank_flow_voucher_moves(
            ctx, orig, originals_by_key=originals_by_key,
            reversal_by_original=reversal_by_original,
            repayment_by_tx=repayment_by_tx, seen=seen,
        )
        if not orig_moves:
            return [], True
        rev = reversal_by_original.get(orig_moves[0].id)
        if rev is None:
            return [], True
        return [rev], False
    if st in (EntityType.RECEIPT.value, EntityType.PAYMENT.value):
        if st == EntityType.RECEIPT.value:
            doc = ctx.receipts_by_id.get(sid)
            prefix = "冲销收款 #"
        else:
            doc = ctx.payments_by_id.get(sid)
            prefix = "冲销付款 #"
        if doc is not None and to_decimal(doc.amount_l1) < 0:
            original_id = _parse_reversal_doc_id(doc.description, prefix)
            if original_id is not None:
                orig_moves = originals_by_key.get((st, original_id), [])
                if not orig_moves:
                    return [], True
                rev = reversal_by_original.get(orig_moves[0].id)
                if rev is None:
                    return [], True
                return [rev], False
        moves = originals_by_key.get((st, sid), [])
        return moves, len(moves) == 0
    if st == EntityType.PERSONAL_ADVANCE_REPAYMENT.value:
        moves = originals_by_key.get((EntityType.PERSONAL_ADVANCE_REPAY.value, sid), [])
        return moves, len(moves) == 0
    if st == EntityType.BANK_ENTRY.value:
        moves = originals_by_key.get((EntityType.BANK_ENTRY.value, sid), [])
        return moves, len(moves) == 0
    if st is None:
        repayment = repayment_by_tx.get(tx.id)
        if repayment is not None:
            moves = originals_by_key.get(
                (EntityType.PERSONAL_ADVANCE_REPAY.value, repayment.id), [])
            return moves, len(moves) == 0
        moves = originals_by_key.get((EntityType.BANK_ENTRY.value, tx.id), [])
        return moves, len(moves) == 0
    if sid is not None:
        moves = originals_by_key.get((st, sid), [])
        return moves, len(moves) == 0
    return [], True

def _business_dates(ctx: ReconciliationFacts) -> list:
    days: list = []

    def add(value) -> None:
        day = _date_of(value)
        if day is not None:
            days.append(day)

    for opening in ctx.opening_balances:
        add(opening.date_l1)
    for tx in ctx.bank_transactions:
        add(tx.transaction_date_l1)
    for flow in ctx.cash_flows:
        add(flow.transaction_date_l1)
    for move in ctx.ledger_moves:
        add(move.date_l1)
    for receipt in ctx.receipts:
        add(receipt.receipt_date_l1)
    for payment in ctx.payments:
        add(payment.payment_date_l1)
    return days

def _cash_flow_period(
    ctx: ReconciliationFacts, start_date: Optional[date], end_date: Optional[date]
) -> tuple:
    if end_date is not None:
        end = end_date
    elif ctx.as_of is not None:
        end = ctx.as_of
    else:
        end = date.today()
        days = _business_dates(ctx)
        if days and max(days) > end:
            end = max(days)
    if ctx.as_of is not None and end > ctx.as_of:
        raise BusinessError(
            code=ErrorCode.RECONCILIATION_QUERY_INVALID,
            data={"details": "现金流核对截止日不能晚于 as_of"},
        )
    if start_date is not None:
        start = start_date
    else:
        days = [day for day in _business_dates(ctx) if day <= end]
        start = min(days) if days else end
    if start > end:
        raise BusinessError(
            code=ErrorCode.RECONCILIATION_QUERY_INVALID,
            data={"details": "现金流核对开始日期不能晚于结束日期"},
        )
    return start, end

def _cash_flow_section(
    *, items: list, unclassified: list, balance_diff: Optional[dict],
    scanned: dict, skipped: list, notes: list, period: dict,
) -> dict:
    return {
        "key": SECTION_CASH_FLOW,
        "label": SECTION_LABELS[SECTION_CASH_FLOW],
        "status": _section_status(items),
        "summary": _item_summary(items),
        "items": items,
        "period": period,
        "balance_diff": balance_diff,
        "unclassified_flows": unclassified,
        "coverage": {
            "scanned": scanned,
            "skipped": skipped,
            "checked_categories": [
                "cash_flow_unclassified", "cash_flow_voucher_missing",
                "cash_flow_voucher_mismatch", "cash_balance_diff_unexplained",
            ],
            "note": (
                "逐笔确认已确认分类流水是否有对应凭证、凭证金额是否与流水一致；"
                "未确认分类的流水单独列出，不当作已确认分类，也不直接判成错账；"
                "现金流差额只作查找线索，按已列事项解释后仍无法解释的部分列为待核。"
            ),
        },
        "notes": notes,
    }

def check_cash_flow(
    ctx: ReconciliationFacts, *, start_date: Optional[date] = None, end_date: Optional[date] = None
) -> dict:
    items: list = []
    skipped: list = []
    notes: list = []
    unclassified: list = []
    scanned = {
        "bank_transactions": 0,
        "cash_flow_transactions": 0,
        "flows": 0,
        "classified_flows": 0,
        "unclassified_flows": 0,
    }
    start, end = _cash_flow_period(ctx, start_date, end_date)
    period = {"start": start.isoformat(), "end": end.isoformat()}
    if ctx.ledger_id is None:
        skipped.append({
            "object": "现金流核对",
            "reason": "本账本尚未建总账",
            "kind": SKIP_KIND_KEY_FACT_MISSING,
            "categories": [
                "cash_flow_unclassified", "cash_flow_voucher_missing",
                "cash_flow_voucher_mismatch", "cash_balance_diff_unexplained",
            ],
        })
        return _cash_flow_section(
            items=items, unclassified=unclassified, balance_diff=None,
            scanned=scanned, skipped=skipped, notes=notes, period=period,
        )

    start_dt = datetime.combine(start, time.min)
    end_dt = end_of_day(datetime.combine(end, time.min))
    snapshot = LedgerSnapshot(
        ctx.db, ctx.account_id, bs_cutoff=end_dt,
        period_start=start_dt, period_end=end_dt,
    )

    statement_values = None
    credibility = None
    try:
        statement_values = ReportEngine(confirmed_classification_only=True).execute(
            CASH_FLOW, snapshot, trace=False, source_mode=ReportSourceMode.INVOICE)
        credibility = cash_flow_credibility(snapshot, statement_values)
    except BusinessError as exc:
        if exc.code != ErrorCode.TRUTH_SOURCE_FIELD_MISSING:
            raise
        skipped.append({
            "object": "现金流量表差额",
            "reason": f"现金流量表取数未通过：{exc.message}",
            "kind": SKIP_KIND_READ_FAILURE,
            "categories": ["cash_balance_diff_unexplained"],
        })

    originals_by_key: dict = defaultdict(list)
    reversal_by_original: dict = {}
    for move in ctx.ledger_moves:
        if not _move_within_end(move, end_dt):
            continue
        if move.is_reversal:
            if move.reversed_entry_id:
                reversal_by_original[move.reversed_entry_id] = move
        else:
            originals_by_key[(move.source_type, move.source_id)].append(move)

    repayment_by_tx: dict = {}
    for repayment in ctx.db.query(models.PersonalAdvanceRepayment).filter(
        models.PersonalAdvanceRepayment.account_id == ctx.account_id,
        models.PersonalAdvanceRepayment.is_reversed == False,  # noqa: E712
    ).all():
        if repayment.bank_transaction_id:
            repayment_by_tx[repayment.bank_transaction_id] = repayment

    bank_flows = list(snapshot.bank_transactions())
    cash_flows = list(snapshot.cash_flow_transactions())
    scanned["bank_transactions"] = len(bank_flows)
    scanned["cash_flow_transactions"] = len(cash_flows)
    scanned["flows"] = len(bank_flows) + len(cash_flows)

    flow_records: list = []
    for kind, flow in (
        [(EntityType.BANK_ENTRY.value, row) for row in bank_flows]
        + [(EntityType.CASH_FLOW.value, row) for row in cash_flows]
    ):
        flow_date = _iso_date(flow.transaction_date_l1)
        if kind == EntityType.BANK_ENTRY.value:
            direction = flow.transaction_type
            amount = to_decimal(flow.amount_l1)
            signed = _signed_flow_amount(direction, amount)
            code = classify_confirmed_bank_transaction(snapshot, flow)
            doc = _bank_flow_doc(flow)
            entry = _handling("银行流水", [
                {"label": f"查看银行流水 #{flow.id}", "route": "/bank-accounts"},
                {"label": "查看总账凭证", "route": "/finance/books"},
            ])
            moves, missing = _bank_flow_voucher_moves(
                ctx, flow, originals_by_key=originals_by_key,
                reversal_by_original=reversal_by_original,
                repayment_by_tx=repayment_by_tx,
            )
            voucher_effect = sum((_move_monetary_effect(ctx, m) for m in moves), _ZERO)
            expected = _flow_voucher_expectation(
                kind=kind, signed_amount=signed, is_reversed=bool(flow.is_reversed))
            txn_kind = RelatedDocumentKind.BANK_TRANSACTION
            description = flow.description or ""
            bank_account_id = flow.bank_account_id
        else:
            direction = flow.type
            amount = to_decimal(flow.amount_l1)
            signed = _signed_flow_amount(direction, amount)
            code = classify_confirmed_cash_flow(snapshot, flow)
            doc = _cash_flow_doc(flow)
            entry = _handling("现金流水", [
                {"label": f"查看现金流水 #{flow.id}", "route": "/cash-flows"},
                {"label": "查看总账凭证", "route": "/finance/books"},
            ])
            orig_moves = originals_by_key.get((EntityType.CASH_FLOW.value, flow.id), [])
            if flow.is_reversed:
                moves = list(orig_moves)
                voucher_effect = _ZERO
                for move in orig_moves:
                    voucher_effect += _move_monetary_effect(ctx, move)
                    rev = reversal_by_original.get(move.id)
                    if rev is not None:
                        voucher_effect += _move_monetary_effect(ctx, rev)
                        moves.append(rev)
                missing = False
            else:
                moves = list(orig_moves)
                missing = len(orig_moves) == 0
                voucher_effect = sum((_move_monetary_effect(ctx, m) for m in moves), _ZERO)
            expected = _flow_voucher_expectation(
                kind=kind, signed_amount=signed, is_reversed=bool(flow.is_reversed))
            txn_kind = RelatedDocumentKind.CASH_FLOW_TRANSACTION
            description = flow.description or ""
            bank_account_id = None

        txn_view = {
            "kind": txn_kind,
            "id": flow.id,
            "found": True,
            "date": flow_date,
            "direction": direction,
            "amount": _format_money(amount),
            "signed_amount": _format_money(signed),
            "description": description,
            "bank_account_id": bank_account_id,
        }
        flow_records.append({
            "kind": kind,
            "id": flow.id,
            "code": code,
            "signed": signed,
            "expected": expected,
            "voucher_effect": voucher_effect,
            "moves": moves,
            "doc": doc,
        })

        if code is None:
            scanned["unclassified_flows"] += 1
            unclassified.append({
                "flow_kind": kind,
                "flow_kind_label": (
                    "银行流水" if kind == EntityType.BANK_ENTRY.value else "现金流水"
                ),
                "id": flow.id,
                "date": flow_date,
                "direction": direction,
                "amount": _format_money(amount),
                "signed_amount": _format_money(signed),
                "description": description,
                "bank_account_id": bank_account_id,
                "has_voucher": len(moves) > 0,
                "source_document": doc,
                "reason": "未找到确认分类依据（关联单据、对方科目或人工认领），不当作已确认分类",
            })
            items.append(_independent_item(
                section=SECTION_CASH_FLOW,
                category="cash_flow_unclassified",
                category_label="未分类流水",
                root_cause="cash_flow_unclassified",
                root_cause_label="流水缺少确认分类依据，不计入现金流量表金额",
                ledger=ctx.ledger_view,
                earliest_date=flow_date,
                source_document=doc,
                related_transactions=[txn_view],
                related_vouchers=ctx.voucher_views(moves),
                expected_value=_format_money(signed),
                actual_value=None,
                actual_display="未确认分类",
                missing_actual=True,
                difference_amount=None,
                direction=None,
                basis=(
                    f"流水 #{flow.id}（{flow_date}，{direction} {_format_money(amount)} 元）"
                    "未找到确认分类依据，不当作已确认分类"
                ),
                handling_entry=entry,
                key_suffix=f"{kind}:{flow.id}",
                status=ITEM_PENDING,
                notes=["未分类流水单独列出，不当作已确认分类；确认分类后再按已确认流水核对凭证。"],
            ))
            continue

        scanned["classified_flows"] += 1
        if missing:
            items.append(_independent_item(
                status=ITEM_DIFFERENCE,
                section=SECTION_CASH_FLOW,
                category="cash_flow_voucher_missing",
                category_label="现金流缺凭证",
                root_cause="cash_flow_voucher_missing",
                root_cause_label="已确认分类的流水未找到对应已过账凭证",
                ledger=ctx.ledger_view,
                earliest_date=flow_date,
                source_document=doc,
                related_transactions=[txn_view],
                related_vouchers=[],
                expected_value=_format_money(expected),
                actual_value=None,
                actual_display="未找到",
                missing_actual=True,
                difference_amount=None,
                direction=_direction(expected, _ZERO, higher_is_overstated=True),
                basis=(
                    f"依据流水 #{flow.id}（{flow_date}，{direction} {_format_money(amount)} 元，"
                    f"确认分类 {code}）核对对应凭证的货币资金科目净影响，"
                    f"应有 {_format_money(expected)} 元，未找到已过账凭证"
                ),
                handling_entry=entry,
                key_suffix=f"{kind}:{flow.id}",
            ))
            continue
        if abs(voucher_effect - expected) > MONEY_TOLERANCE:
            delta = voucher_effect - expected
            items.append(_independent_item(
                status=ITEM_DIFFERENCE,
                section=SECTION_CASH_FLOW,
                category="cash_flow_voucher_mismatch",
                category_label="现金流凭证金额不符",
                root_cause="cash_flow_voucher_amount_mismatch",
                root_cause_label="已确认分类流水的凭证金额与流水金额不一致",
                ledger=ctx.ledger_view,
                earliest_date=flow_date,
                source_document=doc,
                related_transactions=[txn_view],
                related_vouchers=ctx.voucher_views(moves),
                expected_value=_format_money(expected),
                actual_value=_format_money(voucher_effect),
                difference_amount=_format_money(abs(delta)),
                direction=_direction(expected, voucher_effect, higher_is_overstated=True),
                basis=(
                    f"依据流水 #{flow.id}（{flow_date}，{direction} {_format_money(amount)} 元，"
                    f"确认分类 {code}）核对对应凭证的货币资金科目净影响："
                    f"流水应有 {_format_money(expected)} 元，凭证实际 {_format_money(voucher_effect)} 元"
                ),
                handling_entry=entry,
                key_suffix=f"{kind}:{flow.id}",
            ))

    balance_diff = None
    if credibility is not None and statement_values is not None:
        diff = _parse_money(credibility["cash_balance_diff"])
        classified_diff = sum(
            (row["expected"] - row["voucher_effect"]
             for row in flow_records if row["code"] is not None),
            _ZERO,
        )
        unclassified_effect = sum(
            (row["voucher_effect"] for row in flow_records if row["code"] is None),
            _ZERO,
        )
        cash_on_hand_net = _ZERO
        for receipt in ctx.receipts:
            receipt_day = _date_of(receipt.receipt_date_l1)
            if (receipt.bank_account_id is None and receipt_day is not None
                    and start <= receipt_day <= end):
                cash_on_hand_net += to_decimal(receipt.amount_l1)
        for payment in ctx.payments:
            payment_day = _date_of(payment.payment_date_l1)
            if (payment.bank_account_id is None
                    and payment.payment_method != PaymentMethod.PRIVATE_ADVANCE
                    and payment_day is not None and start <= payment_day <= end):
                cash_on_hand_net -= to_decimal(payment.amount_l1)
        opening_in_period = _ZERO
        for opening in ctx.opening_balances:
            opening_day = _date_of(opening.date_l1)
            if opening_day is not None and start < opening_day <= end:
                opening_in_period += (
                    to_decimal(opening.cash_balance_l1) + to_decimal(opening.bank_balance_l1)
                )
        components = [
            {
                "code": "cash_on_hand",
                "label": "库存现金收付（无银行流水）",
                "amount": _format_money(-cash_on_hand_net),
                "note": "现金收付款计入总账货币资金，但现金流量表只统计银行流水与现金流水",
            },
            {
                "code": "opening_balance",
                "label": "期初货币资金（期间内新增）",
                "amount": _format_money(-opening_in_period),
                "note": "期初余额不是当期现金流，落在核对期间内时形成差额",
            },
            {
                "code": "flow_voucher_differences",
                "label": "已确认分类流水的凭证差异",
                "amount": _format_money(classified_diff),
                "note": "流水金额与对应凭证货币资金净影响的差额，已在逐笔明细列出",
            },
            {
                "code": "unclassified_flows",
                "label": "未分类流水对应的凭证",
                "amount": _format_money(-unclassified_effect),
                "note": "未确认分类流水不进现金流量表金额，其已过账凭证仍影响总账货币资金",
            },
        ]
        explained, residual, explained_ok = _diff_breakdown(diff, components)
        ending_cash = to_decimal(statement_values["ending_cash"])
        balance_diff = {
            "cash_balance_diff": _format_money(diff),
            "beginning_cash": _format_money(to_decimal(statement_values["beginning_cash"])),
            "ending_cash": _format_money(ending_cash),
            "ledger_ending": _format_money(ending_cash - diff),
            "net_cash_flow": _format_money(to_decimal(statement_values["net_cash_flow"])),
            "explained": explained_ok,
            "explained_amount": _format_money(explained),
            "unexplained_amount": _format_money(residual),
            "components": components,
            "note": (
                "差额=现金流量表期末现金-总账货币资金；非零只作查找线索，"
                "按已列事项逐项解释后仍剩余的才列为待核，不直接判成错账。"
            ),
        }
        if not explained_ok:
            items.append(_independent_item(
                section=SECTION_CASH_FLOW,
                category="cash_balance_diff_unexplained",
                category_label="现金流差额待核",
                root_cause="cash_balance_diff_unexplained",
                root_cause_label="现金流量表差额扣减已列解释事项后仍有无法解释的部分",
                ledger=ctx.ledger_view,
                earliest_date=None,
                source_document=_ledger_doc(ctx.ledger_id, ctx.account),
                related_transactions=[],
                related_vouchers=[],
                expected_value=_format_money(diff),
                actual_value=_format_money(explained),
                difference_amount=_format_money(abs(residual)),
                direction=DIRECTION_OVERSTATED if residual > 0 else DIRECTION_UNDERSTATED,
                basis=(
                    f"现金流量表差额 {_format_money(diff)} 元，逐笔凭证差异、未分类流水凭证、"
                    f"库存现金收付与期间内期初合计可解释 {_format_money(explained)} 元，"
                    f"剩余 {_format_money(residual)} 元未能由已列事项解释"
                ),
                handling_entry=_handling("现金流差额", [
                    {"label": "查看现金流量表", "route": "/financial-reports"},
                    {"label": "查看总账凭证", "route": "/finance/books"},
                ]),
                key_suffix=f"{start.isoformat()}:{end.isoformat()}",
                status=ITEM_PENDING,
            ))

    notes.append(
        "现金流核对期间默认从最早业务日期到截止日；差额与逐笔凭证差异、未分类流水分开列示。"
    )
    return _cash_flow_section(
        items=items, unclassified=unclassified, balance_diff=balance_diff,
        scanned=scanned, skipped=skipped, notes=notes, period=period,
    )
