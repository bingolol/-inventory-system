"""Independent bank book comparisons: raw business facts versus posted 1002 lines.

Bank statement observations, balance caches and the reconciliation engine's
computed book amounts are never substituted for the independent expectation.
The only shared contract with those reads is persisted source ownership.
"""
from domain.ledger_sign import signed_by_side
from utils.price import ROUND_HALF_UP
from collections import Counter,defaultdict
from decimal import Decimal

from account_codes import BANK_DEPOSITS
from enums import TransactionType
from operation_result import EntityType
from services.bank_voucher_source import KNOWN, resolve_bank_voucher_owners
from source_ref import SourceRef

_ZERO = Decimal("0")


def _amount(value):
    return None if value is None else Decimal(str(value))


def _money(value):
    return None if value is None else format(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), "f")


def _signed(direction, value):
    amount = _amount(value)
    if amount is None or amount < 0:
        return None
    if direction == TransactionType.INFLOW:
        return amount
    if direction == TransactionType.OUTFLOW:
        return -amount
    return None


def _refs(pairs):
    unique = {ref for kind, sid in pairs if (ref := SourceRef.of(kind, sid)) is not None}
    return [ref.to_dict() for ref in sorted(unique, key=lambda r: (r.source_type, str(r.source_id)))]


def bank_book_evidence(ctx):
    """Use the reconciliation read context's raw rows only, not its derived balances."""
    import models
    from models_bank import BankReconciliation, ReconciliationItem
    from errors import BusinessError,ErrorCode
    from services.bank_fee_source import actual_fee_source

    account_id = ctx.account_id
    banks = {b.id: b for b in ctx.bank_accounts}
    # Reconstruct effective opening facts as of the requested day. A current
    # is_reversed flag alone cannot erase the still-effective old opening from
    # the earlier historical month; explicit posted reversal links determine it.
    opening_query = ctx.db.query(models.OpeningBalance).filter_by(account_id=account_id)
    if ctx.as_of is not None:
        opening_query = opening_query.filter(models.OpeningBalance.date_l1 <= ctx.as_of)
    opening = {}
    uncertain_opening = []
    for ob in opening_query.all():
        original = [move for move in ctx.originals_by_source.get((EntityType.OPENING_BALANCE.value, ob.id), [])
                    if not move.is_reversal]
        if ob.is_reversed:
            if ctx.as_of is None or any(move.id in ctx.reversed_ids for move in original):
                continue
            # A later posted reversal explains the still-active earlier record.
            # Missing history is not evidence that its business amount is zero.
            from models_finance import AccountMove
            later = ctx.db.query(AccountMove.id).filter(
                AccountMove.ledger_id == ctx.ledger_id, AccountMove.state == "posted",
                AccountMove.is_reversal.is_(True), AccountMove.reversed_entry_id.in_([m.id for m in original]),
                AccountMove.date_l1 > ctx.as_of).first()
            if later is None:
                uncertain_opening.append(ob)
                continue
        opening[ob.id] = ob
    expected_by_bank = defaultdict(lambda: _ZERO)
    actual_by_bank = defaultdict(lambda: _ZERO)
    expected_opening_by_bank = defaultdict(lambda: _ZERO)
    actual_opening_by_bank = defaultdict(lambda: _ZERO)
    expected_refs, actual_refs = defaultdict(list), defaultdict(list)
    gaps = []
    total_expected = _ZERO
    expected_complete = True
    unknown_expected = False
    unknown_movement_expected = False
    allocated_opening_banks = set()
    transaction_expected_by_bank = defaultdict(lambda: _ZERO)
    transaction_expected_unknown = False
    opening_expected_total = _ZERO
    tx_expected_total = _ZERO

    def gap(side, kind, identity, amount, reason, *, bank=None):
        gaps.append({"side": side, "source_type": kind, "source_id": identity,
                     "bank_account_id": bank, "amount": _money(amount), "reason": reason})

    if len(opening) > 1:
        expected_complete = False
        unknown_expected = True
        transaction_expected_unknown = True
        gap("expected", EntityType.OPENING_BALANCE.value, None, None, "同一账本有多份有效期初，唯一有效版本待核")
    for ob in uncertain_opening:
        expected_complete = False
        unknown_expected = True
        transaction_expected_unknown = True
        gap("expected", EntityType.OPENING_BALANCE.value, ob.id, _amount(ob.bank_balance_l1),
            "当前期初已作废但缺少可核实的实际反向凭证日期")

    allocation_model = getattr(models, "OpeningBalanceBankAllocation", None)
    allocations = defaultdict(list)
    if opening and allocation_model is not None:
        for row in ctx.db.query(allocation_model).filter(
                allocation_model.account_id == account_id,
                allocation_model.opening_balance_id.in_(opening)).all():
            allocations[row.opening_balance_id].append(row)

    for ob in opening.values():
        value = _amount(ob.bank_balance_l1)
        if value is None:
            expected_complete = False
            unknown_expected = True
            transaction_expected_unknown = True
            gap("expected", EntityType.OPENING_BALANCE.value, ob.id, None, "有效期初银行金额未知")
            continue
        total_expected += value
        opening_expected_total += value
        if value == _ZERO:
            continue  # a known zero opening adds nothing to any bank account
        rows = allocations.get(ob.id, ())
        valid = (getattr(ob, "bank_allocation_status", None) == "allocated" and rows
                 and all(row.bank_account_id in banks and row.amount_l1 is not None and _amount(row.amount_l1) > 0 for row in rows)
                 and len({row.bank_account_id for row in rows}) == len(rows)
                 and sum((_amount(row.amount_l1) for row in rows), _ZERO) == value)
        if not valid:
            unknown_expected = True
            transaction_expected_unknown = True
            gap("expected", EntityType.OPENING_BALANCE.value, ob.id, value,
                "期初总额有来源但分户事实缺失或分配合计不符")
            continue
        for row in rows:
            allocated_opening_banks.add(row.bank_account_id)
            expected_by_bank[row.bank_account_id] += _amount(row.amount_l1)
            expected_opening_by_bank[row.bank_account_id] += _amount(row.amount_l1)
            transaction_expected_by_bank[row.bank_account_id] += _amount(row.amount_l1)
            expected_refs[row.bank_account_id].append((EntityType.OPENING_BALANCE.value, ob.id))

    fee_transactions=defaultdict(list)
    for tx in ctx.bank_transactions:
        fee=tx.source_type==EntityType.BANK_FEE_ENTRY.value
        if fee:
            fee_transactions[tx.source_id].append(tx)
        amount=_signed(tx.transaction_type,tx.amount_l1)
        if amount is None:
            # Fee cash movement is independently expected from the external
            # statement line below, never from this very cash movement.
            if not fee:
                expected_complete=False;unknown_expected=True;unknown_movement_expected=True
            transaction_expected_unknown=True
            gap("expected",EntityType.BANK_ENTRY.value,tx.id,None,"银行流水金额或收支方向未知")
            continue
        tx_expected_total+=amount
        if not fee:
            total_expected+=amount
        if tx.bank_account_id not in banks:
            if not fee:
                unknown_expected=True;unknown_movement_expected=True
            transaction_expected_unknown=True
            gap("expected",EntityType.BANK_ENTRY.value,tx.id,amount,"流水找不到本账银行账户")
            continue
        transaction_expected_by_bank[tx.bank_account_id]+=amount
        if fee:
            continue  # transaction-book/cache validation only; raw fee expected comes from its bank original
        expected_by_bank[tx.bank_account_id]+=amount
        expected_refs[tx.bank_account_id].append((EntityType.BANK_ENTRY.value,tx.id))

    # Legacy cash-flow business rows post to 1002 under the existing journal
    # contract, but have no bank account field. Their independently known total
    # may be included; no bank account is fabricated from the GL or a statement.
    cash_flow_tx_links = defaultdict(list)
    for tx in ctx.bank_transactions:
        if tx.source_type == EntityType.CASH_FLOW.value and tx.source_id is not None:
            cash_flow_tx_links[tx.source_id].append(tx)
    for flow in ctx.cash_flows:
        if flow.is_reversed:
            if ctx.as_of is None:
                continue
            original = ctx.originals_by_source.get((EntityType.CASH_FLOW.value, flow.id), ())
            if any(move.id in ctx.reversed_ids for move in original):
                continue
            from models_finance import AccountMove
            later = ctx.db.query(AccountMove.id).filter(
                AccountMove.ledger_id == ctx.ledger_id, AccountMove.state == "posted",
                AccountMove.is_reversal.is_(True), AccountMove.reversed_entry_id.in_([m.id for m in original]),
                AccountMove.date_l1 > ctx.as_of).first()
            if later is None:
                expected_complete = False
                unknown_expected = True
                unknown_movement_expected = True
                gap("expected", EntityType.CASH_FLOW.value, flow.id, None, "历史资金流水冲红的实际生效日期未核")
                continue
        linked = cash_flow_tx_links.get(flow.id, ())
        if linked:
            # An explicit bank-side link may be the same funding event; never
            # silently add it a second time. Inconsistent or duplicate links
            # need original-event confirmation before a complete total proof.
            if len(linked) != 1 or _signed(linked[0].transaction_type, linked[0].amount_l1) != _signed(flow.type, flow.amount_l1):
                expected_complete = False
                unknown_expected = True
                unknown_movement_expected = True
                gap("expected", EntityType.CASH_FLOW.value, flow.id, None, "历史资金流水与明确银行关联金额或关系不一致")
            continue
        amount = _signed(flow.type, flow.amount_l1)
        if amount is None:
            expected_complete = False
            unknown_expected = True
            unknown_movement_expected = True
            gap("expected", EntityType.CASH_FLOW.value, flow.id, None, "历史资金流水金额或方向未知")
        else:
            total_expected += amount
            if amount:
                unknown_expected = True
                unknown_movement_expected = True
                gap("expected", EntityType.CASH_FLOW.value, flow.id, amount, "历史资金流水没有明确银行分户")

    # Aggregate posted journal lines independently of all expected amounts.
    actual_total = _ZERO
    by_move = {}
    ambiguous_moves = set()
    for move in ctx.ledger_moves:
        lines = [line for line in ctx.lines_by_move.get(move.id, ())
                 if ctx.account_codes.get(line.ledger_account_id) == BANK_DEPOSITS]
        if not lines:
            continue
        if any(line.debit_l2 is None or line.credit_l2 is None for line in lines):
            gap("actual", move.source_type, move.source_id, None, "1002分录金额未知")
            continue
        debit = sum((_amount(line.debit_l2) for line in lines), _ZERO)
        credit = sum((_amount(line.credit_l2) for line in lines), _ZERO)
        amount = signed_by_side(debit, credit, "net")
        if debit and credit:
            ambiguous_moves.add(move.id)
        actual_total += amount
        by_move[move.id] = (move, amount)
    owner = resolve_bank_voucher_owners(ctx.db, account_id, [m for m, _ in by_move.values()], ctx.as_of)
    unknown_actual = any(row["side"] == "actual" for row in gaps)
    unknown_movement_actual = any(row["side"] == "actual" and row["source_type"] != EntityType.OPENING_BALANCE.value for row in gaps)
    actual_total_complete = not unknown_actual and ctx.ledger_id is not None
    unknown_fee_actual = _ZERO
    fee_roots = defaultdict(list)
    for move_id, (move, actual) in by_move.items():
        fact = owner[move_id]
        source_ref = fact.get("source_ref") or {}
        kind = source_ref.get("source_type") or move.source_type
        sid = source_ref.get("source_id") or move.source_id
        if kind == EntityType.BANK_FEE_ENTRY.value:
            fee_roots[int(sid) if str(sid).isdigit() else sid].append((move, actual, fact))
        if fact["status"] != KNOWN or move_id in ambiguous_moves:
            unknown_actual = True
            if kind != EntityType.OPENING_BALANCE.value:
                unknown_movement_actual = True
            gap("actual", kind, sid, actual, "同凭证1002借贷均有金额，无法同一来源明确分银行" if move_id in ambiguous_moves else fact["reason"])
            continue
        if fact["owner_kind"] == "opening_allocations":
            rows = fact["allocations"]
            root_id = fact["original_move_id"]
            original_pair = by_move.get(root_id)
            # Allocation is explicit accounting dimension, not a second GL
            # value. Verify original GL and original source total before splitting.
            raw = ctx.db.query(models.OpeningBalance).filter_by(account_id=account_id, id=int(sid)).first()
            total = _amount(raw.bank_balance_l1) if raw is not None else None
            amounts = [_amount(row["amount_l1"]) for row in rows]
            if (original_pair is None or total is None or any(value is None or value <= 0 for value in amounts)
                    or sum(amounts, _ZERO) != total or original_pair[1] != total
                    or actual != (-total if move.is_reversal else total)):
                unknown_actual = True
                gap("actual", kind, sid, actual, "期初明确分配与实际原/反向1002凭证合计不符")
                continue
            for row, amount in zip(rows, amounts):
                bank = row["bank_account_id"]
                allocated_opening_banks.add(bank)
                actual_by_bank[bank] += -amount if move.is_reversal else amount
                actual_opening_by_bank[bank] += -amount if move.is_reversal else amount
                actual_refs[bank].append((kind, sid))
        else:
            bank = fact["bank_account_id"]
            actual_by_bank[bank] += actual
            actual_refs[bank].append((kind, sid))

    # New generated bank charges have one actual BankTransaction plus one GL
    # voucher. Neither is the independent expected amount: use the exact raw
    # bank statement line, once, via the common original ownership resolver.
    # Historical GL-only/unbound items remain uncovered, not a guessed flow.
    from sqlalchemy import and_,or_
    fee_ids={sid for sid in set(fee_roots)|set(fee_transactions) if type(sid) is int and sid>0}
    declared=and_(ReconciliationItem.action=="generate_entry",ReconciliationItem.resolved.is_(True))
    if ctx.as_of is not None:
        declared=and_(declared,BankReconciliation.period<=ctx.as_of.strftime("%Y-%m"))
    items={item.id:(item,rec) for item,rec in ctx.db.query(ReconciliationItem,BankReconciliation).join(
        BankReconciliation,ReconciliationItem.reconciliation_id==BankReconciliation.id).filter(
        BankReconciliation.account_id==account_id,or_(declared,ReconciliationItem.id.in_(fee_ids))).all()}
    line_claims=Counter(item.source_ids[0] for item,_rec in items.values() if isinstance(item.source_ids,list)
                        and len(item.source_ids)==1 and type(item.source_ids[0]) is int)
    before_fee_sources_complete=expected_complete
    fee_comparisons=[]
    for sid in sorted(set(fee_roots)|set(items)|set(fee_transactions),key=str):
        entries=fee_roots.get(sid,())
        flows=fee_transactions.get(sid,())
        raw=None;reason=None
        if sid in items:
            try:raw=actual_fee_source(ctx.db,account_id,sid)
            except BusinessError as exc:
                if exc.code not in (ErrorCode.DATA_INTEGRITY_ERROR,ErrorCode.TRUTH_SOURCE_FIELD_MISSING,ErrorCode.VALIDATION_ERROR,ErrorCode.ORDER_NOT_FOUND):
                    raise
                reason=exc.data.get("details","未取得原调节项及银行原件的明确依据")
        if raw is not None:
            item,rec,line,day,_production_amount,_direction=raw
            if ctx.as_of is not None and day>ctx.as_of and not entries and not flows:
                continue  # no fee effect yet in this historical cutoff
            if rec.bank_account_id not in banks:
                reason="同账原件的银行分户未取得"
            elif line_claims[line.id]!=1:
                reason="同一银行原件行存在不同补记来源，归属不唯一"
            elif not item.resolved:
                reason="原调节项尚未产生明确完成事实"
            elif not flows:
                reason="历史手续费只有凭证或无可核真实来源流水，不补造"
            elif not line.matched_tx_ids:
                reason="原件缺明确银行流水关联，不按金额或日期猜"
        else:
            item,rec=items.get(sid,(None,None));line=None;day=None
            reason=reason or "缺少同账原调节项及实际原件来源"
        actual_gl=sum((entry[1] for entry in entries),_ZERO) if entries else None
        flow_amounts=[_signed(tx.transaction_type,tx.amount_l1) for tx in flows]
        actual_tx=sum(flow_amounts,_ZERO) if flows and all(value is not None for value in flow_amounts) else None
        basis={"item_id":sid,"bank_account_id":rec.bank_account_id if rec is not None else None,
               "statement_line_id":line.id if line is not None else None,"date":day.isoformat() if day is not None else None,
               "transaction_ids":[tx.id for tx in flows],"voucher_ids":[move.id for move,_amount,_owner in entries],
               "transaction_actual":_money(actual_tx),"voucher_actual":_money(actual_gl)}
        if reason:
            expected_complete=False;unknown_expected=True;unknown_movement_expected=True
            unknown_fee_actual+=actual_gl if actual_gl is not None else _ZERO
            gap("expected",EntityType.BANK_FEE_ENTRY.value,sid,None,reason+"；不以凭证或流水本身作为独立预期")
            fee_comparisons.append({**basis,"expected":None,"transaction_outcome":"uncovered","voucher_outcome":"uncovered","reason":reason})
            continue
        # Read the signed external L1 amount independently, not the engine's
        # calculated ReconciliationItem amount or the newly generated flow.
        external=Decimal(str(line.amount_l1))
        expected=_ZERO if ctx.as_of is not None and day>ctx.as_of else external
        total_expected+=expected
        expected_by_bank[rec.bank_account_id]+=expected
        expected_refs[rec.bank_account_id].append((EntityType.BANK_FEE_ENTRY.value,sid))
        # Same source PK, rigid physical relations. Equal transaction/voucher
        # totals cannot excuse a wrong account, original row, date or duplication.
        tx_link=(len(flows)==1 and line.matched_tx_ids==[flows[0].id] and
                 flows[0].bank_account_id==rec.bank_account_id and
                 flows[0].transaction_date_l1.date()==day and
                 not (flows[0].is_reversed and (ctx.as_of is None or flows[0].reversed_at is None
                      or flows[0].reversed_at.date()<=ctx.as_of)))
        voucher_link=(len(entries)==1 and item.generated_move_id is not None
                      and entries[0][0].id==item.generated_move_id and not entries[0][0].is_reversal
                      and entries[0][0].date_l1==day and entries[0][2]["status"]==KNOWN
                      and entries[0][2]["bank_account_id"]==rec.bank_account_id)
        tx_outcome=("difference" if not tx_link or (actual_tx is not None and actual_tx!=expected) else
                    "matched" if actual_tx==expected else "uncovered")
        # A linked new fee cash flow proves the missing/wrong voucher, but a
        # historical missing generated pointer does not manufacture identity.
        voucher_outcome=("difference" if (actual_gl is not None and actual_gl!=expected) or
                         (item.generated_move_id is not None and not voucher_link) or not entries else
                         "matched" if voucher_link and actual_gl==expected else "uncovered")
        if tx_outcome=="uncovered" or voucher_outcome=="uncovered":
            unknown_expected=True;unknown_movement_expected=True
            gap("expected",EntityType.BANK_FEE_ENTRY.value,sid,expected,"原件金额明确，实际流水或凭证关联仍不完整")
        fee_comparisons.append({**basis,"expected":_money(expected),"transaction_outcome":tx_outcome,
            "voucher_outcome":voucher_outcome,"reason":"按原件实际日期、发生额、原次银行流水与实际1002凭证分别核对；金额一致不代替来源身份"})

    fee_problem_banks={row["bank_account_id"] for row in fee_comparisons
                       if row["transaction_outcome"]!="matched" or row["voucher_outcome"]!="matched"}
    rows = []
    for bank in sorted(banks):
        expected = expected_by_bank[bank]
        actual = actual_by_bank[bank]
        full = not unknown_expected and not unknown_actual and ctx.ledger_id is not None
        outcome = ("matched" if expected == actual and bank not in fee_problem_banks else
                   "uncovered" if expected == actual else "difference") if full else "uncovered"
        movement_expected = expected - expected_opening_by_bank[bank]
        movement_actual = actual - actual_opening_by_bank[bank]
        movement_full = not unknown_movement_expected and not unknown_movement_actual and ctx.ledger_id is not None
        movement_outcome = ("matched" if movement_expected == movement_actual and bank not in fee_problem_banks else
                            "uncovered" if movement_expected == movement_actual else "difference") if movement_full else "uncovered"
        rows.append({"account_id": account_id, "ledger_id": ctx.ledger_id, "bank_account_id": bank,
                     "expected": _money(expected) if full else None, "actual": _money(actual) if full else None,
                     "known_expected_component": _money(expected), "known_actual_component": _money(actual),
                     "transaction_book_expected": None if transaction_expected_unknown else _money(transaction_expected_by_bank[bank]),
                     "movement": {"expected": _money(movement_expected) if movement_full else None,
                                  "actual": _money(movement_actual) if movement_full else None,
                                  "outcome": movement_outcome,
                                  "evidence_identity": "independent" if movement_full and movement_outcome!="uncovered" else "not_checked"},
                     "outcome": outcome, "evidence_identity": "independent" if full and outcome!="uncovered" and bank not in allocated_opening_banks
                     else "allocated_opening" if full and outcome!="uncovered" else "not_checked",
                     "source_refs": _refs(expected_refs[bank] + actual_refs[bank])})
    total_outcome = ("matched" if total_expected == actual_total and not fee_problem_banks else
                     "uncovered" if total_expected==actual_total else "difference") if (
        expected_complete and actual_total_complete) else "uncovered"
    residual_complete = before_fee_sources_complete and actual_total_complete
    status = ("differences_found" if total_outcome == "difference" or any(
        row["transaction_outcome"]=="difference" or row["voucher_outcome"]=="difference" for row in fee_comparisons)
        or any(row["outcome"] == "difference" or row["movement"]["outcome"] == "difference" for row in rows)
        else "needs_review" if gaps or total_outcome == "uncovered" else "passed")
    return {
        "account_id": account_id, "ledger_id": ctx.ledger_id,
        "as_of": ctx.as_of.isoformat() if ctx.as_of is not None else None,
        "status": status,
        "scope": "原始期初分配与银行业务流水独立取数；实际分户只认已过账1002与明确来源。银行原件观察值另核。",
        "accounts": rows, "unassigned_sources": gaps, "fee_source_comparisons":fee_comparisons,
        "transaction_book": {"opening_total": _money(opening_expected_total), "transactions_total": _money(tx_expected_total),
                             "has_unallocated_sources": transaction_expected_unknown},
        "total": {"expected": _money(total_expected) if expected_complete else None,
                  "actual": _money(actual_total) if actual_total_complete else None,
                  "known_expected_component": _money(total_expected),
                  "known_actual_component": _money(actual_total - unknown_fee_actual),
                  "known_source_residual_comparable": bool(residual_complete),
                  "outcome": total_outcome, "evidence_identity": "independent" if total_outcome != "uncovered" else "not_checked",
                  "unknown_fee_actual": _money(unknown_fee_actual)},
    }
