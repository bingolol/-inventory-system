import io
import csv
from datetime import date
from urllib.parse import quote
from fastapi import APIRouter, Depends, Query, UploadFile, File, Form
from typing import List, Literal
from fastapi.responses import StreamingResponse
from fastapi.encoders import jsonable_encoder
from schemas.action_receipts import TemplatePreviewOut
from errors import BusinessError, ErrorCode
from sqlalchemy.orm import Session
from database import get_db
from account_dep import get_account_id
import crud, models
from enums import OrderStatus
from openpyxl import Workbook
from services.report_statements import read_income_statement
from lineage import reads
from models import Inventory, Product

router = APIRouter()


def _stream_excel(wb: Workbook, filename: str):
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    encoded = quote(f"{filename}.xlsx", safe='')
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{encoded}"}
    )


def _stream_csv(rows: List[list], headers: List[str], filename: str):
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(headers)
    for row in rows:
        writer.writerow(row)
    buf.seek(0)
    encoded = quote(f"{filename}.csv", safe='')
    return StreamingResponse(
        buf,
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{encoded}"}
    )


@router.get("/products")
@reads(Product.purchase_price_l3)
@reads(Product.sale_price_l3)
@reads(Inventory.quantity_l4)
def export_products(format: str = "excel", search: str = None, category: str = None, account_id: int = Depends(get_account_id), db: Session = Depends(get_db)):
    _, products = crud.list_products(db, account_id, limit=10000, search=search, category=category)
    headers = ["ID", "编码", "名称", "分类", "单位", "进价", "售价", "库存", "预警线", "描述"]
    rows = [[p.id, p.sku, p.name, p.category, p.unit, p.purchase_price_l3, p.sale_price_l3,
             p.inventory.quantity_l4 if p.inventory else 0, p.min_stock_l3, p.description] for p in products]
    filename = "商品列表"
    if format == "csv":
        return _stream_csv(rows, headers, filename)
    wb = Workbook()
    ws = wb.active
    ws.title = "商品列表"
    ws.append(headers)
    for row in rows:
        ws.append(row)
    for col in [5, 6]:
        for row in ws.iter_rows(min_row=2, min_col=col, max_col=col):
            for cell in row:
                cell.number_format = '#,##0.00'
    return _stream_excel(wb, filename)


@router.get("/inventory")
# 库存价值是成本引擎算好的展示值，经本地变量（inv_cache）装配进导出文件，出口层声明（§2.12）
@reads(Inventory.total_value_l4)
def export_inventory(format: str = "excel", alert_only: bool = False, account_id: int = Depends(get_account_id), db: Session = Depends(get_db)):
    _, items = crud.list_inventory(db, account_id, limit=10000, alert_only=alert_only)
    headers = ["ID", "编码", "名称", "分类", "单位", "当前库存", "预警线", "状态", "进价", "售价", "库存价值"]
    rows = []
    for p, qty in items:
        qty = int(qty) if qty is not None else 0
        status = "负库存" if qty < 0 else ("不足" if qty < p.min_stock_l3 else "正常")
        inv_cache = p.inventory
        total_value = float(inv_cache.total_value_l4) if inv_cache and inv_cache.total_value_l4 is not None else 0
        rows.append([p.id, p.sku or "", p.name or "", p.category or "",
                     p.unit or "", qty, p.min_stock_l3 or 0, status,
                     p.purchase_price_l3 or 0, p.sale_price_l3 or 0,
                     # 单一真相源：库存价值读 Inventory.total_value（引擎维护的移动加权平均缓存），
                     # 禁止用 qty × Product.purchase_price（主数据静态字段，不反映实际采购成本）
                     total_value])
    filename = "库存清单"
    if format == "csv":
        return _stream_csv(rows, headers, filename)
    wb = Workbook()
    ws = wb.active
    ws.title = "库存清单"
    ws.append(headers)
    for row in rows:
        ws.append(row)
    return _stream_excel(wb, filename)


@router.get("/purchases")
def export_purchases(format: str = "excel", start_date: str = None, end_date: str = None, account_id: int = Depends(get_account_id), db: Session = Depends(get_db)):
    orders = crud.get_purchase_report(db, account_id, start_date, end_date)
    headers = ["单号", "订单ID", "日期", "供应商", "订单总价", "状态", "商品", "数量", "单价", "小计", "备注"]
    rows = []
    total_qty = 0
    total_amount = 0
    for o in orders:
        for item in o.items:
            rows.append([
                o.order_no or "", o.id,
                o.purchase_date_l1.strftime("%Y-%m-%d %H:%M") if o.purchase_date_l1 else "",
                o.supplier.name if o.supplier else "",
                o.total_price_l1, o.status,
                item.product.name if item.product else "", item.quantity_l1,
                item.unit_price_l1, item.total_price_l1, o.notes
            ])
            total_qty += item.quantity_l1
            total_amount += item.total_price_l1
    filename = "采购报表"
    if format == "csv":
        return _stream_csv(rows, headers, filename)
    wb = Workbook()
    ws = wb.active
    ws.title = "采购报表"
    ws.append(headers)
    ws.append(["", "", "", "合计", sum(o.total_price_l1 for o in orders), "", total_qty, "", total_amount, ""])
    for row in rows:
        ws.append(row)
    return _stream_excel(wb, filename)


@router.get("/sales")
def export_sales(format: str = "excel", start_date: str = None, end_date: str = None, account_id: int = Depends(get_account_id), db: Session = Depends(get_db)):
    orders = crud.get_sale_report(db, account_id, start_date, end_date)
    headers = ["单号", "订单ID", "日期", "客户", "订单总价", "状态", "商品", "数量", "单价", "小计", "备注"]
    rows = []
    total_qty = 0
    total_amount = 0
    for o in orders:
        for item in o.items:
            rows.append([
                o.order_no or "", o.id,
                o.sale_date_l1.strftime("%Y-%m-%d %H:%M") if o.sale_date_l1 else "",
                o.customer.name if o.customer else "散客",
                o.total_price_l1, o.status,
                item.product.name if item.product else "", item.quantity_l1,
                item.unit_price_l1, item.total_price_l1, o.notes
            ])
            total_qty += item.quantity_l1
            total_amount += item.total_price_l1
    filename = "销售报表"
    if format == "csv":
        return _stream_csv(rows, headers, filename)
    wb = Workbook()
    ws = wb.active
    ws.title = "销售报表"
    ws.append(headers)
    ws.append(["", "", "", "合计", sum(o.total_price_l1 for o in orders), "", total_qty, "", total_amount, ""])
    for row in rows:
        ws.append(row)
    return _stream_excel(wb, filename)


@router.get("/products-batch")
@reads(Inventory.quantity_l4)
def export_products_batch(
    product_ids: str,
    format: str = "excel",
    account_id: int = Depends(get_account_id),
    db: Session = Depends(get_db)
):
    """批量导出指定商品
    product_ids: 逗号分隔的商品ID列表，如 "1,2,3"
    """
    import models
    try:
        ids = [int(x.strip()) for x in product_ids.split(",") if x.strip()]
    except ValueError:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": "product_ids 必须是逗号分隔的整数列表"})
    if not ids:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": "product_ids 不能为空"})

    products = db.query(models.Product).filter(
        models.Product.account_id == account_id,
        models.Product.id.in_(ids)
    ).all()

    headers = ["ID", "编码", "名称", "分类", "单位", "进价", "售价", "库存", "预警线", "描述", "创建时间"]
    rows = []
    for p in products:
        rows.append([
            p.id, p.sku, p.name, p.category, p.unit,
            p.purchase_price_l3, p.sale_price_l3,
            p.inventory.quantity_l4 if p.inventory else 0,
            p.min_stock_l3, p.description,
            p.created_at.strftime("%Y-%m-%d %H:%M") if p.created_at else ""
        ])

    filename = f"库存商品导出_{len(products)}条"
    if format == "csv":
        return _stream_csv(rows, headers, filename)

    wb = Workbook()
    ws = wb.active
    ws.title = "商品导出"
    ws.append(headers)
    for row in rows:
        ws.append(row)
    for col in [6, 7]:
        for row in ws.iter_rows(min_row=2, min_col=col, max_col=col):
            for cell in row:
                cell.number_format = '#,##0.00'
    return _stream_excel(wb, filename)


@router.get("/profit")
def export_profit(format: str = "excel", start_date: str = None, end_date: str = None, account_id: int = Depends(get_account_id), db: Session = Depends(get_db)):
    """导出利润报表：利润数字走申报口径利润表，订单行仅作业务计数。"""
    start = start_date or "2000-01-01"
    end = end_date or date.today().isoformat()
    income = read_income_statement(db, account_id, start, end)

    q_sale = db.query(models.SaleOrder).filter(
        models.SaleOrder.account_id == account_id,
        models.SaleOrder.status == OrderStatus.COMPLETED,
    )
    if start_date:
        q_sale = q_sale.filter(models.SaleOrder.sale_date_l1 >= start_date)
    if end_date:
        q_sale = q_sale.filter(models.SaleOrder.sale_date_l1 <= end_date)
    sale_orders = q_sale.all()

    q_purchase = db.query(models.PurchaseOrder).filter(
        models.PurchaseOrder.account_id == account_id,
        models.PurchaseOrder.status == OrderStatus.COMPLETED,
    )
    if start_date:
        q_purchase = q_purchase.filter(models.PurchaseOrder.purchase_date_l1 >= start_date)
    if end_date:
        q_purchase = q_purchase.filter(models.PurchaseOrder.purchase_date_l1 <= end_date)
    purchase_orders = q_purchase.all()

    wb = Workbook()
    ws = wb.active
    ws.title = "利润报表"
    ws.append(["业务计数（非申报口径）"])
    ws.append(["采购笔数", len(purchase_orders), "销售笔数", len(sale_orders)])
    ws.append([])
    ws.append(["申报口径利润表", f"{start} 至 {end}"])
    ws.append(["营业收入", income["revenue"], "营业成本", income["cost_of_goods_sold"]])
    ws.append(["毛利", income["gross_profit"], "营业利润", income["operating_profit"]])
    ws.append(["利润总额", income["gross_profit_total"], "净利润", income["net_profit"]])
    ws.append([])
    ws.append(["采购明细（业务计数）"])
    ws.append(["单号", "订单ID", "日期", "供应商", "商品", "数量", "单价", "小计", "状态"])
    for o in purchase_orders:
        for item in o.items:
            ws.append([o.order_no or "", o.id, o.purchase_date_l1.strftime("%Y-%m-%d %H:%M") if o.purchase_date_l1 else "",
                       o.supplier.name if o.supplier else "", item.product.name if item.product else "",
                       item.quantity_l1, item.unit_price_l1, item.total_price_l1, o.status])
    ws.append([])
    ws.append(["销售明细（业务计数）"])
    ws.append(["单号", "订单ID", "日期", "客户", "商品", "数量", "单价", "小计", "状态"])
    for o in sale_orders:
        for item in o.items:
            ws.append([o.order_no or "", o.id, o.sale_date_l1.strftime("%Y-%m-%d %H:%M") if o.sale_date_l1 else "",
                       o.customer.name if o.customer else "散客", item.product.name if item.product else "",
                       item.quantity_l1, item.unit_price_l1, item.total_price_l1, o.status])
    filename = "利润报表"
    if format == "csv":
        buf = io.StringIO()
        writer = csv.writer(buf)
        for row in ws.iter_rows(values_only=True):
            writer.writerow(row)
        buf.seek(0)
        return StreamingResponse(buf, media_type="text/csv",
                                 headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(f'{filename}.csv', safe='')}"})
    return _stream_excel(wb, filename)


@router.get("/cwbb-xqykjzz")
def export_cwbb_xqykjzz(
    report_type: str = Query(..., description="报表类型: monthly / quarterly / annual"),
    date: str = Query(..., description="报表日期 (YYYY-MM-DD)"),
    account_id: int = Depends(get_account_id),
    db: Session = Depends(get_db)
):
    """导出小企业会计准则财务报表（会小企01/02/03表）.xls"""
    if report_type not in ("monthly", "quarterly", "annual"):
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": "report_type 必须是 monthly / quarterly / annual"})

    raise BusinessError(code=ErrorCode.REPORT_TEMPLATE_REQUIRED)


@router.post('/cwbb-xqykjzz/preview', response_model=TemplatePreviewOut)
async def preview_selected_template(
    template: UploadFile = File(...), report_type: Literal['monthly', 'quarterly', 'annual'] = Form(...),
    date: str = Form(...), account_id: int = Depends(get_account_id), db: Session = Depends(get_db),
):
    from services.report_precheck import export_gate
    from services.report_template import preview_template
    content = await template.read(5 * 1024 * 1024 + 1)
    account = db.query(models.Account).filter(models.Account.id == account_id).first()
    report = crud.generate_cwbb_xqykjzz(db, account_id, report_type, date, account)
    return jsonable_encoder(preview_template(content, template.filename, report,
                            export_gate(db, account_id, report)))


@router.post('/cwbb-xqykjzz')
async def export_selected_template(
    template: UploadFile = File(...), report_type: Literal['monthly', 'quarterly', 'annual'] = Form(...),
    date: str = Form(...), expected_fingerprint: str = Form(...),
    account_id: int = Depends(get_account_id), db: Session = Depends(get_db),
):
    from services.report_precheck import export_gate
    from services.report_template import export_template
    content = await template.read(5 * 1024 * 1024 + 1)
    account = db.query(models.Account).filter(models.Account.id == account_id).first()
    report = crud.generate_cwbb_xqykjzz(db, account_id, report_type, date, account)
    result = export_template(content, template.filename, report, expected_fingerprint,
                             export_gate(db, account_id, report))
    filename = quote(f'财务报表_{report_type}_{date}.xls', safe='')
    return StreamingResponse(io.BytesIO(result), media_type='application/vnd.ms-excel',
        headers={'Content-Disposition': f"attachment; filename*=UTF-8''{filename}"})
