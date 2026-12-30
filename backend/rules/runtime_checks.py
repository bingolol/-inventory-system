"""AS-01~AS-07 运行时校验函数

把 9 条会计实务规则的 invariants 文本变成可执行校验函数,
接收 db session 和 context,返回 RuleViolation 列表。

调用方式:
    from rules import validate_rules_runtime
    violations = validate_rules_runtime(db, "AS-01", {"move_id": 123})

或在测试中:
    vs = validate_rules_runtime(db, "AS-01", {"report_date": date(2026,6,30), "account_id": 1})
    assert not vs  # BS 应平衡

context 字段说明(按规则):
    AS-01: move_id(单张凭证) 或 report_date+account_id(BS 恒等式)
    AS-02: invoice_id
    AS-03: product_id(校验库存账面价值==StockMove求和)
    AS-04: account_id+start_date+end_date(校验期间收入==总账6001)
    AS-05: asset_id(校验月折旧公式) 或 batch_date(批量校验)
    AS-06: invoice_id(校验红字发票金额为负)
    AS-07: asset_id(校验处置凭证用了6301/6701)
"""
import logging
from typing import List, Any, Optional
from decimal import Decimal, ROUND_HALF_UP
from sqlalchemy.orm import Session
from .dsl import RuleViolation
from .validator import get_rule_by_id
from domain.line_tax import LineTax, summarize_lines
from domain.ledger_sign import signed_aml_amount, signed_by_side
from errors import BusinessError, ErrorCode
from policy.vat_facts import get_legal_rate_values
from utils import Q2
from utils.price import MONEY_TOLERANCE
from account_codes import ASSET_DISPOSAL_GAINS, MAIN_BUSINESS_INCOME, TAX_LATE_FEE_EXPENSE
from operation_result import EntityType

TOLERANCE = MONEY_TOLERANCE  # 误差容忍，分档真相源见 utils/price.py

logger = logging.getLogger("inventory")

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


# ═══════════════════════════════════════════════════════════════
# AS-01: 借贷平衡与资产负债恒等式
# ═══════════════════════════════════════════════════════════════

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


# ═══════════════════════════════════════════════════════════════
# AS-02: 价税分离
# ═══════════════════════════════════════════════════════════════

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


# ═══════════════════════════════════════════════════════════════
# AS-03: 移动加权平均法
# ═══════════════════════════════════════════════════════════════

def require_inventory_cache_matches(db, account_id, product_id, *, quantity, value, average, has_history):
    """Independent physical cache check; values on the expected side are L1/L2.

    Neither the inventory cache nor any of its values are returned to callers.
    Missing/nonzero/mismatched historical cache is a discrepancy, not a new
    source or an invitation to overwrite it.
    """
    from models import Inventory
    from errors import BusinessError, ErrorCode
    row = db.query(Inventory).filter_by(account_id=account_id, product_id=product_id).one_or_none()
    if row is None and not has_history and quantity == value == average == 0:
        return
    if row is None or (row.quantity_l4, row.total_value_l4, row.average_cost_l4) != (quantity, value, average):
        raise BusinessError(code=ErrorCode.INVENTORY_COST_BASIS_INVALID, data={
            "details": f"商品 #{product_id} 原库存流水与实际缓存数量/价值/均价不同或缺失，请先核对，不自动覆盖历史来源"})


def ledger_balance_caches_empty(rows):
    """Check actual derived zero rows independently of absence of ledger facts."""
    return all(row.balance_l4 == row.debit_total_l4 == row.credit_total_l4 == 0 for row in rows)


def require_fixed_asset_cache_matches(asset, accumulated):
    """A derived card can only corroborate the original depreciation chain."""
    from errors import BusinessError, ErrorCode
    if asset.accumulated_depreciation_l4 != accumulated:
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR, data={
            "details": f"固定资产 #{asset.id} 累计折旧与实际折旧原流水不一致或历史期初无法确认，需先核对原始依据"})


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
        from reports.inventory import stock_components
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


# ═══════════════════════════════════════════════════════════════
# AS-04: 权责发生制
# ═══════════════════════════════════════════════════════════════

def check_as04(db: Session, context: dict) -> List[RuleViolation]:
    """AS-04 校验:期间收入 == 总账 6001 贷方发生额

    context:
    - account_id + start_date + end_date: 校验期间收入
    """
    violations = []
    account_id = context.get("account_id")
    start_date = context.get("start_date")
    end_date = context.get("end_date")

    if not (account_id and start_date and end_date):
        return violations

    from models_finance import AccountMove, AccountMoveLine, LedgerAccount
    from sqlalchemy import func
    from models import Account, SaleOrder

    # 总账 6001 贷方发生额：必须限定在当前 account 对应的 ledger 下，
    # 否则全局取第一条 6001 会拿到错误账本，导致误报“未过账”。
    account = db.query(Account).filter(Account.id == account_id).first()
    if not account:
        return violations

    from finance_integration import get_existing_ledger
    ledger = get_existing_ledger(db, account.id)
    if not ledger:
        return violations

    la_6001 = db.query(LedgerAccount).filter(
        LedgerAccount.ledger_id == ledger.id,
        LedgerAccount.code == MAIN_BUSINESS_INCOME,
    ).first()
    if not la_6001:
        return violations

    ledger_credit = db.query(func.sum(AccountMoveLine.credit_l2)).join(AccountMove).filter(
        AccountMoveLine.ledger_account_id == la_6001.id,
        AccountMove.date_l1 >= start_date,
        AccountMove.date_l1 <= end_date,
    ).scalar() or Decimal("0")

    # 销售订单总额(禁止用作期间收入,但此处仅作对比)
    order_total = db.query(func.sum(SaleOrder.total_price_l1)).filter(
        SaleOrder.account_id == account_id,
        SaleOrder.sale_date_l1 >= start_date,
        SaleOrder.sale_date_l1 <= end_date,
    ).scalar() or Decimal("0")

    # 架构改造后所有销售订单均由发票驱动，order_total 与发票总额应一致。
    # 此处不直接报违规(差异可能来自退货红冲时序),仅当差异 > 容忍值时提示
    # 真正的违规是报表读 Σ(SaleOrder) 而非总账,由 AS-08/10 静态校验覆盖
    # 这里校验总账 6001 是否有数据(若期间有销售但 6001 为 0,说明未过账)
    if order_total > 0 and ledger_credit == 0:
        violations.append(_make_violation(
            "AS-04",
            f"期间 {start_date}~{end_date} 有销售订单 {order_total} 但总账 6001 贷方为 0,可能未过账",
            fix_hint="检查 FinanceEngine.record_sale 是否调用",
            field="AccountMoveLine.credit_l2",
            detail={"order_total": float(order_total), "ledger_credit": float(ledger_credit)},
        ))

    return violations


# ═══════════════════════════════════════════════════════════════
# AS-05: 折旧与摊销
# ═══════════════════════════════════════════════════════════════

def check_as05(db: Session, context: dict) -> List[RuleViolation]:
    """AS-05 校验:折旧公式 / 累计折旧上限 / 摊销上限

    context:
    - asset_id: 固定资产ID → 校验累计折旧不超原值×(1-残值率)
    - intangible_asset_id: 无形资产ID → 校验累计摊销不超原值
    """
    violations = []

    # ── 固定资产 ──
    asset_id = context.get("asset_id")
    if asset_id:
        from models import FixedAsset
        asset = db.query(FixedAsset).filter(FixedAsset.id == asset_id).first()
        if asset:
            original = asset.original_value_l1 or Decimal("0")
            salvage_rate = asset.salvage_rate_l3 or Decimal("0")
            accum_depr = asset.accumulated_depreciation_l4 or Decimal("0")
            useful_life = asset.useful_life_l3 or 0

            # 累计折旧上限
            max_depr = original * (Decimal("1") - salvage_rate)
            if accum_depr > max_depr + TOLERANCE:
                violations.append(_make_violation(
                    "AS-05",
                    f"资产 {asset_id} 累计折旧 {accum_depr} 超过上限 {max_depr} (原值×(1-残值率))",
                    fix_hint="检查 batch_depreciate 是否超提",
                    field="FixedAsset.accumulated_depreciation_l4",
                    detail={"asset_id": asset_id, "accum": float(accum_depr), "max": float(max_depr)},
                ))

            # 月折旧额公式校验(若 useful_life > 0)
            if useful_life > 0:
                expected_monthly = (original * (Decimal("1") - salvage_rate) / Decimal(str(useful_life))).quantize(Q2, rounding=ROUND_HALF_UP)
                from models import FixedAssetDepreciation
                latest = db.query(FixedAssetDepreciation).filter(
                    FixedAssetDepreciation.asset_id == asset_id
                ).order_by(FixedAssetDepreciation.id.desc()).first()
                if latest and latest.amount_l2:
                    # 按 AS-05 独立复算：尾差可能为正也可能为负。最后一期必须恰抵余值。
                    remaining_before = (max_depr - latest.accumulated_before_l2).quantize(Q2, rounding=ROUND_HALF_UP)
                    expected_final = min(expected_monthly, remaining_before)
                    if (expected_monthly > 0 and remaining_before > expected_monthly
                            and latest.accumulated_before_l2 == expected_monthly * (useful_life - 1)):
                        recorded = db.query(FixedAssetDepreciation).filter_by(
                            account_id=asset.account_id, asset_id=asset_id,
                        ).count()
                        if recorded == useful_life:
                            expected_final = remaining_before
                    actual = latest.amount_l2
                    if actual != expected_final and actual > TOLERANCE:
                        violations.append(_make_violation(
                            "AS-05",
                            f"资产 {asset_id} 月折旧额 {actual} ≠ 本期应提 {expected_final}（常规月额 {expected_monthly}） (原值×(1-残值率)÷寿命)",
                            fix_hint="检查 record_depreciation 计算公式",
                            field="FixedAssetDepreciation.amount_l2",
                            detail={"asset_id": asset_id, "actual": float(actual), "expected": float(expected_monthly), "final": float(expected_final)},
                        ))

    # ── 无形资产 ──
    intangible_asset_id = context.get("intangible_asset_id")
    if intangible_asset_id:
        from models import IntangibleAsset
        asset = db.query(IntangibleAsset).filter(IntangibleAsset.id == intangible_asset_id).first()
        if asset:
            original = asset.original_value_l1 or Decimal("0")
            accum_amort = asset.accumulated_amortization_l4 or Decimal("0")
            useful_life = asset.useful_life_l3 or 0

            # 累计摊销上限：无形资产无残值，上限为原值
            if accum_amort > original + TOLERANCE:
                violations.append(_make_violation(
                    "AS-05",
                    f"无形资产 {intangible_asset_id} 累计摊销 {accum_amort} 超过原值 {original}",
                    fix_hint="检查 batch_amortize 是否超提",
                    field="IntangibleAsset.accumulated_amortization_l4",
                    detail={"asset_id": intangible_asset_id, "accum": float(accum_amort), "max": float(original)},
                ))

            # 月摊销额公式校验
            if useful_life > 0:
                expected_monthly = (original / Decimal(str(useful_life))).quantize(Q2, rounding=ROUND_HALF_UP)
                from models import IntangibleAssetAmortization
                latest = db.query(IntangibleAssetAmortization).filter(
                    IntangibleAssetAmortization.asset_id == intangible_asset_id
                ).order_by(IntangibleAssetAmortization.id.desc()).first()
                if latest and latest.amount_l2:
                    # 尾差：最后一期剩余可摊销金额可能小于月摊销额
                    remaining_before = original - latest.accumulated_before_l2
                    expected_final = min(expected_monthly, remaining_before).quantize(Q2, rounding=ROUND_HALF_UP)
                    actual = latest.amount_l2
                    if actual != expected_monthly and actual != expected_final and actual > TOLERANCE:
                        violations.append(_make_violation(
                            "AS-05",
                            f"无形资产 {intangible_asset_id} 月摊销额 {actual} ≠ 期望 {expected_monthly} 或尾差 {expected_final} (原值÷寿命)",
                            fix_hint="检查 record_amortization 计算公式",
                            field="IntangibleAssetAmortization.amount_l2",
                            detail={"asset_id": intangible_asset_id, "actual": float(actual), "expected": float(expected_monthly), "final": float(expected_final)},
                        ))

    return violations


# ═══════════════════════════════════════════════════════════════
# AS-06: 增值税红字冲减
# ═══════════════════════════════════════════════════════════════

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


# ═══════════════════════════════════════════════════════════════
# AS-07: 固定资产处置损益入营业外收支
# ═══════════════════════════════════════════════════════════════

def check_as07(db: Session, context: dict) -> List[RuleViolation]:
    """AS-07 校验:处置凭证必须用 6301/6701，禁止 6111/6711

    context:
    - asset_id: 固定资产ID(已处置) → 校验处置凭证科目
    """
    violations = []
    asset_id = context.get("asset_id")
    if not asset_id:
        return violations

    from models import FixedAsset
    from models_finance import AccountMove, AccountMoveLine, LedgerAccount

    asset = db.query(FixedAsset).filter(FixedAsset.id == asset_id).first()
    if not asset or asset.status != "报废":
        return violations

    # 查处置凭证
    moves = db.query(AccountMove).filter(
        AccountMove.source_type == EntityType.FIXED_ASSET_DISPOSAL.value,
        AccountMove.source_id == asset_id,
    ).all()

    if not moves:
        return violations  # 无凭证,无法校验

    # 收集所有分录的科目代码
    la_ids = set()
    for m in moves:
        lines = db.query(AccountMoveLine).filter(AccountMoveLine.move_id == m.id).all()
        for l in lines:
            la_ids.add(l.ledger_account_id)

    la_codes = db.query(LedgerAccount.code).filter(LedgerAccount.id.in_(la_ids)).all()
    la_codes = {row[0] for row in la_codes}

    # 禁止 6111/6711
    if ASSET_DISPOSAL_GAINS in la_codes:
        violations.append(_make_violation(
            "AS-07",
            f"资产 {asset_id} 处置凭证用了 6111 资产处置收益,小企业准则应入 6301 营业外收入",
            fix_hint="改 engine_fixed_asset.record_disposal 用 6301/6701",
            field="LedgerAccount.code",
            detail={"asset_id": asset_id, "wrong_code": ASSET_DISPOSAL_GAINS},
        ))
    if TAX_LATE_FEE_EXPENSE in la_codes:
        violations.append(_make_violation(
            "AS-07",
            f"资产 {asset_id} 处置凭证用了 6711（税收滞纳金明细）,小企业准则应入 6701 营业外支出",
            fix_hint="改 engine_fixed_asset.record_disposal 用 6301/6701",
            field="LedgerAccount.code",
            detail={"asset_id": asset_id, "wrong_code": TAX_LATE_FEE_EXPENSE},
        ))

    return violations


# ═══════════════════════════════════════════════════════════════
# AS-15: 冲红凭证日期一致性
# ═══════════════════════════════════════════════════════════════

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

    if rev_date != orig_date:
        violations.append(_make_violation(
            "AS-15",
            f"冲红凭证 {move_id} 日期 {rev_date} 与原凭证 {original.id} 日期 {orig_date} 不一致",
            fix_hint="检查 reverse_journal 的 reversal_date 参数,应使用原凭证日期",
            field="AccountMove.date_l1",
            detail={
                "reversal_move_id": move_id,
                "original_move_id": original.id,
                "reversal_date": str(rev_date),
                "original_date": str(orig_date),
            },
        ))

    return violations


# ═══════════════════════════════════════════════════════════════
# 独立校验工具（非 AS-XX 规则，供运维/测试/月结调用）
# ═══════════════════════════════════════════════════════════════

def check_global_balance(db: Session, context: dict = None) -> List[RuleViolation]:
    """全局借贷平衡校验：所有 posted 凭证 Σ(debit) == Σ(credit)

    独立工具函数，不依赖单张凭证校验（AS-01 move_id 模式）。
    用于月结/运维/测试做整体兜底校验，发现 AS-01 漏检或 DB 直写导致的失衡。

    context:
    - ledger_id: 可选，限定账本
    - start_date / end_date: 可选，限定日期范围
    - move_id: 可选，限定单张凭证（等价于 AS-01 move_id 模式，但走独立路径）
    - include_draft: 可选，默认 False（仅 posted 凭证），True 时含 draft
    """
    context = context or {}
    violations = []

    from models_finance import AccountMove, AccountMoveLine
    from sqlalchemy import func

    q = db.query(
        func.sum(AccountMoveLine.debit_l2).label("total_debit"),
        func.sum(AccountMoveLine.credit_l2).label("total_credit"),
    ).join(AccountMove)

    if not context.get("include_draft", False):
        q = q.filter(AccountMove.state == "posted")

    ledger_id = context.get("ledger_id")
    if ledger_id:
        q = q.filter(AccountMove.ledger_id == ledger_id)

    start_date = context.get("start_date")
    end_date = context.get("end_date")
    if start_date:
        q = q.filter(AccountMove.date_l1 >= start_date)
    if end_date:
        q = q.filter(AccountMove.date_l1 <= end_date)

    move_id = context.get("move_id")
    if move_id:
        q = q.filter(AccountMoveLine.move_id == move_id)

    row = q.one()
    total_debit = Decimal(str(row.total_debit or 0))
    total_credit = Decimal(str(row.total_credit or 0))
    diff = total_debit - total_credit

    if abs(diff) > TOLERANCE:
        scope = []
        if ledger_id:
            scope.append(f"ledger_id={ledger_id}")
        if start_date or end_date:
            scope.append(f"period={start_date}~{end_date}")
        if move_id:
            scope.append(f"move_id={move_id}")
        scope_str = " ".join(scope) or "all"
        violations.append(_make_violation(
            "AS-01",
            f"全局借贷不平[{scope_str}]: Σ(debit)={total_debit} ≠ Σ(credit)={total_credit} (差 {diff})",
            fix_hint="检查是否有 DB 直写或 AS-01 漏检的凭证",
            detail={"total_debit": float(total_debit), "total_credit": float(total_credit), "diff": float(diff)},
        ))

    return violations


def check_accounting_equation(db: Session, context: dict) -> List[RuleViolation]:
    """会计方程式校验（纯 SQL）：资产 == 负债 + 权益 + 当期损益净额

    独立工具函数，不调用 read_balance_sheet，纯 SQL 直查 AccountMoveLine。
    与 BS 报表函数走两条独立路径，互为对账验证。

    科目类型分组（系统支持 10 种 account_type，按方向归入会计方程式）：
    - 资产侧（借-贷）: asset, asset_receivable, asset_prepaid
    - 资产备抵（贷-借，从资产减）: asset_contra  # 累计折旧/累计摊销
    - 负债侧（贷-借）: liability, liability_payable, liability_advance
    - 权益侧（贷-借）: equity
    - 收入侧（贷-借）: income
    - 费用侧（借-贷）: expense

    校验: 资产(含备抵) == 负债 + 权益 + (收入 - 费用)

    context:
    - report_date: 必填，截止日期
    - ledger_id: 必填，账本ID
    - include_draft: 可选，默认 False（仅 posted 凭证），True 时含 draft
    """
    violations = []

    report_date = context.get("report_date")
    ledger_id = context.get("ledger_id")
    if not (report_date and ledger_id):
        violations.append(_make_violation(
            "AS-01",
            "check_accounting_equation 需要 report_date + ledger_id",
            fix_hint="补充 context 字段",
        ))
        return violations

    from models_finance import AccountMove, AccountMoveLine, LedgerAccount
    from sqlalchemy import func

    # 按 account_type 分组求和（截止 report_date 的 posted 凭证）
    q = db.query(
        LedgerAccount.account_type,
        func.sum(AccountMoveLine.debit_l2).label("d"),
        func.sum(AccountMoveLine.credit_l2).label("c"),
    ).join(AccountMoveLine, AccountMoveLine.ledger_account_id == LedgerAccount.id
    ).join(AccountMove, AccountMoveLine.move_id == AccountMove.id
    ).filter(
        AccountMove.ledger_id == ledger_id,
        AccountMove.date_l1 <= report_date,
    )

    if not context.get("include_draft", False):
        q = q.filter(AccountMove.state == "posted")

    rows = q.group_by(LedgerAccount.account_type).all()

    totals = {r.account_type: (Decimal(str(r.d or 0)), Decimal(str(r.c or 0))) for r in rows}

    def net(typ):
        """正常方向余额：方向查 domain/ledger_sign 唯一声明表，不在这里自带 side 口径。"""
        d, c = totals.get(typ, (Decimal("0"), Decimal("0")))
        return signed_aml_amount(d, c, typ)

    # 资产 = Σ(普通资产 + 应收 + 预付) - Σ(资产备抵)；方向全部由唯一表给：
    # 借方为正 asset/asset_receivable/asset_prepaid/expense，其余（含备抵）贷方为正
    assets = (net("asset")
              + net("asset_receivable")
              + net("asset_prepaid")
              - net("asset_contra"))
    liabilities = net("liability") + net("liability_payable") + net("liability_advance")
    equity = net("equity")
    income = net("income")
    expense = net(EntityType.EXPENSE.value)
    profit = income - expense  # 当期损益净额（年结前；年结后归零转到 4103）

    # 会计方程式：资产 = 负债 + 权益 + 当期损益净额
    rhs = liabilities + equity + profit
    diff = assets - rhs

    if abs(diff) > TOLERANCE:
        violations.append(_make_violation(
            "AS-01",
            f"会计方程式不平[ledger={ledger_id}, date={report_date}]: "
            f"资产 {assets} ≠ 负债 {liabilities} + 权益 {equity} + 损益净额 {profit} = {rhs} (差 {diff})",
            fix_hint="检查凭证 cutoff、科目 account_type 分类、年结是否漏转、是否有 draft 凭证污染",
            detail={
                "ledger_id": ledger_id, "report_date": str(report_date),
                "assets": float(assets), "liabilities": float(liabilities),
                "equity": float(equity), "income": float(income),
                EntityType.EXPENSE.value: float(expense), "profit": float(profit), "diff": float(diff),
                "type_breakdown": {k: {"debit": float(v[0]), "credit": float(v[1])} for k, v in totals.items()},
            },
        ))

    return violations


# ═══════════════════════════════════════════════════════════════
# 统一入口
# ═══════════════════════════════════════════════════════════════

# 规则ID → 校验函数映射
RUNTIME_CHECKS = {
    "AS-01": check_as01,
    "AS-02": check_as02,
    "AS-03": check_as03,
    "AS-04": check_as04,
    "AS-05": check_as05,
    "AS-06": check_as06,
    "AS-07": check_as07,
    "AS-15": check_as15,
}

# 写入提交前检查（#481）：不新增 AS-XX 规则编号，复用同一入口与违规结构；
# 只核对本次事务受影响对象及关联记录，不加入 RUNTIME_CHECKS（那 8 条是会计规则全集）。
PRE_COMMIT_RULE_ID = "PRE_COMMIT"


def check_pre_commit(db: Session, context: dict) -> List[RuleViolation]:
    """写入提交前检查：按受影响对象做局部核对，返回违规列表。

    context:
    - affected: 本次事务受影响对象范围（services.pre_commit_checks.build_affected）
    检查自身异常按违规返回（宁可回滚，不放行未核完的写入）。
    """
    affected = context.get("affected")
    if not affected:
        return []
    snapshot = context.get("snapshot")
    if snapshot is None:
        return [_make_violation(
            PRE_COMMIT_RULE_ID,
            "提交前检查缺少受影响对象 L4 快照，无法核对库存与银行余额",
            fix_hint="提交前检查由 commands/pre_commit_guard.py 读取受影响对象 L4 快照后传入",
            detail={"error": "MissingSnapshot"},
        )]
    try:
        from services.pre_commit_checks import collect_violations
        return collect_violations(db, affected, snapshot=snapshot)
    except Exception:  # noqa: BLE001 - 检查失败要阻断并留日志，不落到 500
        logger.exception("提交前检查执行失败，受影响对象：%s", affected)
        return [_make_violation(
            PRE_COMMIT_RULE_ID,
            "提交前检查执行失败，无法确认写入结果，已阻断本次提交",
            fix_hint="请查看服务端日志中的提交前检查异常记录，定位 services.pre_commit_checks 实现",
            detail={"stage": "pre_commit"},
        )]


def enforce_pre_commit(db: Session, affected: dict, snapshot: Optional[dict] = None) -> None:
    """写入提交前检查拦截入口：有违规抛 BusinessError(RULE_VIOLATION)。

    由 uow 最外层在 commit 前调用；抛错后由 uow 整笔回滚并记录拒绝原因。
    """
    violations = validate_rules_runtime(
        db, PRE_COMMIT_RULE_ID, {"affected": affected, "snapshot": snapshot})
    if not violations:
        return
    summary = "; ".join(f"[{v.rule_id}] {v.message}" for v in violations)
    raise BusinessError(
        ErrorCode.RULE_VIOLATION,
        data={
            "details": f"写入提交前检查未通过，整笔回滚：{summary}",
            "violations": [
                {
                    "rule_id": v.rule_id,
                    "rule_name": v.rule_name,
                    "severity": v.severity,
                    "message": v.message,
                    "fix_hint": v.fix_hint,
                    "field": v.field,
                    "detail": v.detail,
                }
                for v in violations
            ],
            "stage": "pre_commit",
            "affected_scope": affected,
        },
    )


def validate_rules_runtime(db: Session, rule_id: str, context: dict) -> List[RuleViolation]:
    """运行时校验指定规则

    Args:
        db: 数据库 session
        rule_id: 规则ID (AS-01 ~ AS-07)
        context: 校验上下文(如 move_id, invoice_id, report_date 等)

    Returns:
        RuleViolation 列表(空列表表示无违规)

    示例:
        # 校验单张凭证借贷平衡
        vs = validate_rules_runtime(db, "AS-01", {"move_id": 123})
        # 校验 BS 恒等式
        vs = validate_rules_runtime(db, "AS-01", {"report_date": date(2026,6,30), "account_id": 1})
        # 校验发票三段平衡
        vs = validate_rules_runtime(db, "AS-02", {"invoice_id": 456})
    """
    if rule_id == PRE_COMMIT_RULE_ID:
        return check_pre_commit(db, context)
    check_fn = RUNTIME_CHECKS.get(rule_id)
    if not check_fn:
        return [RuleViolation(
            rule_id=rule_id,
            rule_name="(未知规则)",
            severity="ERROR",
            message=f"规则 {rule_id} 无运行时校验函数",
            fix_hint=f"在 runtime_checks.py 中为 {rule_id} 添加 check_fn",
        )]
    return check_fn(db, context)


def validate_all_runtime(db: Session, context: dict) -> List[RuleViolation]:
    """运行时校验所有 AS-01~AS-07 规则

    Args:
        db: 数据库 session
        context: 校验上下文(各规则按需读取 context 字段)

    Returns:
        RuleViolation 列表
    """
    all_violations = []
    for rule_id, check_fn in RUNTIME_CHECKS.items():
        try:
            all_violations.extend(check_fn(db, context))
        except Exception as e:
            all_violations.append(_make_violation(
                rule_id,
                f"运行时校验异常: {e}",
                fix_hint=f"检查 {check_fn.__name__} 实现",
            ))
    return all_violations


# ═══════════════════════════════════════════════════════════════
# 业务流程拦截入口
# ═══════════════════════════════════════════════════════════════

def enforce_rules(db: Session, rule_ids: List[str], context: dict) -> None:
    """在业务流程关键节点运行时校验会计准则,违规抛 BusinessError 拦截

    把"被动可调用的工具"变为"主动护栏":在凭证过账/发票创建/出库/折旧/处置
    等关键节点调用此函数,违反 AS-01~AS-07 的操作将被拒绝。

    调用示例:
        # 凭证过账后校验借贷平衡
        enforce_rules(db, ["AS-01"], {"move_id": move.id})
        # 发票创建后校验价税分离
        enforce_rules(db, ["AS-02"], {"invoice_id": db_invoice.id})

    事务语义: 此函数在 db.flush() 之后、db.commit() 之前调用。
    若抛出 BusinessError,异常向上传播,调用方(路由/命令处理器)的
    commit 不会执行,事务自动回滚,违规数据不会落库。

    Args:
        db: 数据库 session
        rule_ids: 要校验的规则ID列表,如 ["AS-01"] 或 ["AS-02", "AS-06"]
        context: 校验上下文,如 {"move_id": 123}

    Raises:
        BusinessError(ErrorCode.RULE_VIOLATION): 当任何规则违规时
    """
    all_violations: List[RuleViolation] = []
    for rule_id in rule_ids:
        try:
            all_violations.extend(validate_rules_runtime(db, rule_id, context))
        except Exception as e:
            all_violations.append(_make_violation(
                rule_id,
                f"运行时校验异常: {e}",
                fix_hint=f"检查 {rule_id} 校验函数实现",
            ))
    if all_violations:
        summary = "; ".join(f"[{v.rule_id}] {v.message}" for v in all_violations)
        raise BusinessError(
            ErrorCode.RULE_VIOLATION,
            
            data={
                "details": summary,
                "violations": [
                    {
                        "rule_id": v.rule_id,
                        "rule_name": v.rule_name,
                        "severity": v.severity,
                        "message": v.message,
                        "fix_hint": v.fix_hint,
                        "field": v.field,
                    }
                    for v in all_violations
                ],
            },
        )


def _register_check_fns():
    """把 RUNTIME_CHECKS 中的函数反向赋值给 Rule.check_fn

    单独提取为函数,避免模块加载时循环依赖。
    在 rules 包 __init__.py 中调用。
    """
    from .dsl import RULES
    from . import rules_definition  # noqa: F401  确保规则已注册
    for rule in RULES:
        if rule.id in RUNTIME_CHECKS:
            rule.check_fn = RUNTIME_CHECKS[rule.id]


# 模块加载时自动注册(此时 rules_definition 可能未加载,需在 __init__.py 中再次调用)
_register_check_fns()
