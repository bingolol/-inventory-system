"""Read-only joint invoice/asset facts and the existing purchase journal source.

Used by the actual-impact planner and the writer; this module never registers,
dispatches, posts a voucher or inserts a card. It deliberately shares the
existing calculation and evidence rules rather than creating a second formula.
"""
from datetime import datetime
from decimal import Decimal

import models
from accounting_engine import AccountingEngine
from domain.invoice_identity import normalize_invoice_code, normalize_invoice_no
from domain.invoice_lines import reject_duplicate_products
from enums import InvoiceType, PaymentMethod
from errors import BusinessError, ErrorCode
from operation_result import EntityType
from services.invoice_identity import require_unique_invoice_number
from services.red_invoice import prepare_red_invoice
from utils import Q2, to_decimal
from utils.price import ROUND_HALF_UP

_engine = AccountingEngine()


def _date_iso(value) -> str:
    if value is None:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details": "发票日期不可为空"})
    if hasattr(value, "strftime"):
        return value.strftime("%Y-%m-%d")
    return str(value)[:10]


def prepare_asset_invoice(cmd, db):
    invoice_no = normalize_invoice_no(cmd.invoice_no)
    invoice_code = normalize_invoice_code(cmd.invoice_code) or ""
    require_unique_invoice_number(db, cmd.account_id, invoice_no, invoice_code)
    if not cmd.is_red_invoice and cmd.related_original_invoice_id is not None:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "蓝字发票不得携带 related_original_invoice_id；红字发票请设置 is_red_invoice=true"},
        )
    # BR-37：同一蓝票同商品多行在应用层先拒，顺序在票号唯一之后、金额/税率身份之前
    if not cmd.is_red_invoice:
        reject_duplicate_products(cmd.items)
    # BR-27: tax_amount 为外部输入（发票上的实际税额），系统不推导
    amount_with_tax = to_decimal(cmd.amount_with_tax)
    tax_amount = to_decimal(cmd.tax_amount)
    amount_without_tax = (amount_with_tax - tax_amount).quantize(Q2, rounding=ROUND_HALF_UP)
    _engine.validate_invoice_amounts(
        amount_without_tax=amount_without_tax,
        tax_amount=tax_amount,
        amount_with_tax=amount_with_tax,
    )
    # 固定资产票面可能只有一行占位明细，原值以整票金额为准，不做行合计校验。
    issue_date = datetime.strptime(cmd.issue_date, "%Y-%m-%d").date()
    start_date = datetime.strptime(cmd.start_date, "%Y-%m-%d").date()
    # 红字发票与蓝票通道同一判据源：变更类型/复核结论由 services.red_invoice
    # 按原票与票面事实派生（固资原票属行级豁免族，服务内部按豁免口径处理），
    # 本路径不固写标签。
    red_prepared = None
    if cmd.is_red_invoice:
        original_invoice = db.query(models.Invoice).filter(
            models.Invoice.id == cmd.related_original_invoice_id,
            models.Invoice.account_id == cmd.account_id,
        ).first()
        if not original_invoice:
            raise BusinessError(
                code=ErrorCode.INVOICE_NOT_FOUND,
                data={"invoice_id": cmd.related_original_invoice_id},
            )
        red_prepared = prepare_red_invoice(
            db,
            account_id=cmd.account_id,
            original_invoice=original_invoice,
            items=cmd.items,
            header_net=amount_without_tax,
            header_tax=tax_amount,
            header_gross=amount_with_tax,
            change_type=cmd.change_type,
            change_date=cmd.change_date,
            original_business_date=cmd.original_business_date,
            review_status=cmd.review_status,
            review_reason=cmd.review_reason,
            exclude_invoice_id=None,
        )
    # 认证结论两种真话形态：收件确认事实带抵扣结论，按票种派生；
    # 无确认事实时由调用方显式声明（certification_status 必填），缺两者即报错，
    # 不静默落 n_a——n_a 是"没有进项认证事项"的断言，不是缺值占位。
    if cmd.confirmed_business is not None:
        deducted = cmd.confirmed_business['input_tax_deducted']
        certification = {
            'certification_status_l3': ('certified' if deducted else 'pending') if cmd.invoice_type == InvoiceType.SPECIAL else 'n_a',
            'certification_date_l3': datetime.fromisoformat(cmd.confirmed_business['input_tax_deduction_date']) if deducted else None,
        }
    elif cmd.certification_status is not None:
        certification = {
            'certification_status_l3': cmd.certification_status,
            'certification_date_l3': cmd.certification_date,
        }
    else:
        raise BusinessError(
            code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
            data={"field": "CreateInvoiceWithFixedAsset.certification_status",
                  "field_label": "进项认证状态"},
        )

    if cmd.is_red_invoice:
        raise BusinessError(code=ErrorCode.READONLY_DATA,data={"details":"红字固资发票应登记原票并走正式原业务冲红，不能联合创建另一张资产卡片"})
    from enums import ACTIVE_ASSET_STATUSES
    if cmd.asset_status not in ACTIVE_ASSET_STATUSES or (cmd.accumulated_depreciation is not None and to_decimal(cmd.accumulated_depreciation)!=0):
        raise BusinessError(code=ErrorCode.READONLY_DATA,data={"details":"新购资产不得带无实际来源累计折旧或直接报废/冲红状态"})
    from engine_finance import FinanceEngine
    business_date = (cmd.confirmed_business['actual_date'] if cmd.confirmed_business is not None else issue_date)
    acct_conf = FinanceEngine(db,cmd.account_id)._account_config(business_date)
    enable_vat_deduction = acct_conf["enable_vat_deduction"] and cmd.invoice_type == InvoiceType.SPECIAL
    if cmd.confirmed_business is not None:
        enable_vat_deduction = enable_vat_deduction and cmd.confirmed_business['input_tax_deducted']
    acct_conf["enable_vat_deduction"] = enable_vat_deduction
    asset_original_value = amount_with_tax if not enable_vat_deduction else amount_without_tax
    if cmd.confirmed_business is not None:
        business_amount = to_decimal(cmd.confirmed_business['amount_with_tax'])
        business_tax = to_decimal(cmd.confirmed_business['tax_amount'])
        asset_original_value = business_amount - business_tax if enable_vat_deduction else business_amount
    supplier = db.query(models.Supplier).filter_by(account_id=cmd.account_id,name=cmd.counterparty_name).all() if cmd.counterparty_name else []
    if len(supplier)>1:
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,data={"details":"固定资产发票对手方有多项实际供应商主档，不能猜测"})
    return dict(invoice_no=invoice_no,invoice_code=invoice_code,amount_with_tax=amount_with_tax,
        tax_amount=tax_amount,amount_without_tax=amount_without_tax,issue_date=issue_date,start_date=start_date,
        certification=certification,red_prepared=red_prepared,business_date=business_date,acct_conf=acct_conf,
        enable_vat_deduction=enable_vat_deduction,asset_original_value=asset_original_value,
        supplier_id=supplier[0].id if supplier else None)


def asset_invoice_journal_source(cmd, prepared, asset_id=None):
    supplier_id=prepared["supplier_id"]
    return {"original_value":prepared["asset_original_value"],
        "tax_amount":(to_decimal(cmd.confirmed_business['tax_amount']) if cmd.confirmed_business else prepared["tax_amount"])
          if prepared["enable_vat_deduction"] else Decimal("0"),
        "amount_with_tax":to_decimal(cmd.confirmed_business['amount_with_tax']) if cmd.confirmed_business else prepared["amount_with_tax"],
        "asset_id":asset_id,"partner_id":supplier_id if supplier_id else asset_id,
        "partner_type":EntityType.SUPPLIER.value if supplier_id else EntityType.FIXED_ASSET.value,
        "date":_date_iso(prepared["business_date"]),"source_model":EntityType.FIXED_ASSET_PURCHASE.value,
        "source_id":asset_id,"account_config":prepared["acct_conf"],"payment_method":PaymentMethod.COMPANY}
