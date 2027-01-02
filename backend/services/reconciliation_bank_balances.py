"""银行原件、分户、总账银行与现金余额的独立核对。"""
from __future__ import annotations

from account_codes import CASH_ON_HAND
from enums import PaymentMethod
from operation_result import EntityType
from services.bank_independent_evidence import bank_book_evidence
from services.observation_period import (
    SKIP_KIND_HISTORICAL_CUTOFF,
    SKIP_KIND_KEY_FACT_MISSING,
)
from services.reconciliation_evidence import (
    EVIDENCE_DIFFERENCE,
    EVIDENCE_MATCHED,
    EVIDENCE_UNCOVERED,
    ObjectEvidenceCollector,
    _source_ref_dicts,
)
from services.reconciliation_format import (
    _ZERO,
    ITEM_DIFFERENCE,
    _bank_account_doc,
    _difference_item,
    _direction,
    _format_money,
    _handling,
    _independent_item,
    _ledger_doc,
    _parse_money,
)
from services.reconciliation_types import SECTION_FUNDS
from services.reconciliation_views import BankBalanceFacts
from utils import to_decimal


def check_bank_balances(ctx: BankBalanceFacts, evidence: ObjectEvidenceCollector, items: list, skipped: list):
    # ── 银行分户账载、独立应有数与全账1002分开；缓存并非外部独立凭据 ──
    bank_book = bank_book_evidence(ctx)
    for fee in bank_book.get("fee_source_comparisons",()):
        identity=fee.get("item_id")
        if type(identity) is not int or identity<=0:continue
        doc={"kind":EntityType.BANK_FEE_ENTRY.value,"kind_label":"银行原件补记费用/利息","id":identity,
             "no":f"银行调节原项 #{identity}","date":fee.get("date"),"found":True,"route":"/bank-reconcile",
             "route_label":"银行原件及调节表","name":None,"status":None,"status_label":None,"lines":[]}
        scope="同一明确银行原件行的实际L1发生额，分别比较原次银行资金流水及有来源的1002实际凭证；不同原件或来源不相抵"
        refs=_source_ref_dicts([(EntityType.BANK_FEE_ENTRY.value,identity)]+[
            (EntityType.BANK_ENTRY.value,ident) for ident in fee.get("transaction_ids",())])
        for label,side in (("实际银行流水","transaction"),("实际1002凭证","voucher")):
            outcome=fee[side+"_outcome"];expected=fee.get("expected");actual=fee.get(side+"_actual")
            if outcome==EVIDENCE_DIFFERENCE:
                delta=_format_money(abs(_parse_money(expected)-_parse_money(actual))) if expected is not None and actual is not None else None
                items.append(_independent_item(status=ITEM_DIFFERENCE, section=SECTION_FUNDS,category="bank_fee_source",
                    category_label="银行原件费用/利息来源",root_cause="bank_fee_source_mismatch",
                    root_cause_label=f"原银行原件与{label}的金额或来源关系不符",ledger=ctx.ledger_view,earliest_date=doc["date"],
                    source_document=doc,related_transactions=[],related_vouchers=ctx.voucher_views([
                        ctx.moves_by_id[ident] for ident in fee.get("voucher_ids",()) if ident in ctx.moves_by_id]),
                    expected_value=expected,actual_value=actual,difference_amount=delta,direction=None,
                    basis=fee["reason"],handling_entry=_handling("银行原件",[
                        {"label":"查看银行原件及调节表","route":"/bank-reconcile"},{"label":"查看总账凭证","route":"/finance/books"}]),
                    key_suffix=side))
            evidence.record(section=SECTION_FUNDS,category="bank_fee_source",source_document=doc,key_suffix=side,
                outcome=outcome,expected=expected,actual=actual,source_refs=refs,reason=fee["reason"],scope=scope+"；"+label)
    book_by_bank = {row["bank_account_id"]: row for row in bank_book["accounts"]}
    opening_cash_total = sum((to_decimal(ob.cash_balance_l1) for ob in ctx.opening_balances), _ZERO)
    for bank in ctx.bank_accounts:
        row = book_by_bank[bank.id]
        movement = row["movement"]
        doc = _bank_account_doc(bank)
        scope = "同账银行原始资金流水/已核原件费用与实际1002非期初分录逐户独立对拍，不用余额缓存或对账单期末猜分户"
        if movement["outcome"] == EVIDENCE_DIFFERENCE:
            expected_value, actual_value = _parse_money(movement["expected"]), _parse_money(movement["actual"])
            item = _independent_item(
                status=ITEM_DIFFERENCE,
                expected_value=movement["expected"], actual_value=movement["actual"],
                difference_amount=_format_money(abs(expected_value - actual_value)),
                direction=_direction(expected_value, actual_value, higher_is_overstated=True),
                section=SECTION_FUNDS, category="bank_account_book_movement",
                category_label="银行分户非期初账务金额", root_cause="bank_account_book_movement_mismatch",
                root_cause_label="独立原始银行业务净发生额与明确归属的实际1002凭证净发生额不一致",
                ledger=ctx.ledger_view, earliest_date=None, source_document=doc,
                related_transactions=[], related_vouchers=[], basis=scope,
                handling_entry=_handling("银行分户账务", [{"label": "查看银行流水", "route": "/bank-accounts"},
                                                          {"label": "查看凭证", "route": "/finance/books"}]),
            )
            if item is not None:
                items.append(item)
        evidence.record(section=SECTION_FUNDS, category="bank_account_book_movement", source_document=doc,
                                 outcome=movement["outcome"], expected=movement["expected"], actual=movement["actual"],
                                 evidence_identity=movement["evidence_identity"], scope=scope,
                                 source_refs=row["source_refs"], reason="明确分户仅在本次来源完整时对拍")
    if bank_book["unassigned_sources"]:
        skipped.append({"object": "完整银行分户余额", "reason": "存在未分配期初或凭证/原件来源，完整银行分户余额待核；已验证净发生额和全账1002单列",
                        "categories": [], "kind": "scope"})
    uncovered_movements = [row["bank_account_id"] for row in bank_book["accounts"]
                           if row["movement"]["outcome"] == EVIDENCE_UNCOVERED]
    if uncovered_movements:
        skipped.append({"object": "银行分户独立净发生额", "reason": "非期初来源不完整，不能确认同户净发生额",
                        "categories": ["bank_account_book_movement"], "source_ids": uncovered_movements, "kind": "scope"})

    if ctx.bank_balance_snapshot is not None:
        for bank_account in ctx.bank_accounts:
            expected = book_by_bank[bank_account.id]["transaction_book_expected"]
            if expected is None:
                skipped.append({"object": f"银行账户 #{bank_account.id} 缓存", "reason": "期初银行分户或流水事实不完整，不默认首户",
                                "categories": ["bank_account_balance"], "source_ids": [bank_account.id], "kind": "scope"})
                continue
            expected_balance = _parse_money(expected)
            actual_balance = ctx.bank_balance_snapshot.get(bank_account.id)
            actual_value = to_decimal(actual_balance) if actual_balance is not None else None
            doc = _bank_account_doc(bank_account)
            entry = _handling("银行账户", [
                {"label": f"查看银行账户 {bank_account.bank_name}", "route": "/bank-accounts"},
                {"label": "查看收付款流水", "route": "/funds/transactions"},
                {"label": "查看总账凭证", "route": "/finance/books"},
            ])
            bank_item = _difference_item(
                kind="money", expected=expected_balance, actual=actual_value,
                higher_is_overstated=True,
                section=SECTION_FUNDS,
                category="bank_account_balance",
                category_label="银行账户余额",
                root_cause="bank_account_balance_mismatch",
                root_cause_label="按明确期初分配与逐笔银行流水推导的缓存余额不一致",
                ledger=ctx.ledger_view,
                earliest_date=None,
                source_document=doc,
                related_transactions=[],
                related_vouchers=[],
                basis=f"明确分户期初+本户银行流水净额 = {_format_money(expected_balance)} 元；仅核L4缓存一致性，非外部银行独立证据",
                handling_entry=entry,
            )
            if bank_item is not None:
                bank_item["evidence_identity"] = "cache_consistency"
                items.append(bank_item)
    else:
        skipped.append({
            "object": "银行账户余额",
            "reason": "未提供银行账户余额快照（按截止日期核对时跳过当前缓存）",
            "kind": SKIP_KIND_HISTORICAL_CUTOFF,
            "categories": ["bank_account_balance"],
        })

    # ── 总账资金：总账无分户依据，只确认汇总层级 ──
    if ctx.ledger_id is not None:
        total = bank_book["total"]
        full_bank = total["expected"] is not None and total["actual"] is not None
        residual = not full_bank and total["known_source_residual_comparable"]
        expected_gl_bank = _parse_money(total["expected"] if full_bank else total["known_expected_component"]) if (full_bank or residual) else None
        gl_bank = _parse_money(total["actual"] if full_bank else total["known_actual_component"]) if (full_bank or residual) else None
        scope = ("原始有效期初、银行资金流水、历史资金流水及已绑定原件补记手续费/利息，与全部实际1002过账金额独立比对"
                 if full_bank else "仅核已验证银行来源；未核原件手续费/利息在预期与实际两侧单列排除，非全账1002")
        gl_bank_item = _difference_item(
            kind="money", expected=expected_gl_bank, actual=gl_bank,
            higher_is_overstated=True,
            section=SECTION_FUNDS,
            category="gl_bank_balance",
            category_label="总账银行存款余额（汇总层级）",
            root_cause="gl_bank_balance_mismatch",
            root_cause_label="按期初银行余额与全部资金流水汇总推导的余额，与总账银行存款科目不一致",
            ledger=ctx.ledger_view,
            earliest_date=None,
            source_document=_ledger_doc(ctx.ledger_id, ctx.account),
            related_transactions=[],
            related_vouchers=[],
            basis=scope,
            handling_entry=_handling("总账银行存款", [
                {"label": "查看总账凭证", "route": "/finance/books"},
                {"label": "查看银行账户", "route": "/bank-accounts"},
            ]),
        ) if expected_gl_bank is not None else None
        bank_balance_scope = "full_account" if full_bank else "known_bank_sources_only"
        if gl_bank_item is not None:
            gl_bank_item["balance_scope"] = bank_balance_scope
            items.append(gl_bank_item)
        bank_refs = ([(EntityType.OPENING_BALANCE.value, item.id) for item in ctx.opening_balances]
                     + [(EntityType.BANK_ENTRY.value, item.id) for item in ctx.bank_transactions]
                     + [(EntityType.CASH_FLOW.value, item.id) for item in ctx.cash_flows]
                     + [(EntityType.BANK_FEE_ENTRY.value, fee["item_id"]) for fee in bank_book.get("fee_source_comparisons",())])
        outcome = EVIDENCE_DIFFERENCE if gl_bank_item is not None else (
            EVIDENCE_MATCHED if full_bank and total["outcome"]==EVIDENCE_MATCHED and expected_gl_bank == gl_bank else EVIDENCE_UNCOVERED)
        evidence.record(section=SECTION_FUNDS, category="gl_bank_balance", source_document=_ledger_doc(ctx.ledger_id, ctx.account),
                                 outcome=outcome, expected=expected_gl_bank, actual=gl_bank,
                                 evidence_identity="independent" if full_bank or residual else "not_checked", scope=scope,
                                 source_refs=_source_ref_dicts(bank_refs), balance_scope=bank_balance_scope,
                                 reason="总账汇总独立核对，不作为分户余额证明")
        if not full_bank:
            skipped.append({"object": "总账银行存款核对", "reason": "原始银行来源未完整核实；已知来源差异仍保留，完整1002未核",
                            "categories": ["gl_bank_balance"], "kind": "scope"})

        gl_cash = ctx.gl_balances[CASH_ON_HAND]
        expected_cash = opening_cash_total
        for receipt in ctx.receipts:
            if receipt.bank_account_id is None:
                expected_cash += to_decimal(receipt.amount_l1)
        for payment in ctx.payments:
            if payment.bank_account_id is None and payment.payment_method != PaymentMethod.PRIVATE_ADVANCE:
                expected_cash -= to_decimal(payment.amount_l1)
        gl_cash_item = _difference_item(
            kind="money", expected=expected_cash, actual=gl_cash,
            higher_is_overstated=True,
            section=SECTION_FUNDS,
            category="gl_cash_balance",
            category_label="总账库存现金余额",
            root_cause="gl_cash_balance_mismatch",
            root_cause_label="按期初现金与无银行账户收付款推导的现金余额，与总账库存现金科目不一致",
            ledger=ctx.ledger_view,
            earliest_date=None,
            source_document=_ledger_doc(ctx.ledger_id, ctx.account),
            related_transactions=[],
            related_vouchers=[],
            basis=(
                f"期初现金余额 {_format_money(opening_cash_total)} 元 + 无银行账户收付款净额 = "
                f"{_format_money(expected_cash)} 元，与总账库存现金科目余额比较"
            ),
            handling_entry=_handling("总账库存现金", [
                {"label": "查看总账凭证", "route": "/finance/books"},
            ]),
        )
        if gl_cash_item is not None:
            items.append(gl_cash_item)
    else:
        skipped.append({
            "object": "总账资金余额",
            "reason": "本账本尚未建总账",
            "kind": SKIP_KIND_KEY_FACT_MISSING,
            "categories": ["gl_bank_balance", "gl_cash_balance"],
        })

    return bank_book
