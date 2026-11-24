from fastapi import APIRouter, Depends, UploadFile, File, Form, Query
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
from sqlalchemy import and_, or_
from sqlalchemy import func as sqlfunc
from typing import Optional
from datetime import datetime
from fastapi.responses import FileResponse
from decimal import Decimal
import logging
import os

from database import get_db
import models
from models import Invoice
from schemas import (
    DeriveAmountsLineInput, DeriveAmountsLineResult, DeriveAmountsRequest,
    DeriveAmountsResponse, InvoiceCreate, InvoiceItemOut, InvoiceOut,
    InvoiceQuickCreate, InvoiceUpdate,
    InvoiceListResponse, InvoiceListSummary,
)
from account_dep import get_account_id, get_operator
from enums import CertificationStatus, InvoiceDirection, InvoiceType
from image_utils import delete_old_image
from commands.base import dispatch
from routers._commands import write_transaction
from commands.orders import (
    CreateInvoice, UpdateInvoice, CertifyInvoice,
    CreateInvoiceWithFixedAsset, ReverseInvoice,
)
# BR-27: tax_amount 为外部输入，发票税额不再内部推导

from utils import _d
from utils.period import quarter_bounds
from utils.price import (
    split_amounts,
    tax_from_rate,
    with_tax_from,
    without_tax_from,
    quantize as price_quantize,
)
from workspace import get_pdfs_dir as _get_pdfs_dir
from errors import BusinessError, ErrorCode
from operation_result import OperationResult, EntityType, OperationType
from services.red_invoice import invoice_red_summary, item_red_summary
from services.invoice_entry import validate_invoice_order_entry
from commands.orders._invoice_lines import duplicate_product_ids

router = APIRouter()
logger = logging.getLogger("inventory")


def _raise_duplicate_product_if_hit(err_msg: str, items) -> None:
    """把部分唯一索引冲突还原成 422 同商品重复，不让它落成 500/通用校验错误。

    应用层预判在 commands/orders/_invoice_lines（唯一实现）；本处是数据库唯一
    索引真的被撞上之后的兜底——两侧共用同一份判定与错误形状，只有 data 里的
    商品清单可能是空的（并发下 ORM 对象没带行明细）。
    """
    if "invoice_items.invoice_id" not in err_msg or "invoice_items.product_id" not in err_msg:
        return
    product_ids = duplicate_product_ids(items)
    raise BusinessError(
        code=ErrorCode.ORDER_DUPLICATE_PRODUCT,
        data={"product_ids": product_ids or ["未定位（数据库唯一约束）"]},
    )


def _duplicate_invoice_error(db: Session, account_id: int, invoice_no: Optional[str],
                             invoice_code: Optional[str] = "") -> BusinessError:
    """并发写入撞唯一索引时回查已有发票，让提示带上可定位的已有记录信息。"""
    from schemas.invoice import normalize_invoice_code, normalize_invoice_no

    normalized_no = normalize_invoice_no(invoice_no) if invoice_no else None
    normalized_code = normalize_invoice_code(invoice_code) if invoice_code else ""
    existing = None
    if normalized_no:
        query = db.query(Invoice).filter(
            Invoice.account_id == account_id,
            Invoice.invoice_no == normalized_no,
        )
        if normalized_code:
            query = query.filter(Invoice.invoice_code == normalized_code)
        else:
            query = query.filter(or_(Invoice.invoice_code.is_(None),
                                     Invoice.invoice_code == ""))
        existing = query.first()
    return BusinessError(
        code=ErrorCode.INVOICE_DUPLICATE_NUMBER,
        data={
            "invoice_number": invoice_no or "",
            "invoice_code": normalized_code or "",
            "existing_id": existing.id if existing else "",
            "existing_invoice_no": (existing.invoice_no if existing else normalized_no) or "",
            "existing_invoice_code": (existing.invoice_code or "") if existing else "",
            "counterparty_name": (existing.counterparty_name if existing else ""),
        },
    )


def _map_invoice_integrity_error(db: Session, account_id: int, err_msg: str, items,
                                 invoice_no: Optional[str], invoice_code: Optional[str],
                                 action: str) -> None:
    """发票写入 IntegrityError 的统一映射（错误顺位 BR-37）：

    票号唯一 409 → 同商品重复 422 → 其余冲突 422 通用话术。
    其余冲突不能报成票号重复（409 INVOICE_DUPLICATE_NUMBER）：红字行重复关联
    （uix_invoice_item_original）等非票号约束落进兜底时会误导定位。
    """
    if "uix_account_invoice_no" in err_msg or "invoices.account_id" in err_msg:
        raise _duplicate_invoice_error(db, account_id, invoice_no, invoice_code)
    _raise_duplicate_product_if_hit(err_msg, items)
    logger.warning("发票%s完整性冲突: %s", action, err_msg)
    raise BusinessError(
        code=ErrorCode.VALIDATION_ERROR,
        data={"details": "发票保存失败：数据存在唯一性冲突，请核对发票号码与明细后重试"},
    )


# PDF 文件存储路径
PDF_DIR = _get_pdfs_dir()
if not os.path.exists(PDF_DIR):
    os.makedirs(PDF_DIR)


def _invoice_to_out(inv: Invoice, db: Session = None) -> InvoiceOut:
    """Invoice ORM 对象 → InvoiceOut 响应模型"""
    summary = invoice_red_summary(db, inv) if db is not None else {}
    return InvoiceOut(
        id=inv.id,
        invoice_no=inv.invoice_no,
        invoice_code=inv.invoice_code or "",
        direction=inv.direction,
        invoice_type=inv.invoice_type,
        tax_rate=inv.tax_rate_l1,
        amount_without_tax=inv.amount_without_tax_l1,
        tax_amount=inv.tax_amount_l1,
        amount_with_tax=inv.amount_with_tax_l1,
        counterparty_name=inv.counterparty_name,
        issue_date=inv.issue_date_l1.strftime("%Y-%m-%d") if inv.issue_date_l1 else None,
        pdf_path=inv.pdf_path,
        certification_status=inv.certification_status_l3,
        certification_date=inv.certification_date_l3.strftime("%Y-%m-%d") if inv.certification_date_l3 else None,
        related_order_id=inv.related_order_id,
        related_order_type=inv.related_order_type,
        related_original_invoice_id=inv.related_original_invoice_id,
        is_red_invoice=inv.is_red_invoice,
        change_type=inv.change_type_l1,
        original_business_date=inv.original_business_date_l1,
        change_date=inv.change_date_l1,
        booked_date=inv.booked_date_l1,
        review_status=inv.review_status_l1,
        review_reason=inv.review_reason_l1 or "",
        original_invoice_no=summary.get("original_invoice_no"),
        red_status=summary.get("red_status"),
        red_applied_without_tax=summary.get("red_applied_without_tax"),
        red_applied_tax=summary.get("red_applied_tax"),
        red_applied_with_tax=summary.get("red_applied_with_tax"),
        remaining_without_tax=summary.get("remaining_without_tax"),
        remaining_tax=summary.get("remaining_tax"),
        remaining_with_tax=summary.get("remaining_with_tax"),
        red_pending_count=summary.get("red_pending_count", 0),
        items=[
            InvoiceItemOut(
                id=item.id,
                product_id=item.product_id,
                product_name=item.product.name if item.product else None,
                quantity=item.quantity_l1,
                unit_price=item.unit_price_l1,
                tax_rate=item.tax_rate_l1,
                total_price=item.total_price_l1,
                tax_amount=item.tax_amount_l1,
                amount_with_tax=item.amount_with_tax_l1,
                original_invoice_item_id=item.original_invoice_item_id,
                **(item_red_summary(db, item) if db is not None and not inv.is_red_invoice else {}),
            )
            for item in inv.items
        ],
        notes=inv.notes,
        image_url=inv.image_url or "",
        created_at=inv.created_at
    )


def _purchase_discrepancy_payload(db: Session, invoice: Invoice) -> Optional[dict]:
    """后补专票与采购单金额不一致时，把已登记的差额回显到创建/更新响应（SS-D04）。

    差额行由 CreateInvoice/UpdateInvoice 关联门里的 _register_purchase_invoice_discrepancy
    （crud.invoice_linkage，经 validate_link_target 编排）写入（pending，系统不自动调账）。
    这里只读回显，并列出系统真实支持的处置动作；响应只多一个字段，不改变既有字段与幂等行为。
    """
    row = db.query(models.PurchaseInvoiceDiscrepancy).filter(
        models.PurchaseInvoiceDiscrepancy.account_id == invoice.account_id,
        models.PurchaseInvoiceDiscrepancy.invoice_id == invoice.id,
    ).order_by(models.PurchaseInvoiceDiscrepancy.id.desc()).first()
    if row is None:
        return None
    invoice_total = _d(row.invoice_total_l1)
    purchase_total = _d(row.purchase_total_l1)
    difference = _d(row.difference_l1)
    pending = row.status == "pending"
    return {
        "id": row.id,
        "status": row.status,
        "invoice_total": float(invoice_total),
        "purchase_total": float(purchase_total),
        "difference": float(difference),
        "purchase_order_id": row.purchase_order_id,
        "message": (f"后补发票含税 {invoice_total} 元与采购单含税 {purchase_total} 元"
                    f"相差 {difference} 元，已登记待处理；系统不自动调账"),
        "action_required": pending,
        "todo_key": f"invoice_discrepancy:{row.id}",
        "available_actions": [
            {
                "action": "resolve_invoice_discrepancy",
                "label": "确认差额并标记已处理",
                "endpoint": "/api/business-todos/decision",
            },
            {
                "action": "keep_pending",
                "label": "暂不处理，保留待办",
                "endpoint": None,
            },
        ] if pending else [],
    }


def _with_purchase_discrepancy(out: dict, db: Session, invoice: Invoice) -> dict:
    """把差额登记并入 OperationResult.data，并用 ai_hint 明示待处理（SS-D04）。"""
    payload = _purchase_discrepancy_payload(db, invoice)
    if payload is None:
        return out
    out.setdefault("data", {})["purchase_invoice_discrepancy"] = payload
    if payload["action_required"]:
        out["ai_hint"] = payload["message"]
    return out


@router.get("", response_model=InvoiceListResponse)
async def get_invoices(
    direction: Optional[str] = None,
    invoice_type: Optional[str] = None,
    year: Optional[int] = None,
    quarter: Optional[int] = None,
    certification_status: Optional[str] = None,
    page: int = 1,
    page_size: int = 20,
    db: Session = Depends(get_db),
    account_id: int = Depends(get_account_id)
):
    """获取发票列表，支持筛选；「筛选合计」按整个筛选集聚合返回（#180）"""
    query = db.query(Invoice).filter(Invoice.account_id == account_id)
    
    if direction:
        query = query.filter(Invoice.direction == direction)
    if invoice_type:
        query = query.filter(Invoice.invoice_type == invoice_type)
    if year:
        if quarter:
            # 计算季度起止日期
            start_date, end_date = quarter_bounds(year, quarter)
            query = query.filter(Invoice.issue_date_l1 >= start_date, Invoice.issue_date_l1 < end_date)
        else:
            # 筛选全年
            start_date = datetime(year, 1, 1)
            end_date = datetime(year + 1, 1, 1)
            query = query.filter(Invoice.issue_date_l1 >= start_date, Invoice.issue_date_l1 < end_date)
    if certification_status:
        query = query.filter(Invoice.certification_status_l3 == certification_status)
    
    total = query.count()
    skip = (page - 1) * page_size
    invoices = query.offset(skip).limit(page_size).all()

    # 合计由查询侧对全筛选集聚合（#180）：口径与 crud.finance.tax_declarations
    # ._aggregate_identity 的 effective_invoice 一致——正常蓝票 + 已入账红票，
    # 未入账红字草稿不计入；红票金额为负、天然净额。两处必须同步（回归用例
    # test_invoice_list_summary_matches_tax_report_output_caliber 锁相等）。
    effective_invoice = or_(
        Invoice.is_red_invoice == False,
        and_(Invoice.is_red_invoice == True, Invoice.booked_date_l1.isnot(None)),
    )
    agg = query.filter(effective_invoice).with_entities(
        sqlfunc.coalesce(sqlfunc.sum(Invoice.amount_without_tax_l1), 0),
        sqlfunc.coalesce(sqlfunc.sum(Invoice.tax_amount_l1), 0),
        sqlfunc.coalesce(sqlfunc.sum(Invoice.amount_with_tax_l1), 0),
    ).one()

    invoice_outs = [_invoice_to_out(inv, db) for inv in invoices]
    return InvoiceListResponse(
        total=total, items=invoice_outs,
        summary=InvoiceListSummary(
            amount_without_tax=price_quantize(agg[0]),
            tax_amount=price_quantize(agg[1]),
            amount_with_tax=price_quantize(agg[2]),
        ),
    )


@router.post("")
async def create_invoice(
    invoice: InvoiceCreate,
    db: Session = Depends(get_db),
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator)
):
    """创建发票，校验发票号码唯一性"""
    try:
        cmd = CreateInvoice(
            account_id=account_id,
            operator=operator,
            invoice_no=invoice.invoice_no,
            invoice_code=invoice.invoice_code or "",
            direction=invoice.direction,
            invoice_type=invoice.invoice_type,
            tax_rate=invoice.tax_rate,
            amount_without_tax=invoice.amount_without_tax,
            tax_amount=invoice.tax_amount,
            amount_with_tax=invoice.amount_with_tax,
            counterparty_name=invoice.counterparty_name,
            issue_date=invoice.issue_date,
            pdf_path=invoice.pdf_path,
            certification_status=invoice.certification_status,
            certification_date=invoice.certification_date if invoice.certification_date else None,
            related_order_id=invoice.related_order_id,
            related_order_type=invoice.related_order_type,
            related_original_invoice_id=invoice.related_original_invoice_id,
            is_red_invoice=invoice.is_red_invoice,
            change_type=invoice.change_type,
            original_business_date=invoice.original_business_date,
            change_date=invoice.change_date,
            review_status=invoice.review_status,
            review_reason=invoice.review_reason,
            notes=invoice.notes,
        items=[], payment_method='company')
        db_invoice = dispatch(cmd, db)
    except ValueError as e:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": "创建发票失败，请检查输入数据"})
    except IntegrityError as ie:
        err_msg = str(ie.orig) if ie.orig else str(ie)
        _map_invoice_integrity_error(db, account_id, err_msg, invoice.items,
                                     invoice.invoice_no, invoice.invoice_code, "创建")
    db.refresh(db_invoice)

    # 返回 OperationResult 格式
    result = OperationResult(
        operation=OperationType.CREATE,
        entity_type=EntityType.INVOICE,
        entity_id=db_invoice.id,
        summary=f"发票 {db_invoice.invoice_no} 创建成功，金额 {db_invoice.amount_with_tax_l1}",
        ai_hint="发票已创建。",
        data=_invoice_to_out(db_invoice, db).model_dump(),
    changes={}, success=True)
    return _with_purchase_discrepancy(result.to_dict(), db, db_invoice)


@router.post("/quick")
async def quick_create_invoice(
    invoice: InvoiceQuickCreate,
    db: Session = Depends(get_db),
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator)
):
    """AI 快捷录入发票（规范接口）

    - tax_amount 为外部输入（发票上的实际税额），系统不再内部推导（BR-27）。
    - amount_without_tax = amount_with_tax - tax_amount。
    - 携带可选 `fixed_asset` 嵌套对象时，同事务内原子创建发票 + 固定资产并关联。
    """
    if (invoice.fixed_asset is None
            and (invoice.sale_order_action == "auto_create"
                 or invoice.purchase_order_action == "auto_create")):
        validate_invoice_order_entry(
            invoice.business_date, invoice.payment_method,
            require_payment_method=invoice.direction == InvoiceDirection.IN,
        )
    tax_amount = _d(invoice.tax_amount)
    amount_without_tax = without_tax_from(invoice.amount_with_tax, tax_amount)

    try:
        with write_transaction(db):
            if invoice.fixed_asset is not None:
                fa = invoice.fixed_asset
                cmd = CreateInvoiceWithFixedAsset(
                    account_id=account_id,
                    operator=operator,
                    invoice_no=invoice.invoice_no,
                    invoice_code=invoice.invoice_code or "",
                    direction=invoice.direction,
                    invoice_type=invoice.invoice_type,
                    tax_rate=invoice.tax_rate,
                    amount_with_tax=invoice.amount_with_tax,
                    tax_amount=tax_amount,
                    counterparty_name=invoice.counterparty_name,
                    seller_name=invoice.seller_name,
                    buyer_name=invoice.buyer_name,
                    issue_date=invoice.issue_date,
                    notes=invoice.notes,
                    items=[it.model_dump() for it in invoice.items],
                    purchase_order_action=invoice.purchase_order_action,
                    related_original_invoice_id=invoice.related_original_invoice_id,
                    is_red_invoice=invoice.is_red_invoice,
                    change_type=invoice.change_type,
                    original_business_date=invoice.original_business_date,
                    change_date=invoice.change_date,
                    review_status=invoice.review_status,
                    review_reason=invoice.review_reason,
                    asset_code=fa.asset_code,
                    asset_name=fa.asset_name,
                    category=fa.category,
                    salvage_rate=fa.salvage_rate,
                    useful_life=fa.useful_life,
                    depreciation_method=fa.depreciation_method,
                    start_date=fa.start_date,
                    accumulated_depreciation=fa.accumulated_depreciation,
                    asset_status=fa.asset_status,
                    # 认证事实随录入携带（GT-D06）；未提供按不适用处理
                    certification_status=(
                        invoice.certification_status
                        or (CertificationStatus.PENDING
                            if invoice.direction == "in" and invoice.invoice_type == "special"
                            else CertificationStatus.N_A)),
                    certification_date=invoice.certification_date)
                result = dispatch(cmd, db)
                db_invoice = result[EntityType.INVOICE.value]
                db_asset = result["asset"]
            else:
                cmd = CreateInvoice(
                    account_id=account_id,
                    operator=operator,
                    invoice_no=invoice.invoice_no,
                    invoice_code=invoice.invoice_code or "",
                    direction=invoice.direction,
                    invoice_type=invoice.invoice_type,
                    tax_rate=invoice.tax_rate,
                    amount_without_tax=amount_without_tax,
                    tax_amount=tax_amount,
                    amount_with_tax=invoice.amount_with_tax,
                    counterparty_name=invoice.counterparty_name,
                    seller_name=invoice.seller_name,
                    buyer_name=invoice.buyer_name,
                    issue_date=invoice.issue_date,
                    image_url=invoice.image_url,
                    notes=invoice.notes,
                    items=[it.model_dump() for it in invoice.items],
                    sale_order_action=invoice.sale_order_action,
                    purchase_order_action=invoice.purchase_order_action,
                    payment_method=invoice.payment_method or "company",
                    business_date=invoice.business_date,
                    advancer_name=invoice.advancer_name,
                    advance_date=invoice.advance_date,
                    purpose=invoice.purpose,
                    related_order_id=invoice.related_order_id,
                    related_order_type=invoice.related_order_type,
                    related_original_invoice_id=invoice.related_original_invoice_id,
                    is_red_invoice=invoice.is_red_invoice,
                    change_type=invoice.change_type,
                    original_business_date=invoice.original_business_date,
                    change_date=invoice.change_date,
                    review_status=invoice.review_status,
                    review_reason=invoice.review_reason,
                    certification_status=(
                        invoice.certification_status
                        or (CertificationStatus.PENDING
                            if invoice.direction == "in" and invoice.invoice_type == "special"
                            else CertificationStatus.N_A)),
                    certification_date=invoice.certification_date)
                db_invoice = dispatch(cmd, db)
                db_asset = None
    except ValueError as e:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": "创建发票失败，请检查输入数据"})
    except IntegrityError as ie:
        err_msg = str(ie.orig) if ie.orig else str(ie)
        _map_invoice_integrity_error(db, account_id, err_msg, invoice.items,
                                     invoice.invoice_no, invoice.invoice_code, "快捷创建")
    db.refresh(db_invoice)
    if db_asset is not None:
        db.refresh(db_asset)

    # 统一返回 OperationResult（修复：原 response_model=InvoiceOut 与实际返回体不一致）
    op = OperationResult(
        operation=OperationType.CREATE,
        entity_type=EntityType.INVOICE,
        entity_id=db_invoice.id,
        summary=f"发票 {db_invoice.invoice_no} 创建成功，金额 {db_invoice.amount_with_tax_l1}",
        ai_hint="发票 + 固定资产已原子创建并关联。" if db_asset else "发票已创建。",
        data=_invoice_to_out(db_invoice, db).model_dump(),
    changes={}, success=True)
    out = op.to_dict()
    _with_purchase_discrepancy(out, db, db_invoice)
    if db_invoice.related_order_id and db_invoice.related_order_type == EntityType.SALE_ORDER.value:
        out["sale_order_id"] = db_invoice.related_order_id
    if db_asset is not None:
        out["data"][EntityType.FIXED_ASSET.value] = {
            "id": db_asset.id,
            "asset_code": db_asset.asset_code,
            "name": db_asset.name,
            "original_value": str(db_asset.original_value_l1),
            "start_date": db_asset.start_date_l1.isoformat() if db_asset.start_date_l1 else None,
        }
    return out


@router.post("/upload", response_model=InvoiceOut)
async def upload_pdf(
    file: UploadFile = File(...),
    invoice_no: str = Form(...),
    invoice_code: str = Form(""),
    direction: str = Form(...),
    invoice_type: str = Form(...),
    amount_with_tax: Decimal = Form(...),
    tax_amount: Decimal = Form(...),
    tax_rate: Optional[Decimal] = Form(None),
    counterparty_name: str = Form(...),
    issue_date: str = Form(...),
    notes: str = Form(None),
    db: Session = Depends(get_db),
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator)
):
    """上传发票PDF并创建发票记录（前端 el-upload 使用，AI 应走 /quick）"""
    # 保存PDF文件（.pdf 扩展名校验）
    if not file.filename.endswith('.pdf'):
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": "只支持PDF文件"})
    safe_filename = os.path.basename(file.filename)
    file_path = os.path.join(PDF_DIR, f"{account_id}_{safe_filename}")
    with open(file_path, "wb") as buffer:
        buffer.write(await file.read())

    # BR-27: tax_amount 为外部输入，不推导
    amount_without_tax = without_tax_from(amount_with_tax, tax_amount)

    # 日期解析与唯一性校验由 CreateInvoice Command 负责，路由层不再重复
    try:
        cmd = CreateInvoice(
            account_id=account_id,
            operator=operator,
            invoice_no=invoice_no,
            invoice_code=invoice_code,
            direction=direction,
            invoice_type=invoice_type,
            tax_rate=tax_rate,
            amount_without_tax=amount_without_tax,
            tax_amount=tax_amount,
            amount_with_tax=amount_with_tax,
            counterparty_name=counterparty_name,
            issue_date=issue_date,
            pdf_path=file_path,
            notes=notes,
        # GT-D03：进项专票上传后是「待认证」，不是「无需认证」；
        # 普通票与销项票才是不适用认证。
        certification_status=(
            CertificationStatus.PENDING
            if direction == "in" and invoice_type == "special"
            else CertificationStatus.N_A),
        items=[], payment_method='company')
        db_invoice = dispatch(cmd, db)
    except IntegrityError as ie:
        err_msg = str(ie.orig) if ie.orig else str(ie)
        # 与 create/quick/update 同款映射：非票号约束冲突不报 409 票号重复
        _map_invoice_integrity_error(db, account_id, err_msg, None,
                                     invoice_no, invoice_code, "上传")
    db.refresh(db_invoice)
    return _invoice_to_out(db_invoice, db)


@router.get("/{invoice_id}", response_model=InvoiceOut)
async def get_invoice(
    invoice_id: int,
    db: Session = Depends(get_db),
    account_id: int = Depends(get_account_id)
):
    """发票详情：含逐行明细、已红冲/剩余额度，用于红票录入选择原行。"""
    invoice = db.query(Invoice).filter(
        Invoice.id == invoice_id,
        Invoice.account_id == account_id,
    ).first()
    if not invoice:
        raise BusinessError(code=ErrorCode.INVOICE_NOT_FOUND, data={"invoice_id": invoice_id})
    return _invoice_to_out(invoice, db)


@router.get("/{invoice_id}/pdf")
async def get_invoice_pdf(
    invoice_id: int,
    db: Session = Depends(get_db),
    account_id: int = Depends(get_account_id)
):
    """返回PDF文件"""
    invoice = db.query(Invoice).filter(
        Invoice.id == invoice_id,
        Invoice.account_id == account_id
    ).first()
    
    if not invoice:
        raise BusinessError(code=ErrorCode.INVOICE_NOT_FOUND)

    if not invoice.pdf_path or not os.path.exists(invoice.pdf_path):
        raise BusinessError(code=ErrorCode.INVOICE_PDF_NOT_FOUND)
    
    return FileResponse(invoice.pdf_path, media_type="application/pdf")


@router.post("/{invoice_id}/certify")
async def certify_invoice_endpoint(
    invoice_id: int,
    body: dict = None,
    db: Session = Depends(get_db),
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator)
):
    """认证进项专票

    - certification_date 必填，格式 YYYY-MM-DD，必须由用户录入。
    """
    certification_date = (body or {}).get("certification_date")
    dispatch(CertifyInvoice(
        account_id=account_id,
        operator=operator,
        invoice_id=invoice_id,
        certification_date=certification_date,
    ), db)
    
    # 返回 OperationResult 格式
    result = OperationResult(
        operation=OperationType.UPDATE,
        entity_type=EntityType.INVOICE,
        entity_id=invoice_id,
        summary=f"发票认证成功",
        ai_hint="发票已认证，可在税务报表中抵扣进项税额。",
        data={"invoice_id": invoice_id},
    changes={}, success=True)
    return result.to_dict()


@router.post("/{invoice_id}/reverse")
async def reverse_invoice(
    invoice_id: int,
    body: dict = None,
    db: Session = Depends(get_db),
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator)
):
    """红字发票冲红：用户先独立录入红字发票，再调用本接口做关联和级联冲红

    请求体：
    - red_invoice_id: 用户已录入的红字发票 ID（必填）
    - reason: 冲红原因（可选）

    级联规则：
    - 销项发票（关联销售单）：冲红收入/应收/税额凭证 + 库存回退
    - 进项发票（关联采购单）：冲红存货/应付/税额凭证 + 库存退回
    - 独立发票：仅标记原发票已冲红
    """
    body = body or {}
    red_invoice_id = body.get("red_invoice_id")
    reason = body.get("reason", "")
    if not red_invoice_id:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "red_invoice_id 必填"},
            ai_instruction="STOP_RETRYING. 红字发票必须用户独立录入，然后通过 red_invoice_id 指定。"
        )
    result = dispatch(ReverseInvoice(
        account_id=account_id,
        operator=operator,
        original_invoice_id=invoice_id,
        red_invoice_id=red_invoice_id,
        reason=reason,
    ), db)

    original = result["original_invoice"]
    red = result["red_invoice"]
    cascade = result["cascade"]

    op = OperationResult(
        operation=OperationType.UPDATE,
        entity_type=EntityType.INVOICE,
        entity_id=invoice_id,
        summary=f"红字发票冲红: {original.invoice_no} → {red.invoice_no}",
        ai_hint=f"原发票已标记冲红，红字发票 {red.invoice_no} 已创建。级联操作: {', '.join(cascade)}",
        data={
            "original_invoice_id": invoice_id,
            "original_invoice_no": original.invoice_no,
            "red_invoice_id": red.id,
            "red_invoice_no": red.invoice_no,
            "red_amount_with_tax": str(red.amount_with_tax_l1),
            "cascade": cascade,
        },
    changes={}, success=True)
    return op.to_dict()


@router.put("/{invoice_id}")
async def update_invoice(
    invoice_id: int,
    invoice_update: InvoiceUpdate,
    db: Session = Depends(get_db),
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator)
):
    """更新发票"""
    try:
        update_kwargs = {}
        for k in ('invoice_no', 'direction', 'invoice_type',
                  'amount_without_tax', 'tax_amount', 'amount_with_tax',
                  'counterparty_name', 'issue_date', 'pdf_path',
                  'certification_status', 'certification_date',
                  'related_order_id', 'related_order_type',
                  'change_type', 'original_business_date', 'change_date',
                  'review_status', 'review_reason',
                  'notes', 'image_url'):
            v = getattr(invoice_update, k, None)
            if v is not None:
                update_kwargs[k] = v
        if 'tax_rate' in invoice_update.model_fields_set:
            update_kwargs['tax_rate'] = invoice_update.tax_rate
            update_kwargs['tax_rate_provided'] = True
        if 'items' in invoice_update.model_fields_set and invoice_update.items is not None:
            update_kwargs['items'] = [it.model_dump() for it in invoice_update.items]
        cmd = UpdateInvoice(
            account_id=account_id,
            operator=operator,
            invoice_id=invoice_id,
            **update_kwargs
        )
        invoice = dispatch(cmd, db)
    except IntegrityError as ie:
        err_msg = str(ie.orig) if ie.orig else str(ie)
        # 兜底与 create/quick 同款 422 通用话术：其余约束冲突（如红字行重复关联
        # uix_invoice_item_original）不是票号重复，报 409 INVOICE_DUPLICATE_NUMBER 会误导定位
        _map_invoice_integrity_error(db, account_id, err_msg, invoice_update.items,
                                     invoice_update.invoice_no, invoice_update.invoice_code, "更新")
    db.refresh(invoice)
    
    # 返回 OperationResult 格式
    result = OperationResult(
        operation=OperationType.UPDATE,
        entity_type=EntityType.INVOICE,
        entity_id=invoice.id,
        summary=f"发票 {invoice.invoice_no} 更新成功",
        ai_hint="发票已更新。",
        data=_invoice_to_out(invoice, db).model_dump(),
    changes={}, success=True)
    return _with_purchase_discrepancy(result.to_dict(), db, invoice)


@router.delete("/{invoice_id}")
async def delete_invoice(
    invoice_id: int,
    db: Session = Depends(get_db),
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator)
):
    """删除发票（已废弃，请使用 POST /{id}/reverse 冲红）"""
    raise BusinessError(
        code=ErrorCode.VALIDATION_ERROR,
        data={"details": f"发票不支持物理删除，请使用 POST /api/invoices/{invoice_id}/reverse 冲红"},
        ai_instruction="STOP_RETRYING. 发票不允许物理删除，请使用冲红接口。"
    )


# ── 金额推导预填（T2/#114）：本端点不做任何算术，计算只经 utils/price.py ──

def _derive_line(line: DeriveAmountsLineInput) -> DeriveAmountsLineResult:
    """单行推导。三种模式对应真相源的三个入口，缺参/越界走统一校验错误。"""
    if line.mode == "价税合计":
        if line.amount_with_tax is None or line.tax_rate is None:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": "价税合计模式需要 amount_with_tax 与 tax_rate"})
        without_tax, tax_amount = split_amounts(line.amount_with_tax, line.tax_rate)
        return DeriveAmountsLineResult(
            amount_without_tax=without_tax,
            tax_amount=tax_amount,
            amount_with_tax=price_quantize(line.amount_with_tax),
        )
    if line.mode == "不含税金额":
        if line.amount_without_tax is None or line.tax_rate is None:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": "不含税金额模式需要 amount_without_tax 与 tax_rate"})
        tax_amount = tax_from_rate(line.amount_without_tax, line.tax_rate)
        return DeriveAmountsLineResult(
            amount_without_tax=price_quantize(line.amount_without_tax),
            tax_amount=tax_amount,
            amount_with_tax=with_tax_from(line.amount_without_tax, tax_amount),
        )
    # 票面税额（BR-27：外部进项票只认票面，系统只做减法拆分）
    if line.mode == "票面税额":
        if line.amount_with_tax is None or line.tax_amount is None:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": "票面税额模式需要 amount_with_tax 与 tax_amount"})
        gross = _d(line.amount_with_tax)
        tax = _d(line.tax_amount)
        if abs(tax) > abs(gross):
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": "税额不能大于价税合计"})
        return DeriveAmountsLineResult(
            amount_without_tax=without_tax_from(gross, tax),
            tax_amount=price_quantize(tax),
            amount_with_tax=price_quantize(gross),
        )
    # 含税合成（开票边界整票汇总：不含税 + 税额 → 价税合计）
    if line.amount_without_tax is None or line.tax_amount is None:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": "含税合成模式需要 amount_without_tax 与 tax_amount"})
    without = _d(line.amount_without_tax)
    tax = _d(line.tax_amount)
    return DeriveAmountsLineResult(
        amount_without_tax=price_quantize(without),
        tax_amount=price_quantize(tax),
        amount_with_tax=with_tax_from(without, tax),
    )


@router.post("/derive-amounts", response_model=DeriveAmountsResponse)
def derive_amounts(
    payload: DeriveAmountsRequest,
    account_id: int = Depends(get_account_id),
):
    """发票录入预填的推导出口，支持批量（开票边界整票一次算定）。

    与 MCP 工具的分工：本端点服务前端预填（用户可改）；MCP 只收票面税额。
    """
    return DeriveAmountsResponse(results=[_derive_line(line) for line in payload.lines])
