"""Independent opening-balance check, consuming only its own actual/read evidence.

No order/fund checks or report composition are imported. The amount-only
opening inventory value is an explicit numeric output, never a response key.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, time
from decimal import Decimal
from typing import Callable, Mapping, Optional, Sequence

import models
from account_codes import (
    ACCOUNTS_PAYABLE, ACCOUNTS_RECEIVABLE, ACCUMULATED_AMORTIZATION,
    ACCUMULATED_DEPRECIATION, BANK_DEPOSITS, CAPITAL_RESERVE, CASH_ON_HAND,
    FIXED_ASSETS, INTANGIBLE_ASSETS, INVENTORY_GOODS, LONG_TERM_LOANS,
    PAID_IN_CAPITAL, PROFIT_DISTRIBUTION, PROFIT_FOR_YEAR, RETAINED_EARNINGS,
    SURPLUS_RESERVE, TAXES_PAYABLE,
)
from crud.finance._snapshot import LedgerSnapshot
from domain.opening_entries import OPENING_CREDITS, OPENING_DEBITS
from errors import BusinessError, ErrorCode
from models_finance import AccountMove, AccountMoveLine
from operation_result import EntityType
from reports.definitions.balance_sheet import BALANCE_SHEET
from reports.engine import ReportEngine
from services.reconciliation_format import (
    DIRECTION_OVERSTATED, DIRECTION_UNDERSTATED, ITEM_DIFFERENCE, ITEM_PENDING,
    _ZERO, _difference_item, _format_money, _handling, _independent_item,
    _iso_date, _opening_doc, _parse_money, _signed_move_value, _item_summary, _section_status,
)
from services.reconciliation_types import (
    SECTION_LABELS, SECTION_OPENING,
)
from sqlalchemy.orm import Session
from utils import to_decimal
from utils.price import MONEY_TOLERANCE


@dataclass(frozen=True)
class OpeningCheckInputs:
    """Read projection for the opening check, from the original transaction."""
    db: Session
    account_id: int
    ledger_id: Optional[int]
    ledger_view: dict
    opening_balances: Sequence[models.OpeningBalance]
    bank_accounts: Sequence[models.BankAccount]
    stock_moves: Sequence[models.StockMove]
    inventory_snapshot: Optional[Mapping[int, dict]]
    bank_balance_snapshot: Optional[Mapping[int, Decimal]]
    account_codes: Mapping[int, str]
    originals_by_source: Mapping[tuple, list[AccountMove]]
    lines_by_move: Mapping[int, list[AccountMoveLine]]
    effective_originals: Callable[[str, int], list[AccountMove]]
    voucher_views: Callable[[list[AccountMove]], list]


@dataclass(frozen=True)
class OpeningCheckResult:
    """Display section and independent inventory input are separate outputs."""
    section: dict
    unallocated_inventory_value: Decimal


def _opening_expected_lines(opening) -> dict:
    """按期初字段与方向推导应有分录：负值按反方向落行（亏损方向）。"""
    lines = defaultdict(lambda: {"debit": _ZERO, "credit": _ZERO})
    for code, field in OPENING_DEBITS:
        value = to_decimal(getattr(opening, f"{field}_l1"))
        if value > 0:
            lines[code]["debit"] += value
        elif value < 0:
            lines[code]["credit"] += -value
    for code, field in OPENING_CREDITS:
        value = to_decimal(getattr(opening, f"{field}_l1"))
        if value > 0:
            lines[code]["credit"] += value
        elif value < 0:
            lines[code]["debit"] += -value
    return {code: (row["debit"], row["credit"]) for code, row in lines.items()}


def _opening_report_values(ctx: OpeningCheckInputs, opening) -> dict:
    """报表解释口径：只含期初生效凭证、不含起始日及其后日常业务。

    只认 opening_balance 源凭证：期初日期之前的其他业务凭证（如 12 月购置固定资产）
    属于期初日前的日常业务，不应被算进「期初只计一次」的解释里。
    """
    start = datetime.combine(opening.date_l1, time.min)
    view = LedgerSnapshot(
        ctx.db, ctx.account_id,
        bs_cutoff=start, opening_at=start,
        only_source_types=(EntityType.OPENING_BALANCE.value,),
    )
    expected_assets = (
        to_decimal(opening.cash_balance_l1)
        + to_decimal(opening.bank_balance_l1)
        + to_decimal(opening.accounts_receivable_l1)
        + to_decimal(opening.inventory_value_l1)
        + to_decimal(opening.fixed_assets_original_l1)
        - to_decimal(opening.accumulated_depreciation_l1)
        + to_decimal(opening.intangible_assets_original_l1)
        - to_decimal(opening.accumulated_amortization_l1)
    )
    expected_liabilities = (
        to_decimal(opening.accounts_payable_l1)
        + to_decimal(opening.tax_payable_l1)
        + to_decimal(opening.long_term_borrowings_l1)
    )
    expected_equity = to_decimal(opening.paid_in_capital_l1) + to_decimal(opening.retained_earnings_l1)
    mode = "report_engine"
    try:
        result = ReportEngine().execute(BALANCE_SHEET, view)
        actual_assets = to_decimal(result.get("total_assets"))
        actual_liabilities = to_decimal(result.get("total_liabilities"))
        actual_equity = to_decimal(result.get("total_equity"))
        actual_retained = to_decimal(result.get("retained_earnings"))
    except BusinessError as exc:
        if exc.code != ErrorCode.TRUTH_SOURCE_FIELD_MISSING:
            raise
        mode = "ledger_balances"
        actual_assets = (
            view.bal(CASH_ON_HAND) + view.bal(BANK_DEPOSITS) + view.bal(ACCOUNTS_RECEIVABLE)
            + view.bal(INVENTORY_GOODS) + view.bal(FIXED_ASSETS) + view.bal(ACCUMULATED_DEPRECIATION)
            + view.bal(INTANGIBLE_ASSETS) + view.bal(ACCUMULATED_AMORTIZATION)
        )
        actual_liabilities = (
            view.crd(ACCOUNTS_PAYABLE) + view.crd(TAXES_PAYABLE) + view.crd(LONG_TERM_LOANS)
        )
        actual_retained = (
            view.crd(PROFIT_FOR_YEAR) + view.crd(PROFIT_DISTRIBUTION) + view.crd(RETAINED_EARNINGS)
        )
        actual_equity = (
            view.crd(PAID_IN_CAPITAL) + view.crd(CAPITAL_RESERVE) + view.crd(SURPLUS_RESERVE)
            + actual_retained
        )
    return {
        "mode": mode,
        "opening_balance_id": opening.id,
        "opening_date": _iso_date(opening.date_l1),
        "expected": {
            "total_assets": _parse_money(expected_assets),
            "total_liabilities": _parse_money(expected_liabilities),
            "total_equity": _parse_money(expected_equity),
            "retained_earnings": _parse_money(to_decimal(opening.retained_earnings_l1)),
        },
        "actual": {
            "total_assets": _parse_money(actual_assets),
            "total_liabilities": _parse_money(actual_liabilities),
            "total_equity": _parse_money(actual_equity),
            "retained_earnings": _parse_money(actual_retained),
        },
    }


def check_opening(ctx: OpeningCheckInputs) -> OpeningCheckResult:
    items = []
    skipped = []
    notes = []
    obs = ctx.opening_balances
    explanation_summary = None
    rollforward = None

    if len(obs) > 1:
        latest = obs[-1]
        doc = _opening_doc(latest)
        items.append(_independent_item(
            section=SECTION_OPENING,
            category="opening_multiple_active",
            category_label="存在多份未冲红期初",
            root_cause="opening_multiple_active",
            root_cause_label="同一账本存在多份未冲红期初余额，不能保证仅一个有效期初影响报表",
            ledger=ctx.ledger_view,
            earliest_date=_iso_date(obs[0].date_l1),
            source_document=doc,
            related_transactions=[],
            related_vouchers=[],
            expected_value="1 份有效期初",
            actual_value=f"{len(obs)} 份",
            difference_amount=None,
            direction=None,
            basis="按账本未冲红期初列表核对；报表按期初日取最新一份，旧期初应已冲红或更正",
            handling_entry=_handling("期初余额", [
                {"label": "查看期初余额", "route": "/financial-reports"},
                {"label": "查看总账凭证", "route": "/finance/books"},
            ]),
            status=ITEM_PENDING,
            notes=[
                f"期初 #{ob.id}：{_iso_date(ob.date_l1)}" for ob in obs
            ],
        ))

    unallocated_total = _ZERO
    opening_items_total = _ZERO
    opening_bank_total = _ZERO
    for opening in obs:
        doc = _opening_doc(opening)
        entry = _handling("期初余额", [
            {"label": f"查看期初余额 {_iso_date(opening.date_l1)}", "route": "/financial-reports"},
            {"label": "查看总账凭证", "route": "/finance/books"},
        ])
        opening_bank_total += to_decimal(opening.bank_balance_l1)

        # 1) 生效凭证逐行核对（含负值反方向）
        expected_lines = _opening_expected_lines(opening)
        effective = ctx.effective_originals(EntityType.OPENING_BALANCE.value, opening.id)
        has_any_voucher = bool(
            ctx.originals_by_source.get((EntityType.OPENING_BALANCE.value, opening.id)))
        actual_lines = defaultdict(lambda: {"debit": _ZERO, "credit": _ZERO})
        for move in effective:
            for line in ctx.lines_by_move.get(move.id, []):
                code = ctx.account_codes.get(line.ledger_account_id)
                if not code:
                    continue
                actual_lines[code]["debit"] += to_decimal(line.debit_l2)
                actual_lines[code]["credit"] += to_decimal(line.credit_l2)
        if ctx.ledger_id is not None:
            all_codes = sorted(set(expected_lines) | set(actual_lines))
            for code in all_codes:
                exp_debit, exp_credit = expected_lines.get(code, (_ZERO, _ZERO))
                act_debit = actual_lines[code]["debit"] if code in actual_lines else _ZERO
                act_credit = actual_lines[code]["credit"] if code in actual_lines else _ZERO
                exp_net = exp_debit - exp_credit
                act_net = act_debit - act_credit
                if abs(exp_net - act_net) <= MONEY_TOLERANCE:
                    continue
                if not effective and not has_any_voucher:
                    actual_value = None
                    missing = True
                    diff_amount = None
                    direction = DIRECTION_UNDERSTATED
                else:
                    actual_value = _format_money(act_net)
                    missing = False
                    diff_amount = _format_money(abs(act_net - exp_net))
                    direction = (
                        DIRECTION_OVERSTATED if act_net > exp_net else DIRECTION_UNDERSTATED
                    )
                items.append(_independent_item(
                    status=ITEM_DIFFERENCE,
                    section=SECTION_OPENING,
                    category="opening_voucher_line",
                    category_label="期初生效凭证科目金额",
                    root_cause="opening_voucher_line_mismatch",
                    root_cause_label="按期初字段与方向推导的分录净额，与按来源生效的期初凭证科目净额不一致",
                    ledger=ctx.ledger_view,
                    earliest_date=_iso_date(opening.date_l1),
                    source_document=doc,
                    related_transactions=[],
                    related_vouchers=ctx.voucher_views(
                        ctx.originals_by_source.get((EntityType.OPENING_BALANCE.value, opening.id), [])),
                    expected_value=_format_money(exp_net),
                    actual_value=actual_value,
                    actual_display=actual_value if actual_value is not None else "未找到",
                    missing_actual=missing,
                    difference_amount=diff_amount,
                    direction=direction,
                    basis=(
                        f"按期初 #{opening.id} 字段推导科目 {code} 应为"
                        f"借 {_format_money(exp_debit)} / 贷 {_format_money(exp_credit)}（净额 {_format_money(exp_net)}），"
                        "与生效期初凭证比较；负值按反方向落行"
                    ),
                    handling_entry=entry,
                    key_suffix=f"code:{code}",
                    notes=[f"科目：{code}"],
                ))

        # 2) 期初库存明细（仅有金额的期初单列，不假定数量为零）
        item_moves = [
            m for m in ctx.stock_moves
            if m.source_type == EntityType.PRODUCT_OPENING.value and m.source_id == opening.id
        ]
        item_value = sum((_signed_move_value(m) for m in item_moves), _ZERO)
        opening_items_total += item_value
        declared_inventory = to_decimal(opening.inventory_value_l1)
        if declared_inventory > 0 and not item_moves:
            items.append(_independent_item(
                section=SECTION_OPENING,
                category="opening_amount_only",
                category_label="仅有金额的期初",
                root_cause="opening_inventory_amount_only",
                root_cause_label="期初登记了库存金额但未找到商品明细，库存数量无法独立核对",
                ledger=ctx.ledger_view,
                earliest_date=_iso_date(opening.date_l1),
                source_document=doc,
                related_transactions=[],
                related_vouchers=[],
                expected_value=_format_money(declared_inventory),
                actual_value=None,
                actual_display="未找到",
                missing_actual=True,
                difference_amount=None,
                direction=None,
                basis="仅有金额的期初单列待核，不假定数量为零；未分摊金额单独计入总账存货核对口径",
                handling_entry=entry,
                status=ITEM_PENDING,
                notes=[
                    "仅有金额的期初：不假定数量为零，库存数量不做核对。",
                    f"该金额 {_format_money(declared_inventory)} 元未分摊到商品，单独计入总账存货核对。",
                ],
            ))
            unallocated_total += declared_inventory
        elif abs(item_value - declared_inventory) > MONEY_TOLERANCE:
            diff = declared_inventory - item_value
            actual_value = _format_money(item_value) if item_moves else None
            items.append(_independent_item(
                status=ITEM_DIFFERENCE,
                section=SECTION_OPENING,
                category="opening_inventory_items",
                category_label="期初库存明细金额",
                root_cause="opening_inventory_items_mismatch",
                root_cause_label="按已确认期初版本库存金额，与期初入库明细合计不一致",
                ledger=ctx.ledger_view,
                earliest_date=_iso_date(opening.date_l1),
                source_document=doc,
                related_transactions=[],
                related_vouchers=[],
                expected_value=_format_money(declared_inventory),
                actual_value=actual_value,
                actual_display=actual_value if actual_value is not None else "未找到",
                missing_actual=actual_value is None,
                difference_amount=_format_money(abs(diff)),
                direction=DIRECTION_OVERSTATED if diff < 0 else DIRECTION_UNDERSTATED,
                basis="依据已确认期初版本的库存金额，与期初入库明细（商品数量×成本）合计比较",
                handling_entry=entry,
                notes=[f"期初 #{opening.id} 库存金额 {_format_money(declared_inventory)} 元，明细合计 {_format_money(item_value)} 元"],
            ))
            unallocated_total += diff

        # 3) 期初银行余额未落账户
        if to_decimal(opening.bank_balance_l1) > 0 and not ctx.bank_accounts:
            items.append(_independent_item(
                section=SECTION_OPENING,
                category="opening_bank_unallocated",
                category_label="期初银行余额未落账户",
                root_cause="opening_bank_unallocated",
                root_cause_label="期初登记了银行存款但账本没有银行账户，期初资金无分户依据",
                ledger=ctx.ledger_view,
                earliest_date=_iso_date(opening.date_l1),
                source_document=doc,
                related_transactions=[],
                related_vouchers=[],
                expected_value=_format_money(opening.bank_balance_l1),
                actual_value=None,
                actual_display="未找到",
                missing_actual=True,
                difference_amount=None,
                direction=None,
                basis="期初银行余额应有对应银行账户承接；没有账户时只确认总账汇总层级",
                handling_entry=entry,
                status=ITEM_PENDING,
                notes=["期初银行余额已入总账 1002，但账本没有银行账户可承接余额。"],
            ))

    # 4) 报表解释单独校验期初只计一次（单一有效期初时执行）
    if len(obs) == 1 and ctx.ledger_id is not None:
        opening = obs[0]
        explanation = _opening_report_values(ctx, opening)
        explanation_summary = {
            "checked": True,
            "mode": explanation["mode"],
            "opening_balance_id": opening.id,
            "opening_date": explanation["opening_date"],
            "total_assets": _format_money(explanation["actual"]["total_assets"]),
            "total_liabilities": _format_money(explanation["actual"]["total_liabilities"]),
            "total_equity": _format_money(explanation["actual"]["total_equity"]),
            "retained_earnings": _format_money(explanation["actual"]["retained_earnings"]),
            "expected": {
                key: _format_money(value) for key, value in explanation["expected"].items()
            },
            "actual": {
                key: _format_money(value) for key, value in explanation["actual"].items()
            },
        }
        doc = _opening_doc(opening)
        entry = _handling("期初余额", [
            {"label": f"查看期初余额 {_iso_date(opening.date_l1)}", "route": "/financial-reports"},
            {"label": "查看总账凭证", "route": "/finance/books"},
        ])
        for field_key, label in (
            ("total_assets", "报表解释资产总计"),
            ("total_liabilities", "报表解释负债合计"),
            ("total_equity", "报表解释所有者权益合计"),
            ("retained_earnings", "报表解释留存收益"),
        ):
            expected_value = explanation["expected"][field_key]
            actual_value = explanation["actual"][field_key]
            diff_item = _difference_item(
                kind="money", expected=expected_value, actual=actual_value,
                higher_is_overstated=True,
                section=SECTION_OPENING,
                category="opening_report_explanation",
                category_label=label,
                root_cause="opening_report_explanation_mismatch",
                root_cause_label=(
                    "报表解释按期初生效凭证计算的期初数，与按期初字段推导的应有数不一致；"
                    "期初只应计一次，重复凭证或多份期初会让期初数翻倍"
                ),
                ledger=ctx.ledger_view,
                earliest_date=_iso_date(opening.date_l1),
                source_document=doc,
                related_transactions=[],
                related_vouchers=ctx.voucher_views(
                    ctx.originals_by_source.get((EntityType.OPENING_BALANCE.value, opening.id), [])),
                basis=(
                    f"报表解释口径只含期初当日生效凭证（{explanation['mode']}）："
                    f"按期初 #{opening.id} 字段推导应为 {_format_money(expected_value)} 元，"
                    f"实际报表解释为 {_format_money(actual_value)} 元"
                ),
                handling_entry=entry,
                key_suffix=field_key,
                notes=[f"字段：{label}"],
            )
            if diff_item is not None:
                items.append(diff_item)

    # 5) 期初叠加后续业务概览（只读）
    if obs:
        current_inventory = None
        if ctx.inventory_snapshot is not None:
            current_inventory = sum(
                (to_decimal(row.get("total_value")) for row in ctx.inventory_snapshot.values()), _ZERO)
        current_bank = None
        if ctx.bank_balance_snapshot is not None:
            current_bank = sum(
                (to_decimal(v) for v in ctx.bank_balance_snapshot.values()), _ZERO)
        rollforward = {
            "opening_inventory_items_value": _format_money(opening_items_total),
            "opening_inventory_unallocated_value": _format_money(unallocated_total),
            "opening_bank_balance": _format_money(opening_bank_total),
            "current_inventory_value": _format_money(current_inventory) if current_inventory is not None else None,
            "current_bank_balance": _format_money(current_bank) if current_bank is not None else None,
            "note": "期初叠加后续业务的逐项核对见库存成本与资金往来分项",
        }

    if not obs:
        notes.append("账本未登记期初余额，期初核对无需执行。")

    section = {
        "key": SECTION_OPENING,
        "label": SECTION_LABELS[SECTION_OPENING],
        "status": _section_status(items),
        "summary": _item_summary(items),
        "items": items,
        "report_explanation": explanation_summary,
        "rollforward": rollforward,
        "coverage": {
            "scanned": {
                "active_openings": len(obs),
                "opening_item_moves": sum(
                    1 for m in ctx.stock_moves
                    if m.source_type == EntityType.PRODUCT_OPENING.value
                ),
            },
            "skipped": skipped,
            "checked_categories": (
                [
                    "opening_multiple_active", "opening_voucher_line",
                    "opening_amount_only", "opening_inventory_items",
                    "opening_bank_unallocated",
                ] + (
                    ["opening_report_explanation"]
                    if len(obs) == 1 and ctx.ledger_id is not None else []
                )
                if obs else []
            ),
            "note": (
                "以已确认期初版本为依据核对生效凭证、资金与库存，报表解释单独校验期初只计一次，"
                "亏损方向按负值反方向核对；核对只读，不改历史记录。"
            ),
        },
        "notes": notes,
    }

    return OpeningCheckResult(section=section, unallocated_inventory_value=unallocated_total)
