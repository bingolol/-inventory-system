"""期初重建（新期初替换旧期初）的影响范围判定与核对。

新期初替换旧期初分两步收口：
1. 旧期初已影响后续业务（后续出库/入库/成本调整、已过账业务凭证、已月结期间）
   → 拒绝自动替换，并带出影响范围；
2. 旧期初未影响后续业务时，先核对旧期初的总账凭证与逐商品库存流水，再冲红旧期初
   （凭证与库存流水由各自引擎生成反向记录，银行缓存在命令层同事务冲回），
   按新数字重建后复核总账、逐户银行与逐商品库存；任一核对不一致都拒绝落库。

旧期初记录保留为历史（is_reversed=True），原凭证、原库存流水与冲红记录都保留。
"""
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Optional

from sqlalchemy import func, or_

import models
from account_codes import BANK_DEPOSITS, INVENTORY_GOODS
from crud.base import require_explicit_operator
from domain.opening_entries import OPENING_CREDITS, OPENING_DEBITS, OPENING_FIELDS
from enums import AccountMoveState, SOURCE_REF_TYPE_LABELS
from errors import BusinessError, ErrorCode
from models import OpeningBalance, StockMove
from models_finance import AccountMove, AccountMoveLine, AccountPeriod, LedgerAccount
from operation_result import EntityType
from utils import Q2, to_decimal
from utils.price import ROUND_HALF_UP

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


def _month_end(month_start: date) -> date:
    if month_start.month == 12:
        next_start = month_start.replace(year=month_start.year + 1, month=1, day=1)
    else:
        next_start = month_start.replace(month=month_start.month + 1, day=1)
    return next_start - timedelta(days=1)


def affected_periods(old_openings: list[OpeningBalance], new_date: date) -> list[str]:
    """更正会影响到的月份：旧期初最早日期到新期初日期之间逐月列出。"""
    dates = [opening.date_l1 for opening in old_openings] + [new_date]
    start = min(dates).replace(day=1)
    end = max(dates)
    return [month.strftime("%Y-%m") for month in _month_starts(start, end)]


def _money_text(value) -> Optional[str]:
    if value is None:
        return None
    return format(_q2(value), "f")


def _qty_text(value) -> Optional[str]:
    if value is None:
        return None
    return format(_q2(value), "f")


def _values_from_cmd(cmd) -> dict:
    return {field: getattr(cmd, field) for field in OPENING_FIELDS}


def _values_from_opening(opening: OpeningBalance) -> dict:
    return {field: getattr(opening, f"{field}_l1") for field in OPENING_FIELDS}


def _totals_from_values(values: dict) -> dict:
    cash = to_decimal(values["cash_balance"])
    bank = to_decimal(values["bank_balance"])
    receivable = to_decimal(values["accounts_receivable"])
    inventory = to_decimal(values["inventory_value"])
    fixed_assets = to_decimal(values["fixed_assets_original"])
    depreciation = to_decimal(values["accumulated_depreciation"])
    intangible = to_decimal(values["intangible_assets_original"])
    amortization = to_decimal(values["accumulated_amortization"])
    payable = to_decimal(values["accounts_payable"])
    tax = to_decimal(values["tax_payable"])
    long_term = to_decimal(values["long_term_borrowings"])
    capital = to_decimal(values["paid_in_capital"])
    retained = to_decimal(values["retained_earnings"])
    total_assets = (cash + bank + receivable + inventory + fixed_assets - depreciation
                    + intangible - amortization)
    total_liabilities = payable + tax + long_term
    total_equity = capital + retained
    return {
        "total_assets": total_assets,
        "total_liabilities": total_liabilities,
        "total_equity": total_equity,
    }


def opening_total_assets(openings: list[OpeningBalance]) -> Decimal:
    total = Decimal("0")
    for opening in openings:
        total += _totals_from_values(_values_from_opening(opening))["total_assets"]
    return _q2(total)


def _opening_summary(opening: OpeningBalance) -> dict:
    totals = _totals_from_values(_values_from_opening(opening))
    return {
        "id": opening.id,
        "date": opening.date_l1.isoformat(),
        "bank_balance": _money_text(opening.bank_balance_l1),
        "inventory_value": _money_text(opening.inventory_value_l1),
        "total_assets": _money_text(totals["total_assets"]),
        "total_liabilities": _money_text(totals["total_liabilities"]),
        "total_equity": _money_text(totals["total_equity"]),
    }


def _stock_totals(aggregates: dict) -> tuple[Decimal, Decimal]:
    quantity = sum((qty for qty, _value in aggregates.values()), Decimal("0"))
    value = sum((value for _qty, value in aggregates.values()), Decimal("0"))
    return _q2(quantity), _q2(value)


def _old_opening_stock_totals(db, account_id: int,
                              active_openings: list[OpeningBalance]) -> tuple[Decimal, Decimal]:
    opening_ids = [opening.id for opening in active_openings]
    moves = db.query(StockMove).filter(
        StockMove.account_id == account_id,
        StockMove.source_type == EntityType.PRODUCT_OPENING.value,
        StockMove.source_id.in_(opening_ids),
    ).all()
    quantity = sum((to_decimal(move.quantity_l1) for move in moves), Decimal("0"))
    value = sum((to_decimal(move.total_cost_l2) for move in moves), Decimal("0"))
    return _q2(quantity), _q2(value)


def list_active_opening_balances(db, account_id: int) -> list[OpeningBalance]:
    """账套内全部未冲红期初，按日期、主键升序。"""
    return db.query(OpeningBalance).filter(
        OpeningBalance.account_id == account_id,
        OpeningBalance.is_reversed == False,
    ).order_by(OpeningBalance.date_l1.asc(), OpeningBalance.id.asc()).all()


def _closed_period_labels(db, account_id: int, start_date: date,
                          end_hint: Optional[date] = None) -> list[str]:
    from services.general_ledger_identity import get_existing_ledger_id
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
    from services.general_ledger_identity import get_existing_ledger_id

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
    from services.general_ledger_identity import get_existing_ledger_id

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


def resolve_opening_items(db, account_id: int, items, inventory_value) -> list[tuple[int, int, Decimal]]:
    """校验期初存货明细并与存货总额配对，返回 (product_id, quantity, unit_cost) 清单。

    期初创建与更正预览共用同一入口：预览列出的问题就是正式提交时会遇到的问题。
    """
    item_plan: list[tuple[int, int, Decimal]] = []
    if not items:
        return item_plan
    seen: set[int] = set()
    items_total = Decimal("0")
    for raw in items:
        get = (lambda key: raw.get(key)) if isinstance(raw, dict) else (lambda key: getattr(raw, key))
        product_id = int(get("product_id"))
        quantity = int(get("quantity"))
        unit_cost = to_decimal(get("unit_cost"))
        if product_id <= 0 or quantity <= 0:
            raise BusinessError(
                code=ErrorCode.OPENING_BALANCE_ITEM_INVALID,
                data={"details": f"期初存货明细有非法行：product_id={product_id}, quantity={quantity}"},
                ai_instruction="STOP_RETRYING. 期初明细的数量必须大于 0，商品 ID 必须真实存在。",
            )
        if product_id in seen:
            raise BusinessError(
                code=ErrorCode.OPENING_BALANCE_ITEM_INVALID,
                data={"details": f"期初存货明细里商品 {product_id} 出现了多次，请合并成一行"},
                ai_instruction="STOP_RETRYING. 同一商品只能有一行期初明细。",
            )
        seen.add(product_id)
        product = db.query(models.Product).filter(
            models.Product.id == product_id,
            models.Product.account_id == account_id,
        ).first()
        if product is None:
            raise BusinessError(
                code=ErrorCode.PRODUCT_NOT_FOUND, data={"product_id": product_id},
                ai_instruction="STOP_RETRYING. 期初明细里的商品不在当前账本，先建商品再建期初。",
            )
        if not product.track_inventory_l3:
            raise BusinessError(
                code=ErrorCode.OPENING_BALANCE_ITEM_INVALID,
                data={"details": f"商品 {product.name} 不跟踪库存，不能进期初存货明细"},
                ai_instruction="STOP_RETRYING. 只有跟踪库存的商品才能有期初数量。",
            )
        # 0 成本期初入库会让这批库存没有成本基础（出库成本、毛利都算不出来），
        # 与盘盈入库的零成本拦截同口径：先给出真实单价，或改走采购入库。
        if unit_cost <= 0:
            raise BusinessError(
                code=ErrorCode.OPENING_BALANCE_ITEM_INVALID,
                data={"details": (
                    f"期初存货明细里商品 {product.name} 的单位成本是 {unit_cost}："
                    "按 0 成本建期初会让这批库存没有成本基础，后续出库成本与毛利都无法计算。"
                )},
                ai_instruction=(
                    "STOP_RETRYING. 期初存货需要非零成本：填真实的进货单价（unit_cost>0）；"
                    "拿不到单价的存货先不要进期初，等采购入库时再建立成本。"
                ),
            )
        line_amount = (Decimal(quantity) * unit_cost).quantize(Q2, rounding=ROUND_HALF_UP)
        items_total += line_amount
        item_plan.append((product_id, quantity, unit_cost))

    items_total = items_total.quantize(Q2, rounding=ROUND_HALF_UP)
    inventory_quantized = to_decimal(inventory_value).quantize(Q2, rounding=ROUND_HALF_UP)
    diff = (items_total - inventory_quantized).quantize(Q2, rounding=ROUND_HALF_UP)
    if diff != Decimal("0"):
        raise BusinessError(
            code=ErrorCode.BALANCE_SHEET_UNBALANCED,
            data={
                "items_total": str(items_total),
                "inventory_value": str(inventory_quantized),
                "difference": str(diff),
                "details": (
                    f"期初存货明细合计 {items_total} 与存货总额 inventory_value "
                    f"{inventory_quantized} 不一致，差额 {diff}。"
                    "两处描述的是同一批存货，必须对上；差额只能来自舍入尾差。"
                ),
            },
            ai_instruction=(
                "STOP_RETRYING. 期初存货明细与存货总额不平：先核对每个商品的数量与单价，"
                "或修正 inventory_value，不要用默认值把差额抹平。"
            ),
        )
    return item_plan


def collect_rebuild_state(db, account_id: int, active_openings: list[OpeningBalance],
                          bank_accounts: list, pre_bank_balances: dict[int, Decimal]) -> dict:
    """重建前快照与核对：旧期初凭证/库存、逐户银行与总账是否对得上。

    bank_accounts 与 pre_bank_balances 由出口层（命令/路由，L4 读取声明所在处）传入，
    服务层不直接读 BankAccount.balance_l4。
    """
    from services.general_ledger_identity import get_existing_ledger_id

    mismatches = verify_openings_before_rebuild(db, account_id, active_openings)
    old_bank_sum = sum(
        (to_decimal(opening.bank_balance_l1) for opening in active_openings),
        Decimal("0"),
    ).quantize(Q2, rounding=ROUND_HALF_UP)
    old_inventory_sum = sum(
        (to_decimal(opening.inventory_value_l1) for opening in active_openings),
        Decimal("0"),
    ).quantize(Q2, rounding=ROUND_HALF_UP)
    ledger_initialized = get_existing_ledger_id(db, account_id) is not None
    ledger_1002 = ledger_net_for_code(db, account_id, BANK_DEPOSITS)
    ledger_1405 = ledger_net_for_code(db, account_id, INVENTORY_GOODS)
    from services.opening_bank_allocations import allocation_snapshot
    old_bank_allocations = {}
    old_bank_pending = Decimal("0.00")
    try:
        old_bank_allocations, old_bank_pending = allocation_snapshot(db, active_openings)
    except BusinessError as exc:
        mismatches.append({"kind": "bank", "message": exc.data.get("details") or exc.message})
    bank_total = sum(pre_bank_balances.values(), Decimal("0.00")).quantize(Q2, rounding=ROUND_HALF_UP)
    if bank_total + old_bank_pending != ledger_1002:
        mismatches.append({
            "kind": "bank",
            "message": (
                f"逐户银行核对不一致：账户余额 {bank_total} + 有据待分配期初 {old_bank_pending} "
                f"与总账 {BANK_DEPOSITS} 净额 {ledger_1002} 不一致"),
        })
    for bank_id, amount in old_bank_allocations.items():
        if bank_id not in pre_bank_balances or pre_bank_balances[bank_id] < amount:
            mismatches.append({
                "kind": "bank",
                "message": f"银行账户 #{bank_id} 无法按实际原分配冲回期初 {amount}，请核对来源",
            })
    return {
        "mismatches": mismatches,
        "old_bank_sum": old_bank_sum,
        "old_bank_allocations": old_bank_allocations,
        "old_bank_pending": old_bank_pending,
        "old_inventory_sum": old_inventory_sum,
        "bank_accounts": bank_accounts,
        "pre_bank_balances": pre_bank_balances,
        "ledger_initialized": ledger_initialized,
        "ledger_1002": ledger_1002,
        "ledger_1405": ledger_1405,
        "pre_stock": stock_aggregates(db, account_id),
    }


def ledger_net_for_code(db, account_id: int, code: str) -> Decimal:
    """账套某科目全部已过账分录的净额（借 - 贷）。"""
    from services.general_ledger_identity import get_existing_ledger_id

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
    from domain.stock_valuation import stock_components

    moves = db.query(StockMove).filter(
        StockMove.account_id == account_id,
    ).order_by(StockMove.id.asc()).all()
    aggregates, _ = stock_components(moves)
    return {pid: (_q2(qty), _q2(value)) for pid, (qty, value) in aggregates.items()}


def reverse_opening_stock_moves(db, account_id: int, opening: OpeningBalance,
                                operator: str) -> int:
    """冲红旧期初的逐商品库存流水，返回冲红的流水条数。"""
    from engine_inventory import InventoryEngine
    require_explicit_operator(operator)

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
    from services.general_ledger_identity import get_existing_ledger_id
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

    # 6. 更正后复核受影响的后续月份：每月期末期初类凭证累计净额只等于新期初一次
    mismatches.extend(verify_affected_months(db, account_id, old_openings, new_opening))
    return mismatches


def _opening_source_net_until(db, ledger_id: int, code: str, month_end: date) -> Decimal:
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
        AccountMove.source_type == EntityType.OPENING_BALANCE.value,
        AccountMove.date_l1 <= month_end,
        LedgerAccount.code == code,
    ).first()
    return _q2(debit_sum) - _q2(credit_sum)


def verify_affected_months(db, account_id: int, old_openings: list[OpeningBalance],
                           new_opening: OpeningBalance) -> list[dict]:
    """更正后逐月复核：旧期初与原冲红凭证相互抵消，新期初从生效月起只计一次。"""
    from services.general_ledger_identity import get_existing_ledger_id

    ledger_id = get_existing_ledger_id(db, account_id)
    if ledger_id is None:
        return []
    dates = [opening.date_l1 for opening in old_openings] + [new_opening.date_l1]
    start = min(dates).replace(day=1)
    end = max(dates)
    new_date = _as_date(new_opening.date_l1)
    new_bank = _q2(new_opening.bank_balance_l1)
    new_inventory = _q2(new_opening.inventory_value_l1)
    mismatches = []
    for month_start in _month_starts(start, end):
        month_end = _month_end(month_start)
        for code, new_amount in ((BANK_DEPOSITS, new_bank), (INVENTORY_GOODS, new_inventory)):
            expected = new_amount if month_end >= new_date else Decimal("0.00")
            actual = _opening_source_net_until(db, ledger_id, code, month_end)
            if actual != expected:
                mismatches.append({
                    "kind": "ledger",
                    "opening_id": new_opening.id,
                    "message": (
                        f"期初更正后复核 {month_start.strftime('%Y-%m')} 期末：总账 {code} "
                        f"期初类累计净额预期 {expected}，实际 {actual}"),
                })
    return mismatches


def opening_correction_review(db, account_id, cmd, openings, item_plan, bank_plan):
    """Bind the exact writable target to the verified same-ledger old source facts.

    Called after existing full original-source validation by both read preview
    and command, never as an independent posting rule or a cached authority.
    """
    import json
    from domain.idempotency_keys import fingerprint
    from services.general_ledger_identity import get_existing_ledger_id
    from services.opening_bank_allocations import read_allocations

    account = db.query(models.Account).filter_by(id=account_id).one_or_none()
    ledger_id = get_existing_ledger_id(db, account_id)
    if not account or not account.ledger_uid or ledger_id is None or not openings:
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,
                            data={"details": "期初更正缺少已核的账套、总账或活动原件"})

    def number(value):
        if value is None:
            return None
        decimal = to_decimal(value)
        return format(decimal.normalize() if decimal else Decimal(0), "f")

    sources = []
    for opening in openings:
        vouchers = db.query(AccountMove).filter(
            AccountMove.ledger_id == ledger_id,
            AccountMove.source_type == EntityType.OPENING_BALANCE.value,
            AccountMove.source_id == opening.id,
            AccountMove.state == AccountMoveState.POSTED,
            AccountMove.is_reversal.is_(False),
        ).all()
        if opening.account_id != account_id or opening.is_reversed or len(vouchers) != 1:
            raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,
                                data={"details": "期初更正原件与实际已过账凭证不一致"})
        voucher = vouchers[0]
        lines = db.query(AccountMoveLine).filter_by(move_id=voucher.id).order_by(AccountMoveLine.id).all()
        stock = db.query(StockMove).filter_by(
            account_id=account_id, source_type=EntityType.PRODUCT_OPENING.value,
            source_id=opening.id,
        ).order_by(StockMove.id).all()
        sources.append({
            "id": opening.id,
            "date": opening.date_l1.isoformat(),
            "values": {name: number(getattr(opening, name + "_l1")) for name in OPENING_FIELDS},
            "bank_status": opening.bank_allocation_status,
            "bank_items": [(row.id, row.bank_account_id, number(row.amount_l1))
                           for row in read_allocations(db, opening)],
            "voucher": (voucher.id, voucher.date_l1.isoformat(),
                        [(line.id, line.ledger_account_id, number(line.debit_l2), number(line.credit_l2))
                         for line in lines]),
            "stock": [(row.id, row.product_id,
                       row.move_date_l1.isoformat() if row.move_date_l1 is not None else None,
                       number(row.quantity_l1), number(row.unit_cost_l2), number(row.total_cost_l2))
                      for row in stock],
        })
    identity = (account_id, account.ledger_uid, account.lifecycle_revision, ledger_id)
    target = {
        "date": cmd.date,
        "values": {name: number(getattr(cmd, name)) for name in OPENING_FIELDS},
        "items": sorted((pid, qty, number(cost)) for pid, qty, cost in item_plan),
        "bank_items": sorted((fact.bank_account_id, number(fact.amount)) for fact in bank_plan),
    }
    facts = {"identity": identity, "sources": sources, "target": target}
    canonical = json.dumps(facts, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return {
        "account_id": account_id,
        "ledger_uid": account.ledger_uid,
        "expected_current_ids": [opening.id for opening in openings],
        "expected_preview_fingerprint": fingerprint("opening-preview", [canonical]),
    }


def preview_opening_correction(db, account_id: int, cmd, bank_accounts: list,
                               pre_bank_balances: dict[int, Decimal]) -> dict:
    """期初更正前后影响预览（只读）：不落库、不写日志，判断与正式提交共用同一入口。

    bank_accounts 与 pre_bank_balances 由路由（L4 读取声明所在处）传入。
    """
    from services.general_ledger_identity import get_existing_ledger_id
    from services.accounting_periods import is_period_closed, period_label
    from services.opening_balance_lock import posted_business_move_count

    try:
        ob_date = datetime.strptime(cmd.date, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        raise BusinessError(
            code=ErrorCode.OPENING_BALANCE_REQUEST_INVALID,
            data={"details": f"期初日期格式错误：{cmd.date}，应为 YYYY-MM-DD"},
        )

    blocked_reasons: list[dict] = []
    check_failures: list[dict] = []
    values = _values_from_cmd(cmd)
    totals = _totals_from_values(values)
    new_bank = _q2(cmd.bank_balance)
    new_inventory = _q2(cmd.inventory_value)

    if all(_q2(values[field]) == Decimal("0") for field in OPENING_FIELDS):
        blocked_reasons.append({
            "kind": "validation",
            "code": ErrorCode.OPENING_BALANCE_REQUEST_INVALID.value,
            "message": "期初余额全部为 0，本次未登记。若新账确实从零开始，跳过期初，直接记第一笔实际业务。",
        })

    balanced = totals["total_assets"] == totals["total_liabilities"] + totals["total_equity"]
    if not balanced:
        blocked_reasons.append({
            "kind": "validation",
            "code": ErrorCode.BALANCE_SHEET_UNBALANCED.value,
            "message": (
                f"资产负债表不平衡：资产 {_q2(totals['total_assets'])} ≠ "
                f"负债 {_q2(totals['total_liabilities'])} + 权益 {_q2(totals['total_equity'])}"),
        })

    item_plan: list[tuple[int, int, Decimal]] = []
    try:
        item_plan = resolve_opening_items(db, account_id, cmd.items, cmd.inventory_value)
    except BusinessError as exc:
        blocked_reasons.append({
            "kind": "validation",
            "code": exc.code.value,
            "message": exc.data.get("details") or exc.message,
        })

    from services.opening_bank_allocations import resolve_bank_items
    new_bank_plan = ()
    try:
        new_bank_plan = resolve_bank_items(db, account_id, cmd.bank_balance,
                                           getattr(cmd, "bank_items", None),
                                           allow_unique=True, allow_pending=True)
    except BusinessError as exc:
        blocked_reasons.append({
            "kind": "validation", "code": exc.code.value,
            "message": exc.data.get("details") or exc.message,
        })
    new_bank_allocated = sum((f.amount for f in new_bank_plan), Decimal("0.00"))

    if is_period_closed(db, account_id, ob_date):
        label = period_label(ob_date)
        blocked_reasons.append({
            "kind": "period",
            "code": ErrorCode.PERIOD_CLOSED.value,
            "message": (
                f"期间 {label} 已月结，历史期间只读，不能向已月结月份写入期初；"
                "需先按反月结流程处理"),
        })

    active_openings = list_active_opening_balances(db, account_id)
    ledger_initialized = get_existing_ledger_id(db, account_id) is not None
    ledger_1002 = ledger_net_for_code(db, account_id, BANK_DEPOSITS) if ledger_initialized else None
    ledger_1405 = ledger_net_for_code(db, account_id, INVENTORY_GOODS) if ledger_initialized else None
    pre_stock = stock_aggregates(db, account_id)
    stock_qty, stock_value = _stock_totals(pre_stock)
    if bank_accounts:
        bank_accounts_total = sum(
            pre_bank_balances.values(), Decimal("0")).quantize(Q2, rounding=ROUND_HALF_UP)
    else:
        bank_accounts_total = None

    items_view = []
    item_amount_total = Decimal("0")
    for product_id, quantity, unit_cost in item_plan:
        line_amount = _q2(Decimal(quantity) * to_decimal(unit_cost))
        item_amount_total += line_amount
        product = db.query(models.Product).filter(
            models.Product.id == product_id,
            models.Product.account_id == account_id,
        ).first()
        items_view.append({
            "product_id": product_id,
            "product_name": product.name if product is not None else None,
            "quantity": quantity,
            "unit_cost": format(to_decimal(unit_cost), "f"),
            "amount": _money_text(line_amount),
        })
    item_amount_total = _q2(item_amount_total)
    if item_plan:
        new_quantity = _q2(Decimal(sum(quantity for _pid, quantity, _cost in item_plan)))
    elif new_inventory == Decimal("0"):
        new_quantity = Decimal("0")
    else:
        new_quantity = None

    impact = None
    impact_summary = None
    existing_openings = []
    before = None
    changes = None
    requires_confirm = False
    if active_openings:
        existing_openings = [_opening_summary(opening) for opening in active_openings]
        impact = analyze_opening_impact(db, account_id, active_openings, ob_date)
        if impact is not None:
            impact_summary = impact["impact_summary"]
            blocked_reasons.append({
                "kind": "impact",
                "code": ErrorCode.OPENING_BALANCE_REBUILD_BLOCKED.value,
                "message": f"旧期初已影响后续业务，不能自动替换：{impact_summary}",
            })
        state = collect_rebuild_state(
            db, account_id, active_openings, bank_accounts, pre_bank_balances)
        check_failures.extend(state["mismatches"])
        if new_inventory != Decimal("0") and not item_plan:
            check_failures.append({
                "kind": "inventory",
                "message": (
                    f"新期初存货 {new_inventory} 没有逐商品明细，"
                    "重建后总账 1405 与逐商品库存对不上"),
            })
        old_stock_qty, old_stock_value = _old_opening_stock_totals(
            db, account_id, active_openings)
        before_values = {field: Decimal("0") for field in OPENING_FIELDS}
        before_totals = {
            "total_assets": Decimal("0"),
            "total_liabilities": Decimal("0"),
            "total_equity": Decimal("0"),
        }
        for opening in active_openings:
            opening_values = _values_from_opening(opening)
            for field in OPENING_FIELDS:
                before_values[field] += to_decimal(opening_values[field])
            opening_totals = _totals_from_values(opening_values)
            for key in before_totals:
                before_totals[key] += opening_totals[key]
        before = {
            "opening_bank_balance": _money_text(before_values["bank_balance"]),
            "opening_inventory_value": _money_text(before_values["inventory_value"]),
            "opening_total_assets": _money_text(before_totals["total_assets"]),
            "opening_total_liabilities": _money_text(before_totals["total_liabilities"]),
            "opening_total_equity": _money_text(before_totals["total_equity"]),
            "bank_accounts_total": _money_text(bank_accounts_total),
            "inventory_quantity": _qty_text(stock_qty),
            "inventory_stock_value": _money_text(stock_value),
            "ledger_1002": _money_text(ledger_1002),
            "ledger_1405": _money_text(ledger_1405),
        }
        if bank_accounts_total is None:
            after_bank_total = None
        else:
            after_bank_total = _q2(
                bank_accounts_total - sum(state["old_bank_allocations"].values(), Decimal("0.00")) + new_bank_allocated)
        after_stock_qty = (
            _q2(stock_qty - old_stock_qty + new_quantity)
            if new_quantity is not None else None)
        after_stock_value = _q2(stock_value - old_stock_value + item_amount_total)
        after_ledger_1002 = (
            _q2(ledger_1002 - state["old_bank_sum"] + new_bank)
            if ledger_initialized else None)
        after_ledger_1405 = (
            _q2(ledger_1405 - state["old_inventory_sum"] + new_inventory)
            if ledger_initialized else None)
        requires_confirm = True
        changes = {
            "bank_balance": _money_text(_q2(new_bank - before_values["bank_balance"])),
            "inventory_value": _money_text(
                _q2(new_inventory - before_values["inventory_value"])),
            "inventory_quantity": (
                _qty_text(_q2(after_stock_qty - stock_qty))
                if after_stock_qty is not None else None),
            "inventory_stock_value": _money_text(_q2(after_stock_value - stock_value)),
            "total_assets": _money_text(
                _q2(totals["total_assets"] - before_totals["total_assets"])),
            "total_liabilities": _money_text(
                _q2(totals["total_liabilities"] - before_totals["total_liabilities"])),
            "total_equity": _money_text(
                _q2(totals["total_equity"] - before_totals["total_equity"])),
        }
    else:
        business_moves = posted_business_move_count(db, account_id)
        requires_confirm = bool(business_moves)
        if bank_accounts_total is None:
            after_bank_total = None
        else:
            after_bank_total = _q2(bank_accounts_total + new_bank_allocated)
        after_stock_qty = (
            _q2(stock_qty + new_quantity) if new_quantity is not None else None)
        after_stock_value = _q2(stock_value + item_amount_total)
        after_ledger_1002 = (
            _q2(ledger_1002 + new_bank) if ledger_initialized else None)
        after_ledger_1405 = (
            _q2(ledger_1405 + new_inventory) if ledger_initialized else None)

    can_apply = not blocked_reasons and not check_failures
    if not can_apply:
        action = "blocked"
    elif active_openings:
        action = "replace"
    else:
        action = "create"
    periods = (affected_periods(active_openings, ob_date) if active_openings
               else [ob_date.strftime("%Y-%m")])
    after = {
        "date": ob_date.isoformat(),
        "bank_balance": _money_text(new_bank),
        "inventory_value": _money_text(new_inventory),
        "total_assets": _money_text(totals["total_assets"]),
        "total_liabilities": _money_text(totals["total_liabilities"]),
        "total_equity": _money_text(totals["total_equity"]),
        "bank_accounts_total": _money_text(after_bank_total),
        "bank_pending_amount": _money_text(new_bank - new_bank_allocated),
        "bank_items": [{"bank_account_id": f.bank_account_id, "amount": _money_text(f.amount)}
                       for f in new_bank_plan],
        "inventory_quantity": _qty_text(after_stock_qty),
        "inventory_stock_value": _money_text(after_stock_value),
        "ledger_1002": _money_text(after_ledger_1002),
        "ledger_1405": _money_text(after_ledger_1405),
    }
    return {
        "date": ob_date.isoformat(),
        "action": action,
        "can_apply": can_apply,
        "requires_confirm": requires_confirm,
        "balanced": balanced,
        "has_existing": bool(active_openings),
        "total_assets": _money_text(totals["total_assets"]),
        "total_liabilities": _money_text(totals["total_liabilities"]),
        "total_equity": _money_text(totals["total_equity"]),
        "existing_openings": existing_openings,
        "review": opening_correction_review(db, account_id, cmd, active_openings, item_plan, new_bank_plan)
        if can_apply and active_openings else None,
        "before": before,
        "after": after,
        "changes": changes,
        "impact": impact,
        "impact_summary": impact_summary,
        "blocked_reasons": blocked_reasons,
        "check_failures": check_failures,
        "affected_periods": periods,
        "items": items_view,
    }
