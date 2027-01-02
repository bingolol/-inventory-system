"""Read-only payment source preparation and journal facts, shared by posting and impact verification."""


from decimal import Decimal
from typing import Any, Optional

from account_codes import (
    ACCOUNTS_PAYABLE,
    CITY_CONSTRUCTION_TAX_PAYABLE,
    EDUCATION_SURCHARGE_PAYABLE,
    LOCAL_EDUCATION_SURCHARGE_PAYABLE,
    OTHER_PAYABLES,
)
from domain.cash_request_facts import money as _money
from services.bank_account_source import require_bank_account
from enums import (
    ENUM_LABELS,
    PAYMENT_TAX_TYPE_LABELS,
    OrderStatus,
)
from errors import BusinessError, ErrorCode
from finance_integration import (
    resolve_payment_debit_account,
)
from lineage import reads
from models import Expense, FixedAsset, Invoice, Payment, PurchaseOrder
from models_finance import AccountMove, SurchargeDeclaration, VATDeclaration
from operation_result import EntityType
from schemas.payment import PaymentCreate
from services.payable_status import (
    ensure_expense_payable,
    ensure_payment_within_remaining,
)
from services.tax_declaration_versions import active_version
from utils import Q2, to_decimal
from utils.period import period_hash
from utils.price import ROUND_HALF_UP

AI_PAYMENT_FUNDING_CHECK = (
    "前次结果不明或改口时，先在当前账本查原付款、核销对象、冲红状态与对应银行流水，"
    "核对真实付款凭据；不要按同额猜测、自动重试或换键重录。"
)


@reads(SurchargeDeclaration.urban_construction_tax_l1)
@reads(SurchargeDeclaration.education_surcharge_l1)
@reads(SurchargeDeclaration.local_education_surcharge_l1)
def _resolve_tax_payment(db: Any, account_id: int, data: PaymentCreate) -> tuple[int, list]:
    """同一次读回实际申报版本ID及派生借方行，不按属期重新猜来源。"""
    from crud.finance.tax_declarations import declared_amount_for, tax_paid_amount

    tax_type = data.tax_type
    tax_period = data.tax_period
    label = PAYMENT_TAX_TYPE_LABELS.get(tax_type, tax_type)

    if tax_type == "iit":
        raise BusinessError(
            code=ErrorCode.TAX_PAYMENT_UNSUPPORTED,
            data={"tax_type_label": label},
        )
    if tax_type == "income_tax" and (
            not tax_period or ("-Q" not in tax_period and not tax_period.isdigit())):
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "企业所得税缴款属期必须是季度 YYYY-Qn 或年度 YYYY，与所得税申报快照一致"},
        )

    snapshot_id, declared = declared_amount_for(db, account_id, tax_type, tax_period)
    if snapshot_id is None:
        raise BusinessError(
            code=ErrorCode.TAX_NOT_DECLARED,
            data={"period": tax_period, "tax_type_label": label},
        )

    # The displayed declaration status and formal payment share the same
    # original-version evidence. This check admits new work only; successful
    # original replays return before prepare_payment.
    from services.tax_declaration_versions import (
        DECLARATION_MODELS,
        active_declaration,
        declaration_payment_basis,
    )
    current = active_declaration(db, DECLARATION_MODELS[tax_type], account_id, tax_period)
    if current is None or current.id != snapshot_id:
        raise BusinessError(
            code=ErrorCode.DATA_INTEGRITY_ERROR,
            data={"details": "缴款申报版本与实际活动申报不一致，不能按金额推定。"},
        )
    basis_reason, _evidence = declaration_payment_basis(db, account_id, tax_type, tax_period, current)
    if basis_reason is not None:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"{tax_period} 的{label}申报版本依据待核，不能登记新的缴款。",
                  "basis_review_reason": basis_reason, "declaration_id": snapshot_id},
            ai_instruction="STOP_RETRYING. 核对原申报版本和原缴款归属，不凭期间或金额猜测。",
        )

    paid = tax_paid_amount(db, account_id, tax_type, tax_period)
    if paid > 0:
        raise BusinessError(
            code=ErrorCode.DUPLICATE_TAX_PAYMENT,
            data={"period": tax_period, "tax_type_label": label, "paid": paid},
        )
    amount = to_decimal(data.amount).quantize(Q2, rounding=ROUND_HALF_UP)

    from services.tax_payment_lines import derive_tax_debit_lines

    # 所得税按实缴入账（#298）：实缴是既成事实，不与快照剩余比对——
    # 少缴留申报侧（差异块展示差额），多缴落 222105 借方由借方余额视角标
    # 性质待核；申报快照数值原样保留，不冲平、不改历史数。
    if tax_type == "income_tax":
        return snapshot_id, derive_tax_debit_lines("income_tax", amount)

    declared = declared.quantize(Q2, rounding=ROUND_HALF_UP)
    paid_net = max(paid, Decimal("0"))
    remaining = (declared - paid_net).quantize(Q2, rounding=ROUND_HALF_UP)
    if remaining <= 0:
        raise BusinessError(
            code=ErrorCode.TAX_PAYMENT_ZERO,
            data={"period": tax_period, "tax_type_label": label},
        )
    if amount != remaining:
        raise BusinessError(
            code=ErrorCode.TAX_PAYMENT_AMOUNT_MISMATCH,
            data={"remaining": remaining, "amount": amount},
        )

    if tax_type == "vat":
        from policy.entity_profile import load_profile
        vat = db.query(VATDeclaration).filter(active_version(VATDeclaration),
            VATDeclaration.account_id == account_id,
            VATDeclaration.period == tax_period,
        ).first()
        vat_type = vat.taxpayer_type if vat else load_profile(db, account_id).vat_type
        if vat_type == "general":
            from services.general_ledger_identity import get_existing_ledger_id
            ledger_id = get_existing_ledger_id(db, account_id)
            transfer = db.query(AccountMove).filter(
                AccountMove.ledger_id == ledger_id,
                AccountMove.source_type == EntityType.VAT_TRANSFER_OUT.value,
                AccountMove.source_id == period_hash(tax_period, "vat_xfer"),
                AccountMove.is_reversal == False,
            ).first()
            if not transfer:
                raise BusinessError(
                    code=ErrorCode.VAT_TRANSFER_OUT_MISSING,
                    data={"period": tax_period},
                )
        return snapshot_id, derive_tax_debit_lines("vat", remaining, vat_type=vat_type)

    if tax_type == "surcharge":
        row = db.query(SurchargeDeclaration).filter(active_version(SurchargeDeclaration),
            SurchargeDeclaration.account_id == account_id,
            SurchargeDeclaration.period == tax_period,
        ).one()
        components = [
            (CITY_CONSTRUCTION_TAX_PAYABLE, row.urban_construction_tax_l1),
            (EDUCATION_SURCHARGE_PAYABLE, row.education_surcharge_l1),
            (LOCAL_EDUCATION_SURCHARGE_PAYABLE, row.local_education_surcharge_l1),
        ]
        debit_lines = derive_tax_debit_lines(
            "surcharge", declared, surcharge_components=components)
        if sum((line["amount"] for line in debit_lines), Decimal("0")) != declared:
            raise BusinessError(
                code=ErrorCode.TAX_DECLARATION_SPLIT_MISMATCH,
                data={"declared": declared},
            )
        return snapshot_id, debit_lines

    raise BusinessError(
        code=ErrorCode.TAX_PAYMENT_UNSUPPORTED,
        data={"tax_type_label": label},
    )


def _expense_allocation_plan(db: Any, account_id: int, data: PaymentCreate):
    """校验费用分摊，返回按费用ID排序的 [(费用, 金额)]；未提供分摊返回 None。

    一张真实付款可覆盖多张费用单（如季度房租一次个人垫付），但必须：
    只用于费用付款、主费用在分摊内、费用同账本未冲红、合计等于付款金额、
    无重复费用、每张费用走原来的剩余应付校验。
    """
    items = data.expense_allocations
    if not items:
        return None
    if data.payment_type != EntityType.EXPENSE.value or data.related_entity_type != EntityType.EXPENSE.value:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "expense_allocations 只用于费用付款（payment_type=expense 且关联费用单）"},
            ai_instruction="STOP_RETRYING. 采购/工资/缴税付款不能分摊到费用单。",
        )
    ids = [item.expense_id for item in items]
    if len(ids) != len(set(ids)):
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "分摊明细存在重复费用ID；同一费用只能分摊一次"},
        )
    total = sum((_money(item.amount) for item in items), Decimal("0")).quantize(Q2, rounding=ROUND_HALF_UP)
    amount = _money(data.amount)
    if total != amount:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"分摊总额 {total} 与付款金额 {amount} 不一致",
                  "allocated_total": str(total), "amount": str(amount)},
            ai_instruction="STOP_RETRYING. 请让分摊合计等于实际付款金额。",
        )
    if data.related_entity_id not in ids:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"分摊明细必须包含 related_entity_id={data.related_entity_id} 指向的主费用"},
            ai_instruction="STOP_RETRYING. 请把主费用也列入分摊明细，或改用对应的费用ID。",
        )
    expenses = db.query(Expense).filter(
        Expense.account_id == account_id,
        Expense.id.in_(ids),
    ).all()
    by_id = {expense.id: expense for expense in expenses}
    missing = [expense_id for expense_id in ids if expense_id not in by_id]
    if missing:
        raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND,
                            data={"order_type": "费用", "order_ids": missing})
    plan = []
    for item in sorted(items, key=lambda row: row.expense_id):
        expense = by_id[item.expense_id]
        ensure_expense_payable(expense)
        if expense.payment_method == "private_advance" or expense.category == "工资":
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"费用 #{expense.id} 不是 2202 应付账款费用（{expense.category}/{expense.payment_method}），不能按分摊付款"},
                ai_instruction="STOP_RETRYING. 分摊付款只用于普通应付费用；个人垫付费用和工资类费用请走原入口。",
            )
        plan.append((expense, _money(item.amount)))
    return plan


def _require_payment_bank(db: Any, account_id: int, bank_account_id: Optional[int]):
    """不把缺失的付款凭据解释成首户或库存现金。

    两处都用专用错误码：模板本身就带「本次未新增付款」这层结论，用户先知道
    账没有动，再看该补什么。走通用 TRUTH_SOURCE_FIELD_MISSING 只能表达「字段
    缺值」，而补文案又必须绕开 message=（Error-AP2 禁止）。
    """
    if bank_account_id is None:
        raise BusinessError(
            code=ErrorCode.PAYMENT_BANK_FIELD_MISSING,
            data={"field": "bank_account_id", "field_label": "实际扣款的公司银行账户"},
            ai_instruction=(
                "STOP_RETRYING. 先核对原单与 list_bank_accounts，凭实际扣款事实匹配账户，不猜首户或唯一银行。"
                "能从前文及原凭据核实的不重复问；只集中确认仍不明的金额、日期或付款账户。"
                "实际现金付款在本工具不能登记，不要改成银行付款或个人垫付绕过。"
                + AI_PAYMENT_FUNDING_CHECK
            ),
        )
    try:
        return require_bank_account(db, account_id, bank_account_id)
    except BusinessError as error:
        if error.code != ErrorCode.BANK_ACCOUNT_NOT_FOUND:
            raise
        raise BusinessError(
            code=ErrorCode.PAYMENT_BANK_NOT_IN_BOOK,
            data={"field": "bank_account_id", "bank_account_id": bank_account_id},
            ai_instruction=(
                "STOP_RETRYING. 核对原始扣款凭据与当前账本的实际账户，不换到默认银行。"
                + AI_PAYMENT_FUNDING_CHECK
            ),
        ) from error


def prepare_payment(db: Any, account_id: int, data: PaymentCreate, *, verify_ai_funding: bool = False) -> dict:
    """付款写入前的唯一准备与校验入口，正式执行与 MCP 预演共用。"""
    if data.withholding_tax_amount > 0 and data.payment_type != "salary":
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"withholding_tax_amount 仅 payment_type=salary 可用,当前 payment_type={data.payment_type}"},
            ai_instruction="STOP_RETRYING. 代扣个税只在发工资时使用,其他付款类型不应传 withholding_tax_amount。",
        )
    if data.payment_type != "tax" and (data.tax_type or data.tax_period):
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "tax_type/tax_period 只在 payment_type=tax 时填写"},
        )
    if data.payment_type == "tax":
        if not data.tax_type or not data.tax_period:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": "缴税必须填写 tax_type 和 tax_period，并与申报快照一致"},
                ai_instruction="STOP_RETRYING. 先申报，再按快照税种和属期缴款。",
            )
        if data.related_entity_type != EntityType.TAX_PAYABLE.value:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"缴税的 related_entity_type 必须是 "
                                  f"{EntityType.TAX_PAYABLE.value}，收到 {data.related_entity_type}"},
            )
        tax_declaration_id, debit_lines = _resolve_tax_payment(db, account_id, data)
    else:
        tax_declaration_id, debit_lines = None, None

    if data.payment_type == EntityType.EXPENSE.value and data.related_entity_type != EntityType.EXPENSE.value:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"expense 付款必须关联费用单，收到 {data.related_entity_type}"},
            ai_instruction="STOP_RETRYING. 费用付款的 related_entity_type 必须是 expense。",
        )
    if data.payment_type == "purchase" and data.related_entity_type not in (EntityType.PURCHASE_ORDER.value, EntityType.FIXED_ASSET.value):
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"purchase 付款必须关联采购单或固定资产，收到 {data.related_entity_type}"},
            ai_instruction="STOP_RETRYING. 采购付款的 related_entity_type 只能是 purchase_order 或 fixed_asset。",
        )

    private_advance = data.payment_method == "private_advance"
    advancer_name = (data.advancer_name or "").strip()
    if private_advance and not advancer_name:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "个人垫付付款必须明确填写 advancer_name（实际垫付人），不得使用系统默认姓名"},
            ai_instruction="STOP_RETRYING. 请先向用户确认实际垫付人姓名，再提交付款；不得猜测或使用默认姓名。",
        )
    if not private_advance and advancer_name:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "advancer_name 只在 payment_method=private_advance 时填写"},
        )
    if private_advance and data.bank_account_id is not None:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "个人垫付付款由个人资金支付，不能指定公司银行账户；请清空 bank_account_id 或改选公司付款"},
            ai_instruction="STOP_RETRYING. payment_method=private_advance 时不得传 bank_account_id。",
        )

    expense = purchase_order = fixed_asset = None
    if data.related_entity_type == EntityType.EXPENSE.value:
        expense = db.query(Expense).filter(
            Expense.id == data.related_entity_id,
            Expense.account_id == account_id,
        ).first()
    elif data.related_entity_type == EntityType.PURCHASE_ORDER.value:
        purchase_order = db.query(PurchaseOrder).filter(
            PurchaseOrder.id == data.related_entity_id,
            PurchaseOrder.account_id == account_id,
        ).first()
        if purchase_order and purchase_order.status != OrderStatus.COMPLETED:
            raise BusinessError(
                code=ErrorCode.ORDER_INVALID_STATE,
                data={"status": ENUM_LABELS["order_status"].get(purchase_order.status, "未确认"), "action": "付款"},
                ai_instruction="STOP_RETRYING. 仅可对已确认入账的采购单付款。",
            )
    elif data.related_entity_type == EntityType.FIXED_ASSET.value:
        if data.payment_type != "purchase":
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": "固定资产付款必须使用 payment_type=purchase"},
                ai_instruction="STOP_RETRYING. 固定资产付款只能按采购付款登记。",
            )
        fixed_asset = db.query(FixedAsset).filter(
            FixedAsset.id == data.related_entity_id,
            FixedAsset.account_id == account_id,
        ).first()
        if not fixed_asset:
            raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND,
                                data={"order_type": "固定资产", "order_id": data.related_entity_id})
        existing_payment = db.query(Payment.id).filter(
            Payment.account_id == account_id,
            Payment.payment_type == "purchase",
            Payment.settled_entity_type == EntityType.FIXED_ASSET.value,
            Payment.settled_entity_id == fixed_asset.id,
        ).first()
        if existing_payment:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": "固定资产付款暂不支持分期或重复付款；请核对原付款或冲红后重录",
                      "fixed_asset_id": fixed_asset.id, "payment_id": existing_payment[0]},
                ai_instruction="STOP_RETRYING. 固定资产只支持单次付款，不要重复登记。",
            )
        asset_invoice = db.query(Invoice).filter(
            Invoice.account_id == account_id,
            Invoice.direction == "in",
            Invoice.related_order_type == EntityType.FIXED_ASSET.value,
            Invoice.related_order_id == fixed_asset.id,
            Invoice.is_red_invoice == False,
        ).order_by(Invoice.id.desc()).first()
        if (asset_invoice and to_decimal(asset_invoice.amount_with_tax_l1) > 0
                and to_decimal(data.amount) > to_decimal(asset_invoice.amount_with_tax_l1)):
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"付款金额 {to_decimal(data.amount)} 超过固定资产发票价税合计 {to_decimal(asset_invoice.amount_with_tax_l1)}；请核实其他单据、预付款或重复付款",
                      "fixed_asset_id": fixed_asset.id, "invoice_id": asset_invoice.id},
                ai_instruction="STOP_RETRYING. 先核实固定资产发票金额和付款归属。",
            )
        from crud.business_settlement import fixed_asset_purchase_payable
        company_payable, private_payable = fixed_asset_purchase_payable(db, account_id, fixed_asset.id)
        if private_payable > 0 and company_payable <= 0:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"固定资产 #{fixed_asset.id} 按个人垫付入账（贷 2241 {private_payable}），不能再用付款接口结算；请通过垫付明细偿还",
                      "fixed_asset_id": fixed_asset.id, "private_payable": str(private_payable)},
                ai_instruction="STOP_RETRYING. 查询该资产的垫付明细，走 repay_personal_advance 偿还。",
            )
        if to_decimal(data.amount) > company_payable:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"付款金额 {to_decimal(data.amount)} 超过固定资产已入账应付 {company_payable}；请核实其他单据、预付款或重复付款",
                      "fixed_asset_id": fixed_asset.id, "payable": str(company_payable),
                      "amount": str(to_decimal(data.amount))},
                ai_instruction="STOP_RETRYING. 不得把其他单据、预付款或重复付款直接挂到本资产；先与用户核实归属。",
            )

    allocation_plan = _expense_allocation_plan(db, account_id, data)
    if expense is not None and not allocation_plan:
        # 普通付款与分摊付款共用同一费用有效性检查；分摊路径已在分摊计划里逐张检查
        ensure_expense_payable(expense)
    if data.payment_type == EntityType.EXPENSE.value:
        if not expense:
            raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND,
                                data={"order_type": "费用", "order_id": data.related_entity_id})
        if allocation_plan:
            for allocation_expense, allocation_amount in allocation_plan:
                ensure_payment_within_remaining(
                    db, account_id, EntityType.EXPENSE.value, allocation_expense.id,
                    allocation_amount, entity=allocation_expense)
        else:
            ensure_payment_within_remaining(
                db, account_id, EntityType.EXPENSE.value, expense.id, data.amount, entity=expense)
    elif data.payment_type == "purchase" and data.related_entity_type == EntityType.PURCHASE_ORDER.value:
        if not purchase_order:
            raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND,
                                data={"order_type": "采购单", "order_id": data.related_entity_id})
        ensure_payment_within_remaining(
            db, account_id, EntityType.PURCHASE_ORDER.value, purchase_order.id, data.amount,
            entity=purchase_order)

    bank_account_id = None
    verified_bank = None
    if not private_advance:
        bank_account_id = data.bank_account_id
        verified_bank = _require_payment_bank(db, account_id, bank_account_id)

    return {
        "expense": expense,
        "purchase_order": purchase_order,
        "allocation_plan": allocation_plan,
        "debit_lines": debit_lines,
        "private_advance": private_advance,
        "advancer_name": advancer_name,
        "bank_account_id": bank_account_id,
        "verified_bank": verified_bank,
        "tax_declaration_id": tax_declaration_id,
    }


def payment_journal_facts(db, account_id, data, prepared, payment_id=None):
    """Canonical prepared journal inputs, shared by execution and impact planning."""
    expense = prepared["expense"]
    purchase_order = prepared["purchase_order"]
    allocation_plan = prepared["allocation_plan"]
    debit_lines = prepared["debit_lines"]
    bank_account_id = prepared["bank_account_id"]
    if allocation_plan:
        # 每条分摊一条 2202 借方行，各自挂费用往来键，逐条定向核销。
        debit_lines = [
            {"account_code": ACCOUNTS_PAYABLE, "amount": allocation_amount,
             "partner_id": allocation_expense.id, "partner_type": EntityType.EXPENSE.value}
            for allocation_expense, allocation_amount in allocation_plan
        ]
    debit_code = resolve_payment_debit_account(
        data.payment_type, has_allocations=bool(allocation_plan),
        expense=expense, purchase_order=purchase_order,
    )

    partner_id = None if data.payment_type == "tax" else data.related_entity_id
    partner_type = "supplier"
    if debit_code == OTHER_PAYABLES:
        partner_id, partner_type = None, "advancer"
    elif debit_code == ACCOUNTS_PAYABLE and data.related_entity_type in (EntityType.PURCHASE_ORDER.value, EntityType.EXPENSE.value, EntityType.FIXED_ASSET.value):
        from crud.business_settlement import payable_partner
        # 往来类型与应付贷方行保持一致：费用是 expense+费用ID，采购是 supplier。
        partner_id, partner_type = payable_partner(db, account_id, data.related_entity_type, data.related_entity_id)
    journal_source = {
        "amount": to_decimal(data.amount),
        "withholding_tax_amount": to_decimal(data.withholding_tax_amount),
        "date": data.payment_date.strftime("%Y-%m-%d"),
        "debit_account_code": debit_code,
        "debit_lines": debit_lines,
        "partner_id": partner_id,
        "partner_type": partner_type,
        "payment_method": data.payment_method,
        "bank_account_id": bank_account_id,
        # BR-REV: 补 source_model/source_id，使 reverse_journal("payment", payment.id) 能定位原凭证
        "source_model": EntityType.PAYMENT.value,
        "source_id": payment_id,
    }
    return journal_source, debit_lines, debit_code
