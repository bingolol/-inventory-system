"""Reusable accounting-rule checks; no pre-commit orchestration or command dependency."""
from typing import List, Any
from decimal import Decimal
from sqlalchemy.orm import Session
from .dsl import RuleViolation
from .validator import get_rule_by_id
from domain.line_tax import LineTax, summarize_lines
from domain.ledger_sign import signed_by_side
from policy.vat_facts import get_legal_rate_values
from utils.price import MONEY_TOLERANCE
from operation_result import EntityType

TOLERANCE = MONEY_TOLERANCE

def _make_violation(rule_id: str, message: str, fix_hint: str = "", field: str = None, detail: Any = None) -> RuleViolation:
    """构造违规结果"""
    rule = get_rule_by_id(rule_id)
    return RuleViolation(
        rule_id=rule_id,
        rule_name=rule.name if rule else rule_id,
        severity=rule.severity if rule else "ERROR",
        message=message,
        fix_hint=fix_hint,
        field=field,
        detail=detail,
    )


def check_as01(db: Session, context: dict) -> List[RuleViolation]:
    """AS-01 校验:借贷平衡 / BS 恒等式

    context:
    - move_id: 凭证ID → 校验单张凭证 Σ(debit)==Σ(credit)
    - report_date + account_id: → 校验 BS 恒等式 资产==负债+权益
    """
    violations = []
    move_id = context.get("move_id")
    report_date = context.get("report_date")
    account_id = context.get("account_id")

    if move_id:
        from models_finance import AccountMoveLine
        lines = db.query(AccountMoveLine).filter(AccountMoveLine.move_id == move_id).all()
        if not lines:
            return violations
        debit = sum((l.debit_l2 or Decimal("0")) for l in lines)
        credit = sum((l.credit_l2 or Decimal("0")) for l in lines)
        if abs(signed_by_side(debit, credit, 'net')) > TOLERANCE:
            violations.append(_make_violation(
                "AS-01",
                f"凭证 {move_id} 借贷不平:借方 {debit} ≠ 贷方 {credit} "
                f"(差 {signed_by_side(debit, credit, 'net')})",
                fix_hint="检查 AccountMoveLine.debit_l2/credit_l2 金额",
                detail={"move_id": move_id, "debit": float(debit), "credit": float(credit)},
            ))

    if report_date and account_id:
        from services.report_reads import BALANCE_FIELDS, balance_difference, missing_report_field_errors
        from services.report_statements import read_balance_sheet
        try:
            bs = read_balance_sheet(db, account_id, report_date)
        except Exception as e:
            violations.append(_make_violation(
                "AS-01",
                f"BS 生成失败,无法校验恒等式: {e}",
                fix_hint="检查 read_balance_sheet / ReportEngine 路径",
            ))
            return violations
        # 缺键报违规，不折 0：折 0 可能把「不知道权益」算成两边相等而漏报。
        missing = missing_report_field_errors(bs, BALANCE_FIELDS)
        if missing:
            violations.append(_make_violation(
                "AS-01",
                "资产负债表缺金额字段，无法校验恒等式: "
                + "；".join(m.message for m in missing),
                fix_hint="检查资产负债表 DSL 的 total_assets / total_liabilities / total_equity 产出",
                detail={"report_date": str(report_date),
                        "missing_fields": [m.data["field"] for m in missing]},
            ))
            return violations
        total_assets = Decimal(str(bs["total_assets"]))
        total_liabilities = Decimal(str(bs["total_liabilities"]))
        total_equity = Decimal(str(bs["total_equity"]))
        diff = balance_difference(bs)
        if abs(diff) >= TOLERANCE:
            violations.append(_make_violation(
                "AS-01",
                f"BS 不平:资产 {total_assets}，负债 {total_liabilities}，权益 {total_equity}，"
                f"负债与权益列报合计 {bs.get('total_liabilities_and_equity')} (最大差额 {diff})",
                fix_hint="检查报表生成逻辑或凭证数据 cutoff",
                detail={"report_date": str(report_date), "diff": float(diff)},
            ))

    return violations


def check_as02(db: Session, context: dict) -> List[RuleViolation]:
    """AS-02 校验:发票三段平衡

    context:
    - invoice_id: 发票ID
    """
    violations = []
    invoice_id = context.get("invoice_id")
    if not invoice_id:
        return violations

    from models import Invoice
    inv = db.query(Invoice).filter(Invoice.id == invoice_id).first()
    if not inv:
        return violations

    without_tax = inv.amount_without_tax_l1 or Decimal("0")
    tax_amount = inv.tax_amount_l1 or Decimal("0")
    with_tax = inv.amount_with_tax_l1 or Decimal("0")

    # 校验三段平衡
    header = LineTax(net=without_tax, tax=tax_amount, gross=with_tax)
    diff = (header.net + header.tax) - header.gross
    if not header.is_balanced() and abs(diff) > TOLERANCE:
        violations.append(_make_violation(
            "AS-02",
            f"发票 {invoice_id} 三段不平:不含税 {without_tax} + 税额 {tax_amount} ≠ 价税合计 {with_tax} (差 {diff})",
            fix_hint="税额为外部输入（BR-27），三段不平常因票面金额录错；核对 amount_without_tax_l1 / tax_amount_l1 / amount_with_tax_l1",
            field="Invoice.amount_with_tax_l1",
            detail={"invoice_id": invoice_id, "diff": float(diff)},
        ))

    # 校验税率非硬编码(查税率是否合法)；多税率票的整票税率为空。
    # ORM 刚赋值的行税率可能是字符串，比较前统一转 Decimal。
    def _rate(value):
        return Decimal(str(value)) if value is not None else None

    valid_rates = get_legal_rate_values()
    tax_rate = _rate(inv.tax_rate_l1)
    if tax_rate is not None and tax_rate not in valid_rates:
        violations.append(_make_violation(
            "AS-02",
            f"发票 {invoice_id} 税率 {tax_rate} 非法,不在合法税率集 {{0.01, 0.03, 0.06, 0.09, 0.13}} 中",
            fix_hint="检查 Invoice.tax_rate_l1 录入",
            field="Invoice.tax_rate_l1",
            detail={"invoice_id": invoice_id, "tax_rate": float(tax_rate)},
        ))

    items = list(inv.items or [])
    for item in items:
        item_rate = _rate(item.tax_rate_l1)
        if item_rate is None or item_rate not in valid_rates:
            violations.append(_make_violation(
                "AS-02",
                f"发票 {invoice_id} 第 {item.id} 行税率 {item.tax_rate_l1} 非法",
                fix_hint="检查发票行税率录入",
                field="InvoiceItem.tax_rate_l1",
                detail={"invoice_id": invoice_id, "item_id": item.id},
            ))

    # 行税额已落库时，校验行合计与整票三项逐分一致。
    # 固定资产票的占位明细不参与行合计，原值以整票金额为准（ADR-0004 边界）。
    if (inv.related_order_type != EntityType.FIXED_ASSET.value and items
            and all(item.tax_amount_l1 is not None and item.amount_with_tax_l1 is not None
                    for item in items)):
        values = [
            LineTax(
                net=Decimal(str(item.total_price_l1 or 0)),
                tax=Decimal(str(item.tax_amount_l1 or 0)),
                gross=Decimal(str(item.amount_with_tax_l1 or 0)),
            )
            for item in items
        ]
        sum_net, sum_tax, sum_gross = summarize_lines(values)
        if (sum_net != without_tax or sum_tax != tax_amount or sum_gross != with_tax):
            violations.append(_make_violation(
                "AS-02",
                f"发票 {invoice_id} 行合计与整票不平：不含税 {sum_net}/{without_tax}，"
                f"税额 {sum_tax}/{tax_amount}，含税 {sum_gross}/{with_tax}",
                fix_hint="核对发票逐行金额与整票合计，不能用整票金额反推行",
                field="InvoiceItem.amount_with_tax_l1",
                detail={"invoice_id": invoice_id},
            ))
        for item, value in zip(items, values):
            line_diff = (value.net + value.tax - value.gross)
            if not value.is_balanced():
                violations.append(_make_violation(
                    "AS-02",
                    f"发票 {invoice_id} 第 {item.id} 行不含税+行税额≠行含税（差 {line_diff}）",
                    fix_hint="核对行不含税金额、行税额和行含税金额",
                    field="InvoiceItem.amount_with_tax_l1",
                    detail={"invoice_id": invoice_id, "item_id": item.id},
                ))

    return violations


def check_as03(db: Session, context: dict) -> List[RuleViolation]:
    """AS-03 校验:库存账面价值 == Σ(方向 × StockMove.total_cost_l2)

    context:
    - product_id: 商品ID → 校验 Inventory.total_value_l4 == StockMove 求和
    - account_id: 账本ID → 校验所有商品
    """
    violations = []
    product_id = context.get("product_id")
    account_id = context.get("account_id")

    from models import StockMove, Inventory

    if product_id:
        inv = db.query(Inventory).filter(Inventory.product_id == product_id).first()
        if not inv:
            return violations
        moves = db.query(StockMove).filter(StockMove.product_id == product_id).all()
        from domain.stock_valuation import stock_components
        aggregates, _move_ids = stock_components(moves)
        sum_total = aggregates.get(product_id, (Decimal("0"), Decimal("0")))[1]
        diff = (inv.total_value_l4 or Decimal("0")) - sum_total
        if abs(diff) > TOLERANCE:
            violations.append(_make_violation(
                "AS-03",
                f"商品 {product_id} 库存账面价值 {inv.total_value_l4} ≠ StockMove 求和 {sum_total} (差 {diff})",
                fix_hint="检查反向 StockMove.total_cost_l2 是否用原入库金额",
                field="Inventory.total_value_l4",
                detail={"product_id": product_id, "diff": float(diff)},
            ))

    return violations


def check_as06(db: Session, context: dict) -> List[RuleViolation]:
    """AS-06 校验:红字发票金额为负

    context:
    - invoice_id: 红字发票ID
    """
    violations = []
    invoice_id = context.get("invoice_id")
    if not invoice_id:
        return violations

    from models import Invoice
    inv = db.query(Invoice).filter(Invoice.id == invoice_id).first()
    if not inv:
        return violations

    # 判断是否红字发票(发票号含 H- 前缀或金额为负)
    is_red = inv.invoice_no.startswith("H-") or (inv.amount_with_tax_l1 or 0) < 0

    if is_red:
        # 红字发票金额必须为负
        if (inv.amount_without_tax_l1 or 0) > 0:
            violations.append(_make_violation(
                "AS-06",
                f"红字发票 {invoice_id} 不含税金额 {inv.amount_without_tax_l1} 不能为正数",
                fix_hint="检查红字发票创建逻辑",
                field="Invoice.amount_without_tax_l1",
                detail={"invoice_id": invoice_id},
            ))
        if (inv.tax_amount_l1 or 0) > 0:
            violations.append(_make_violation(
                "AS-06",
                f"红字发票 {invoice_id} 税额 {inv.tax_amount_l1} 不能为正数",
                fix_hint="检查红字发票创建逻辑",
                field="Invoice.tax_amount_l1",
                detail={"invoice_id": invoice_id},
            ))

    return violations


def _actual_asset_red_invoice_date(db, original, reversal, rev_date, orig_date):
    """Only a uniquely linked full red asset invoice can establish a later date.

    This is independently rechecked at precommit, not a caller-provided flag.
    All ordinary reversals, including asset disposals, retain the original date.
    """
    import models
    from models_finance import Ledger
    from operation_result import EntityType

    asset_sources = {EntityType.FIXED_ASSET.value, EntityType.FIXED_ASSET_PURCHASE.value}
    if (original.source_type not in asset_sources or reversal.source_type != original.source_type
            or reversal.source_id != original.source_id or reversal.ledger_id != original.ledger_id
            or original.is_reversal or original.state != "posted" or reversal.state != "posted"
            or rev_date < orig_date):
        return False
    ledger = db.get(Ledger, original.ledger_id)
    asset = db.get(models.FixedAsset, original.source_id)
    if ledger is None or not ledger.account_uid or asset is None or asset.start_date_l1 != orig_date:
        return False
    owner = db.query(models.Account).filter_by(id=asset.account_id, ledger_uid=ledger.account_uid).one_or_none()
    if owner is None:
        return False
    blue = db.query(models.Invoice).filter_by(account_id=owner.id, direction="in", is_red_invoice=False,
        related_order_type=EntityType.FIXED_ASSET.value, related_order_id=asset.id).all()
    if len(blue) != 1:
        return False
    red = db.query(models.Invoice).filter_by(account_id=owner.id, direction="in", is_red_invoice=True,
        related_original_invoice_id=blue[0].id).filter(models.Invoice.booked_date_l1.isnot(None)).all()
    if len(red) != 1 or red[0].booked_date_l1 != rev_date or red[0].issue_date_l1.date() != rev_date:
        return False
    return all(getattr(blue[0], field) + getattr(red[0], field) == 0 for field in
               ("amount_without_tax_l1", "tax_amount_l1", "amount_with_tax_l1"))


def check_as15(db: Session, context: dict) -> List[RuleViolation]:
    """AS-15 校验:反向凭证日期与原凭证一致

    context:
    - move_id: 反向凭证ID(新生成的冲红凭证)
    """
    violations = []
    move_id = context.get("move_id")
    if not move_id:
        return violations

    from models_finance import AccountMove

    reversal = db.query(AccountMove).filter(AccountMove.id == move_id).first()
    if not reversal or not reversal.is_reversal or not reversal.reversed_entry_id:
        return violations

    original = db.query(AccountMove).filter(AccountMove.id == reversal.reversed_entry_id).first()
    if not original:
        return violations

    rev_date = reversal.date_l1
    orig_date = original.date_l1

    if hasattr(rev_date, "date"):
        rev_date = rev_date.date() if hasattr(rev_date, "date") else rev_date
    if hasattr(orig_date, "date"):
        orig_date = orig_date.date() if hasattr(orig_date, "date") else orig_date

    if rev_date != orig_date and not _actual_asset_red_invoice_date(db, original, reversal, rev_date, orig_date):
        violations.append(_make_violation(
            "AS-15",
            f"冲红凭证 {move_id} 日期 {rev_date} 与原凭证 {original.id} 日期 {orig_date} 不一致",
            fix_hint="普通冲红应采用原凭证日期；固资原购置异日冲红须核实唯一实际全额红票日期",
            field="AccountMove.date_l1",
            detail={
                "reversal_move_id": move_id,
                "original_move_id": original.id,
                "reversal_date": str(rev_date),
                "original_date": str(orig_date),
            },
        ))

    return violations

ACCOUNTING_CHECKS = {
    "AS-01": check_as01, "AS-02": check_as02, "AS-03": check_as03,
    "AS-06": check_as06, "AS-15": check_as15,
}
