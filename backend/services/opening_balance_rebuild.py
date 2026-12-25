"""期初重建（新期初替换旧期初）的影响范围判定与核对。

新期初替换旧期初分两步收口：
1. 旧期初已影响后续业务（后续出库/入库/成本调整、已过账业务凭证、已月结期间）
   → 拒绝自动替换，并带出影响范围；
2. 旧期初未影响后续业务时，先核对旧期初的总账凭证与逐商品库存流水，再冲红旧期初
   （凭证与库存流水由各自引擎生成反向记录，银行缓存在命令层同事务冲回），
   按新数字重建后复核总账、逐户银行与逐商品库存；任一核对不一致都拒绝落库。

旧期初记录保留为历史（is_reversed=True），原凭证、原库存流水与冲红记录都保留。
"""
from datetime import date, datetime, time
from decimal import Decimal
from typing import Optional

from sqlalchemy import func, or_

import models
from account_codes import BANK_DEPOSITS, INVENTORY_GOODS
from crud.finance.opening_balances import OPENING_CREDITS, OPENING_DEBITS
from enums import SOURCE_REF_TYPE_LABELS
from errors import BusinessError
from models import OpeningBalance, StockMove
from models_finance import AccountMove, AccountMoveLine, AccountPeriod, LedgerAccount
from operation_result import EntityType
from utils import to_decimal
from utils.price import ROUND_HALF_UP

Q2 = Decimal("0.01")

# 期初自身凭证、期末结转/年度结转凭证不算「后续业务凭证」：
# 期初重建要冲红的是期初自己；结转凭证的影响由「已月结期间」单独判定。
_NON_BUSINESS_MOVE_TYPES = (
    EntityType.OPENING_BALANCE.value,
    EntityType.PERIOD_CLOSE.value,
    EntityType.YEAR_CLOSE.value,
)


def _q2(value) -> Decimal:
    return to_decimal(value).quantize(Q2, rounding=ROUND_HALF_UP)


def _as_date(value) -> Optional[date]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return datetime.strptime(str(value)[:10], "%Y-%m-%d").date()


def _month_starts(start: date, end: date):
    cursor = start.replace(day=1)
    while cursor <= end:
        yield cursor
        if cursor.month == 12:
            cursor = cursor.replace(year=cursor.year + 1, month=1, day=1)
        else:
            cursor = cursor.replace(month=cursor.month + 1, day=1)


def list_active_opening_balances(db, account_id: int) -> list[OpeningBalance]:
    """账套内全部未冲红期初，按日期、主键升序。"""
    return db.query(OpeningBalance).filter(
        OpeningBalance.account_id == account_id,
        OpeningBalance.is_reversed == False,
    ).order_by(OpeningBalance.date_l1.asc(), OpeningBalance.id.asc()).all()


def _closed_period_labels(db, account_id: int, start_date: date,
                          end_hint: Optional[date] = None) -> list[str]:
    from finance_integration import get_existing_ledger_id
    from services.accounting_periods import is_period_closed

    ledger_id = get_existing_ledger_id(db, account_id)
    candidates = [start_date, end_hint, date.today()]
    if ledger_id is not None:
        max_move = db.query(func.max(AccountMove.date_l1)).filter(
            AccountMove.ledger_id == ledger_id).scalar()
        max_period = db.query(func.max(AccountPeriod.date_end)).filter(
            AccountPeriod.ledger_id == ledger_id).scalar()
        for value in (max_move, max_period):
            if value is not None:
                candidates.append(_as_date(value))
    max_date = max(d for d in candidates if d is not None)
    if max_date < start_date:
        return []
    labels = []
    for month_start in _month_starts(start_date, max_date):
        if is_period_closed(db, account_id, month_start):
            labels.append(month_start.strftime("%Y-%m"))
    return labels


def analyze_opening_impact(db, account_id: int, openings: list[OpeningBalance],
                           new_date: Optional[date] = None) -> Optional[dict]:
    """旧期初是否已影响后续业务；有影响则返回影响范围，没有返回 None。"""
    from finance_integration import get_existing_ledger_id

    if not openings:
        return None
    earliest = min(opening.date_l1 for opening in openings)
    earliest_at = datetime.combine(earliest, time.min)
    ledger_id = get_existing_ledger_id(db, account_id)

    outbound = 0
    inbound_or_cost = 0
    stock_moves = db.query(StockMove).filter(
        StockMove.account_id == account_id,
        StockMove.move_date_l1 >= earliest_at,
        StockMove.source_type != EntityType.PRODUCT_OPENING.value,
    ).all()
    for move in stock_moves:
        if to_decimal(move.quantity_l1) < 0:
            outbound += 1
        else:
            inbound_or_cost += 1

    business_moves = 0
    business_move_types = []
    if ledger_id is not None:
        rows = db.query(AccountMove.source_type, func.count(AccountMove.id)).filter(
            AccountMove.ledger_id == ledger_id,
            AccountMove.state == "posted",
            AccountMove.date_l1 >= earliest,
            or_(
                AccountMove.source_type.is_(None),
                AccountMove.source_type.notin_(_NON_BUSINESS_MOVE_TYPES),
            ),
        ).group_by(AccountMove.source_type).all()
        for source_type, count in rows:
            business_moves += count
            business_move_types.append({
                "source_type": source_type,
                "label": SOURCE_REF_TYPE_LABELS.get(source_type, source_type or "未知"),
                "count": count,
            })
        business_move_types.sort(key=lambda row: (-row["count"], row["label"]))

    bank_transactions = db.query(func.count(models.BankTransaction.id)).filter(
        models.BankTransaction.account_id == account_id,
        models.BankTransaction.transaction_date_l1 >= earliest_at,
        models.BankTransaction.is_reversed == False,
    ).scalar() or 0

    closed_scan_start = earliest
    if new_date is not None and new_date < closed_scan_start:
        closed_scan_start = new_date
    closed_periods = _closed_period_labels(db, account_id, closed_scan_start, new_date)

    parts = []
    if outbound:
        parts.append(f"后续出库 {outbound} 笔")
    if inbound_or_cost:
        parts.append(f"后续入库/成本调整 {inbound_or_cost} 笔")
    if business_moves:
        breakdown = "、".join(
            f"{row['label']} {row['count']} 张" for row in business_move_types)
        parts.append(f"已过账业务凭证 {business_moves} 张（{breakdown}）")
    if bank_transactions and not business_moves:
        parts.append(f"银行流水 {bank_transactions} 笔")
    if closed_periods:
        parts.append(f"已月结期间 {'、'.join(closed_periods)}")
    if not parts:
        return None

    return {
        "openings": [
            {"id": opening.id, "date": opening.date_l1.isoformat()} for opening in openings
        ],
        "outbound_stock_moves": outbound,
        "inbound_or_cost_stock_moves": inbound_or_cost,
        "business_moves": business_moves,
        "business_move_types": business_move_types,
        "bank_transactions": bank_transactions,
        "closed_periods": closed_periods,
        "impact_summary": "；".join(parts),
    }


def _expected_opening_lines(opening: OpeningBalance) -> dict[str, tuple[Decimal, Decimal]]:
    expected: dict[str, list[Decimal]] = {}
    for code, field in OPENING_DEBITS:
        value = _q2(getattr(opening, f"{field}_l1"))
        if value > 0:
            expected.setdefault(code, [Decimal("0"), Decimal("0")])[0] += value
    for code, field in OPENING_CREDITS:
        value = _q2(getattr(opening, f"{field}_l1"))
        if value > 0:
            expected.setdefault(code, [Decimal("0"), Decimal("0")])[1] += value
    return {code: (_q2(debit), _q2(credit)) for code, (debit, credit) in expected.items()}


def _move_line_totals(db, move_id: int) -> dict[str, tuple[Decimal, Decimal]]:
    rows = db.query(
        LedgerAccount.code, AccountMoveLine.debit_l2, AccountMoveLine.credit_l2,
    ).join(
        AccountMoveLine, AccountMoveLine.ledger_account_id == LedgerAccount.id,
    ).filter(AccountMoveLine.move_id == move_id).all()
    totals: dict[str, list[Decimal]] = {}
    for code, debit, credit in rows:
        bucket = totals.setdefault(code, [Decimal("0"), Decimal("0")])
        bucket[0] += _q2(debit)
        bucket[1] += _q2(credit)
    return {code: (_q2(debit), _q2(credit)) for code, (debit, credit) in totals.items()}


def _describe_line_diff(expected: dict, actual: dict) -> str:
    codes = sorted(set(expected) | set(actual))
    parts = []
    for code in codes:
        exp_debit, exp_credit = expected.get(code, (Decimal("0"), Decimal("0")))
        act_debit, act_credit = actual.get(code, (Decimal("0"), Decimal("0")))
        if (exp_debit, exp_credit) != (act_debit, act_credit):
            parts.append(
                f"{code} 记录 借{exp_debit}/贷{exp_credit} ≠ 凭证 借{act_debit}/贷{act_credit}")
    return "；".join(parts)


def verify_opening_ledger(db, account_id: int, opening: OpeningBalance) -> list[dict]:
    """核对单条未冲红期初的总账凭证：恰好一张正向凭证、未冲红、日期与分录一致。"""
    from finance_integration import get_existing_ledger_id

    mismatches = []
    ledger_id = get_existing_ledger_id(db, account_id)
    if ledger_id is None:
        return [{
            "kind": "ledger",
            "opening_id": opening.id,
            "message": f"旧期初 #{opening.id} 核对失败：总账尚未初始化，查不到期初凭证",
        }]
    moves = db.query(AccountMove).filter(
        AccountMove.ledger_id == ledger_id,
        AccountMove.source_type == EntityType.OPENING_BALANCE.value,
        AccountMove.source_id == opening.id,
        AccountMove.state == "posted",
    ).order_by(AccountMove.id.asc()).all()
    originals = [move for move in moves if not move.is_reversal]
    reversals = [move for move in moves if move.is_reversal]
    if not originals:
        mismatches.append({
            "kind": "ledger",
            "opening_id": opening.id,
            "message": f"旧期初 #{opening.id}（{opening.date_l1}）缺少已过账的期初凭证",
        })
        return mismatches
    if len(originals) > 1:
        ids = "、".join(f"#{move.id}" for move in originals)
        mismatches.append({
            "kind": "ledger",
            "opening_id": opening.id,
            "message": f"旧期初 #{opening.id} 存在多张正向期初凭证（{ids}），无法确定冲红对象",
        })
        return mismatches
    if reversals:
        ids = "、".join(f"#{move.id}" for move in reversals)
        mismatches.append({
            "kind": "ledger",
            "opening_id": opening.id,
            "message": f"旧期初 #{opening.id} 仍标记有效，但凭证已被冲红（{ids}）",
        })
        return mismatches
    original = originals[0]
    if _as_date(original.date_l1) != _as_date(opening.date_l1):
        mismatches.append({
            "kind": "ledger",
            "opening_id": opening.id,
            "message": (
                f"旧期初 #{opening.id} 凭证 #{original.id} 日期 {original.date_l1} "
                f"与期初日期 {opening.date_l1} 不一致"),
        })
    expected = _expected_opening_lines(opening)
    actual = _move_line_totals(db, original.id)
    if expected != actual:
        mismatches.append({
            "kind": "ledger",
            "opening_id": opening.id,
            "message": (
                f"旧期初 #{opening.id} 凭证 #{original.id} 分录与期初记录不一致："
                f"{_describe_line_diff(expected, actual)}"),
        })
    return mismatches


def verify_opening_inventory(db, account_id: int, opening: OpeningBalance) -> list[dict]:
    """核对单条未冲红期初的逐商品库存流水：有明细则合计等于存货总额，无明细只允许总额为 0。"""
    mismatches = []
    moves = db.query(StockMove).filter(
        StockMove.account_id == account_id,
        StockMove.source_type == EntityType.PRODUCT_OPENING.value,
        StockMove.source_id == opening.id,
    ).order_by(StockMove.id.asc()).all()
    reversals = db.query(StockMove.id).filter(
        StockMove.account_id == account_id,
        StockMove.source_type == f"{EntityType.PRODUCT_OPENING.value}_reversal",
        StockMove.source_id == opening.id,
    ).all()
    if reversals:
        ids = "、".join(f"#{row[0]}" for row in reversals)
        mismatches.append({
            "kind": "inventory",
            "opening_id": opening.id,
            "message": f"旧期初 #{opening.id} 仍标记有效，但库存流水已冲红（{ids}）",
        })
        return mismatches

    inventory_value = _q2(opening.inventory_value_l1)
    if not moves:
        if inventory_value != 0:
            mismatches.append({
                "kind": "inventory",
                "opening_id": opening.id,
                "message": (
                    f"旧期初 #{opening.id} 存货总额 {inventory_value} 没有逐商品库存流水，"
                    "无法核对逐商品库存"),
            })
        return mismatches

    moves_total = sum((_q2(move.total_cost_l2) for move in moves), Decimal("0"))
    if _q2(moves_total) != inventory_value:
        mismatches.append({
            "kind": "inventory",
            "opening_id": opening.id,
            "message": (
                f"旧期初 #{opening.id} 逐商品库存流水合计 {_q2(moves_total)} "
                f"与存货总额 {inventory_value} 不一致"),
        })
    for move in moves:
        if to_decimal(move.quantity_l1) <= 0:
            mismatches.append({
                "kind": "inventory",
                "opening_id": opening.id,
                "message": f"旧期初 #{opening.id} 库存流水 #{move.id} 数量 {move.quantity_l1} 非法",
            })
        product = db.query(models.Product.id).filter(
            models.Product.id == move.product_id,
            models.Product.account_id == account_id,
        ).first()
        if product is None:
            mismatches.append({
                "kind": "inventory",
                "opening_id": opening.id,
                "message": f"旧期初 #{opening.id} 库存流水 #{move.id} 指向的商品 #{move.product_id} 不存在",
            })
            continue
        inv_row = db.query(models.Inventory.id).filter(
            models.Inventory.account_id == account_id,
            models.Inventory.product_id == move.product_id,
        ).first()
        if inv_row is None:
            mismatches.append({
                "kind": "inventory",
                "opening_id": opening.id,
                "message": (
                    f"旧期初 #{opening.id} 库存流水 #{move.id} 对应商品 #{move.product_id} "
                    "缺少库存缓存行"),
            })
    return mismatches


def verify_openings_before_rebuild(db, account_id: int,
                                   openings: list[OpeningBalance]) -> list[dict]:
    """重建前逐条核对旧期初的总账凭证与逐商品库存流水。"""
    mismatches = []
    for opening in openings:
        mismatches.extend(verify_opening_ledger(db, account_id, opening))
        mismatches.extend(verify_opening_inventory(db, account_id, opening))
    return mismatches


def ledger_net_for_code(db, account_id: int, code: str) -> Decimal:
    """账套某科目全部已过账分录的净额（借 - 贷）。"""
    from finance_integration import get_existing_ledger_id

    ledger_id = get_existing_ledger_id(db, account_id)
    if ledger_id is None:
        return Decimal("0")
    debit_sum, credit_sum = db.query(
        func.coalesce(func.sum(AccountMoveLine.debit_l2), 0),
        func.coalesce(func.sum(AccountMoveLine.credit_l2), 0),
    ).join(
        AccountMove, AccountMove.id == AccountMoveLine.move_id,
    ).join(
        LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id,
    ).filter(
        AccountMove.ledger_id == ledger_id,
        AccountMove.state == "posted",
        LedgerAccount.code == code,
    ).first()
    return _q2(debit_sum) - _q2(credit_sum)


def stock_aggregates(db, account_id: int) -> dict[int, tuple[Decimal, Decimal]]:
    """按商品聚合全部库存流水（数量、金额），取唯一 L2 聚合入口。"""
    from reports.inventory import stock_components

    moves = db.query(StockMove).filter(
        StockMove.account_id == account_id,
    ).order_by(StockMove.id.asc()).all()
    aggregates, _ = stock_components(moves)
    return {pid: (_q2(qty), _q2(value)) for pid, (qty, value) in aggregates.items()}


def reverse_opening_stock_moves(db, account_id: int, opening: OpeningBalance,
                                operator: str = "user") -> int:
    """冲红旧期初的逐商品库存流水，返回冲红的流水条数。"""
    from engine_inventory import InventoryEngine

    moves = db.query(StockMove).filter(
        StockMove.account_id == account_id,
        StockMove.source_type == EntityType.PRODUCT_OPENING.value,
        StockMove.source_id == opening.id,
    ).order_by(StockMove.id.asc()).all()
    engine = InventoryEngine(db)
    move_at = datetime.combine(opening.date_l1, time.min)
    for move in moves:
        engine.reverse(
            account_id=account_id,
            product_id=move.product_id,
            quantity=int(abs(to_decimal(move.quantity_l1))),
            unit_cost=to_decimal(move.unit_cost_l2),
            source_type=EntityType.PRODUCT_OPENING.value,
            source_id=opening.id,
            operator=operator,
            move_date=move_at,
            total_cost_override=to_decimal(move.total_cost_l2),
        )
    return len(moves)


def _combined_line_totals(db, move_ids: list[int]) -> dict[str, tuple[Decimal, Decimal]]:
    totals: dict[str, list[Decimal]] = {}
    for move_id in move_ids:
        for code, (debit, credit) in _move_line_totals(db, move_id).items():
            bucket = totals.setdefault(code, [Decimal("0"), Decimal("0")])
            bucket[0] += debit
            bucket[1] += credit
    return {code: (_q2(debit), _q2(credit)) for code, (debit, credit) in totals.items()}


def verify_rebuild_result(db, account_id: int, old_openings: list[OpeningBalance],
                          new_opening: OpeningBalance, item_plan: list[tuple[int, int, Decimal]],
                          pre_stock: dict[int, tuple[Decimal, Decimal]],
                          pre_ledger_nets: dict[str, Decimal],
                          old_bank_sum: Decimal, new_bank: Decimal,
                          old_inventory_sum: Decimal, new_inventory: Decimal) -> list[dict]:
    """重建后复核：旧期初凭证/库存已冲红、新期初凭证/库存成对、总账与逐商品库存对得上。"""
    from finance_integration import get_existing_ledger_id
    from rules.runtime_checks import enforce_rules

    mismatches = []
    ledger_id = get_existing_ledger_id(db, account_id)

    # 1. 旧期初凭证与原库存流水必须成对冲红（原 + 冲红净额为 0），记录保留为历史
    old_moves_by_product: dict[int, list[Decimal]] = {}
    for opening in old_openings:
        if ledger_id is not None:
            moves = db.query(AccountMove).filter(
                AccountMove.ledger_id == ledger_id,
                AccountMove.source_type == EntityType.OPENING_BALANCE.value,
                AccountMove.source_id == opening.id,
                AccountMove.state == "posted",
            ).order_by(AccountMove.id.asc()).all()
            originals = [move for move in moves if not move.is_reversal]
            reversals = [move for move in moves if move.is_reversal]
            if len(originals) != 1 or len(reversals) != 1:
                mismatches.append({
                    "kind": "ledger",
                    "opening_id": opening.id,
                    "message": (
                        f"旧期初 #{opening.id} 冲红后凭证数量异常：正向 {len(originals)} 张、"
                        f"冲红 {len(reversals)} 张，应为各 1 张"),
                })
            else:
                original, reversal = originals[0], reversals[0]
                if reversal.reversed_entry_id != original.id:
                    mismatches.append({
                        "kind": "ledger",
                        "opening_id": opening.id,
                        "message": (
                            f"旧期初 #{opening.id} 冲红凭证 #{reversal.id} 未指向原凭证 #{original.id}"),
                    })
                if _as_date(reversal.date_l1) != _as_date(opening.date_l1):
                    mismatches.append({
                        "kind": "ledger",
                        "opening_id": opening.id,
                        "message": (
                            f"旧期初 #{opening.id} 冲红凭证 #{reversal.id} 日期 {reversal.date_l1} "
                            f"与期初日期 {opening.date_l1} 不一致"),
                    })
                combined = _combined_line_totals(db, [original.id, reversal.id])
                unbalanced = [
                    code for code, (debit, credit) in combined.items()
                    if debit != credit
                ]
                if unbalanced:
                    mismatches.append({
                        "kind": "ledger",
                        "opening_id": opening.id,
                        "message": (
                            f"旧期初 #{opening.id} 原凭证 #{original.id} 与冲红凭证 #{reversal.id} "
                            f"未完全抵消，科目 {'、'.join(sorted(unbalanced))} 仍有余额"),
                    })

        original_stock_moves = db.query(StockMove).filter(
            StockMove.account_id == account_id,
            StockMove.source_type == EntityType.PRODUCT_OPENING.value,
            StockMove.source_id == opening.id,
        ).order_by(StockMove.id.asc()).all()
        for original_move in original_stock_moves:
            bucket = old_moves_by_product.setdefault(original_move.product_id, [Decimal("0"), Decimal("0")])
            bucket[0] += _q2(original_move.quantity_l1)
            bucket[1] += _q2(original_move.total_cost_l2)
            reversal_move = db.query(StockMove).filter(
                StockMove.account_id == account_id,
                StockMove.source_type == f"{EntityType.PRODUCT_OPENING.value}_reversal",
                StockMove.source_id == opening.id,
                StockMove.product_id == original_move.product_id,
            ).order_by(StockMove.id.desc()).first()
            if reversal_move is None:
                mismatches.append({
                    "kind": "inventory",
                    "opening_id": opening.id,
                    "message": (
                        f"旧期初 #{opening.id} 商品 #{original_move.product_id} "
                        f"库存流水 #{original_move.id} 缺少冲红流水"),
                })
                continue
            if _q2(reversal_move.quantity_l1) != -_q2(original_move.quantity_l1):
                mismatches.append({
                    "kind": "inventory",
                    "opening_id": opening.id,
                    "message": (
                        f"旧期初 #{opening.id} 商品 #{original_move.product_id} 冲红数量 "
                        f"{reversal_move.quantity_l1} 与原流水数量 {original_move.quantity_l1} 不抵消"),
                })
            if _q2(reversal_move.total_cost_l2) != _q2(original_move.total_cost_l2):
                mismatches.append({
                    "kind": "inventory",
                    "opening_id": opening.id,
                    "message": (
                        f"旧期初 #{opening.id} 商品 #{original_move.product_id} 冲红金额 "
                        f"{reversal_move.total_cost_l2} 与原流水金额 {original_move.total_cost_l2} 不一致"),
                })
            if _as_date(reversal_move.move_date_l1) != _as_date(opening.date_l1):
                mismatches.append({
                    "kind": "inventory",
                    "opening_id": opening.id,
                    "message": (
                        f"旧期初 #{opening.id} 商品 #{original_move.product_id} 冲红流水日期 "
                        f"{reversal_move.move_date_l1} 与期初日期 {opening.date_l1} 不一致"),
                })

    # 2. 新期初凭证必须与新期初记录逐分录一致，且未被冲红
    mismatches.extend(verify_opening_ledger(db, account_id, new_opening))

    # 3. 新期初逐商品库存流水必须与明细成对
    new_moves_by_product: dict[int, list[Decimal]] = {}
    for product_id, quantity, unit_cost in item_plan:
        line_amount = _q2(Decimal(quantity) * to_decimal(unit_cost))
        bucket = new_moves_by_product.setdefault(product_id, [Decimal("0"), Decimal("0")])
        bucket[0] += Decimal(quantity)
        bucket[1] += line_amount
        move = db.query(StockMove).filter(
            StockMove.account_id == account_id,
            StockMove.source_type == EntityType.PRODUCT_OPENING.value,
            StockMove.source_id == new_opening.id,
            StockMove.product_id == product_id,
        ).order_by(StockMove.id.desc()).first()
        if move is None:
            mismatches.append({
                "kind": "inventory",
                "opening_id": new_opening.id,
                "message": f"新期初 #{new_opening.id} 商品 #{product_id} 缺少期初入库流水",
            })
            continue
        if _q2(move.quantity_l1) != Decimal(quantity):
            mismatches.append({
                "kind": "inventory",
                "opening_id": new_opening.id,
                "message": (
                    f"新期初 #{new_opening.id} 商品 #{product_id} 入库数量 {move.quantity_l1} "
                    f"与明细数量 {quantity} 不一致"),
            })
        if _q2(move.total_cost_l2) != line_amount:
            mismatches.append({
                "kind": "inventory",
                "opening_id": new_opening.id,
                "message": (
                    f"新期初 #{new_opening.id} 商品 #{product_id} 入库金额 {move.total_cost_l2} "
                    f"与明细金额 {line_amount} 不一致"),
            })

    # 4. 逐商品库存流水：重建后的聚合 = 重建前 - 旧期初流水 + 新期初明细
    post_stock = stock_aggregates(db, account_id)
    affected_products = sorted(
        set(pre_stock) | set(old_moves_by_product) | set(new_moves_by_product))
    for product_id in affected_products:
        pre_qty, pre_value = pre_stock.get(product_id, (Decimal("0"), Decimal("0")))
        old_qty, old_value = old_moves_by_product.get(product_id, (Decimal("0"), Decimal("0")))
        new_qty, new_value = new_moves_by_product.get(product_id, (Decimal("0"), Decimal("0")))
        expected_qty = _q2(pre_qty - old_qty + new_qty)
        expected_value = _q2(pre_value - old_value + new_value)
        actual_qty, actual_value = post_stock.get(product_id, (Decimal("0"), Decimal("0")))
        if (actual_qty, actual_value) != (expected_qty, expected_value):
            mismatches.append({
                "kind": "inventory",
                "opening_id": new_opening.id,
                "message": (
                    f"商品 #{product_id} 库存流水核对不一致：预期数量 {expected_qty}、金额 {expected_value}，"
                    f"实际数量 {actual_qty}、金额 {actual_value}"),
            })
        try:
            enforce_rules(db, ["AS-03"], {"product_id": product_id})
        except BusinessError as exc:
            mismatches.append({
                "kind": "inventory",
                "opening_id": new_opening.id,
                "message": f"商品 #{product_id} 库存缓存与流水不一致：{exc.message}",
            })

    # 5. 总账 1002/1405 净额按重建前后差额复核
    expected_1002 = _q2(pre_ledger_nets.get(BANK_DEPOSITS, Decimal("0")) - old_bank_sum + new_bank)
    actual_1002 = ledger_net_for_code(db, account_id, BANK_DEPOSITS)
    if actual_1002 != expected_1002:
        mismatches.append({
            "kind": "ledger",
            "opening_id": new_opening.id,
            "message": (
                f"总账 {BANK_DEPOSITS} 净额核对不一致：预期 {expected_1002}，实际 {actual_1002}"),
        })
    expected_1405 = _q2(
        pre_ledger_nets.get(INVENTORY_GOODS, Decimal("0")) - old_inventory_sum + new_inventory)
    actual_1405 = ledger_net_for_code(db, account_id, INVENTORY_GOODS)
    if actual_1405 != expected_1405:
        mismatches.append({
            "kind": "ledger",
            "opening_id": new_opening.id,
            "message": (
                f"总账 {INVENTORY_GOODS} 净额核对不一致：预期 {expected_1405}，实际 {actual_1405}"),
        })
    post_stock_value = _q2(sum(
        (value for quantity, value in post_stock.values() if quantity > 0),
        Decimal("0"),
    ))
    if actual_1405 != post_stock_value:
        mismatches.append({
            "kind": "inventory",
            "opening_id": new_opening.id,
            "message": (
                f"总账 {INVENTORY_GOODS} 净额 {actual_1405} 与逐商品库存估值合计 "
                f"{post_stock_value} 不一致"),
        })
    return mismatches
