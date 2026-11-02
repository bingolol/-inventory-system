"""固定资产路由

写操作（折旧、处置）下沉到 commands.fixed_asset_commands，
router 只负责 HTTP 解析 + dispatch。
"""

from fastapi import APIRouter, Depends, Query
from errors import BusinessError, ErrorCode, ActionType
from sqlalchemy import func as sqlfunc
from sqlalchemy.orm import Session
from typing import Optional
from decimal import Decimal

from database import get_db
import models
from schemas import (
    FixedAssetCreate, FixedAssetUpdate, FixedAssetOut, FixedAssetWithInvoiceUpdate,
    FixedAssetListResponse, FixedAssetListSummary,
)
from account_dep import get_account_id, get_operator
from dependencies import Pagination
from utils import Q2, _d
from utils.price import tax_from_rate, with_tax_from
import crud
from uow import unit_of_work
from commands.base import dispatch, dispatch_safe
from commands.fixed_asset_commands import (
    DepreciateFixedAsset,
    BatchDepreciateFixedAssets,
    DisposeFixedAsset,
)
from finance_integration import post_journal
from operation_result import EntityType

router = APIRouter()


def _to_out(asset) -> FixedAssetOut:
    return FixedAssetOut(
        id=asset.id,
        account_id=asset.account_id,
        asset_code=asset.asset_code or "",
        name=asset.name,
        category=asset.category,
        original_value=asset.original_value_l1,
        salvage_rate=asset.salvage_rate_l3,
        useful_life=asset.useful_life_l3,
        depreciation_method=asset.depreciation_method_l3 or "年限平均法",
        start_date=asset.start_date_l1.isoformat() if asset.start_date_l1 else "",
        accumulated_depreciation=asset.accumulated_depreciation_l4,
        status=asset.status or "在用",
        created_at=asset.created_at,
        updated_at=asset.updated_at,
    )


@router.get("", response_model=FixedAssetListResponse)
def list_fixed_assets(
    status: Optional[str] = None,
    pag: Pagination = Depends(),
    account_id: int = Depends(get_account_id),
    db: Session = Depends(get_db),
):
    """获取固定资产列表，支持按状态筛选；原值/累计折旧合计按整个筛选集聚合（#180）"""
    assets = crud.list_fixed_assets(db, account_id, status=status)
    total = len(assets)
    paged = assets[pag.skip: pag.skip + pag.limit]

    # 合计由查询侧 SQL 聚合同一筛选条件（与 crud.list_fixed_assets 同口径），
    # 前端不得对 paged（当前页）reduce
    filters = [models.FixedAsset.account_id == account_id]
    if status:
        filters.append(models.FixedAsset.status == status)
    original_total = _d(db.query(
        sqlfunc.coalesce(sqlfunc.sum(models.FixedAsset.original_value_l1), 0)
    ).filter(*filters).scalar()).quantize(Q2)
    depreciation_total = _d(db.query(
        sqlfunc.coalesce(sqlfunc.sum(models.FixedAsset.accumulated_depreciation_l4), 0)
    ).filter(*filters).scalar()).quantize(Q2)

    return FixedAssetListResponse(
        total=total, items=[_to_out(a) for a in paged],
        summary=FixedAssetListSummary(
            original_value_total=original_total,
            accumulated_depreciation_total=depreciation_total,
        ),
    )


@router.post("", response_model=FixedAssetOut)
def create_fixed_asset(
    data: FixedAssetCreate,
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator),
    db: Session = Depends(get_db),
):
    """创建固定资产"""
    from services.personal_advance_link import create_linked_asset_advance

    advancer_name = (data.advancer_name or "").strip()
    if data.payment_method == "private_advance" and not advancer_name:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
            data={"details": "个人垫付建卡必须明确填写 advancer_name（实际垫付人），不得使用系统默认姓名"},
            ai_instruction="STOP_RETRYING. 请先向用户确认实际垫付人姓名，再提交建卡；不得猜测或使用默认姓名。")
    if data.payment_method != "private_advance" and advancer_name:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
            data={"details": "advancer_name 只在 payment_method=private_advance 时填写"})
    with unit_of_work(db):
        asset = crud.create_fixed_asset(db, account_id, data, operator=operator)
        # 价税分离：一般纳税人传 tax_rate > 0 时，engine_journal 会拆出 222102 进项税
        tax_amount = tax_from_rate(data.original_value, data.tax_rate)
        journal_source = {
            "asset_id": asset.id,
            "original_value": data.original_value,
            "date": data.start_date,
            "source_model": EntityType.FIXED_ASSET.value,
            "source_id": asset.id,
            "payment_method": data.payment_method,
        }
        if data.payment_method == "private_advance":
            journal_source["amount_with_tax"] = with_tax_from(data.original_value, tax_amount)
        else:
            # 无供应商字段的直接路由按资产本身挂往来，付款结算沿同资产往来核销
            journal_source["partner_id"] = asset.id
            journal_source["partner_type"] = EntityType.FIXED_ASSET.value
        if tax_amount > 0:
            journal_source["tax_amount"] = tax_amount
            journal_source.setdefault("amount_with_tax", with_tax_from(data.original_value, tax_amount))
            journal_source["account_config"] = {"enable_vat_deduction": True}
        post_journal(db, account_id, EntityType.FIXED_ASSET_PURCHASE.value, journal_source)
        if data.payment_method == "private_advance":
            # 明细不单独过账：2241 负债由资产凭证承载，明细负责按人偿还台账
            create_linked_asset_advance(db, account_id, asset, advancer_name=advancer_name)
    db.refresh(asset)
    return _to_out(asset)


@router.put("/{asset_id}", response_model=FixedAssetOut)
def update_fixed_asset(
    asset_id: int,
    data: FixedAssetUpdate,
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator),
    db: Session = Depends(get_db),
):
    """更新固定资产"""
    with unit_of_work(db):
        asset = crud.update_fixed_asset(db, account_id, asset_id, data, operator=operator)
        if not asset:
            raise BusinessError(code=ErrorCode.FIXED_ASSET_NOT_FOUND, data={"asset_id": asset_id})
    db.refresh(asset)
    return _to_out(asset)


@router.delete("/{asset_id}")
def delete_fixed_asset(
    asset_id: int,
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator),
    db: Session = Depends(get_db),
):
    """删除固定资产"""
    with unit_of_work(db):
        ok = crud.delete_fixed_asset(db, account_id, asset_id, operator=operator)
        if not ok:
            raise BusinessError(code=ErrorCode.FIXED_ASSET_NOT_FOUND, data={"asset_id": asset_id})
    return {"message": "固定资产已删除"}


@router.post("/{asset_id}/depreciate")
def depreciate_fixed_asset(
    asset_id: int,
    period: str = Query(..., description="计提期间 YYYY-MM"),
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator),
    db: Session = Depends(get_db),
):
    """计提单个固定资产月折旧"""
    with unit_of_work(db):
        return dispatch(DepreciateFixedAsset(
            account_id=account_id,
            operator=operator,
            asset_id=asset_id,
            period=period,
        ), db)


@router.post("/batch-depreciate")
def batch_depreciate_fixed_assets(
    period: str = Query(..., description="计提期间 YYYY-MM"),
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator),
    db: Session = Depends(get_db),
):
    """批量计提所有在用固定资产折旧"""
    with unit_of_work(db):
        return dispatch(BatchDepreciateFixedAssets(
            account_id=account_id,
            operator=operator,
            period=period,
        ), db)


@router.post("/{asset_id}/dispose")
def dispose_fixed_asset(
    asset_id: int,
    disposal_price: Decimal = Query(Decimal("0"), description="处置价格"),
    disposal_date: str = Query(..., description="处置业务日期 YYYY-MM-DD（必填）"),
    bank_account_id: Optional[int] = Query(None, description="收款银行账户ID（处置价格>0时推荐提供，同步银行流水和余额）"),
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator),
    db: Session = Depends(get_db),
):
    """处置（报废/出售）固定资产"""
    with unit_of_work(db):
        return dispatch(DisposeFixedAsset(
            account_id=account_id,
            operator=operator,
            asset_id=asset_id,
            disposal_price=disposal_price,
            disposal_date=disposal_date,
            bank_account_id=bank_account_id,
        ), db)


@router.put("/{asset_id}/with-invoice")
def update_asset_with_invoice(
    asset_id: int,
    data: FixedAssetWithInvoiceUpdate,
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator),
    db: Session = Depends(get_db),
):
    """更新固定资产（联动发票）"""
    from commands.orders import UpdateAssetWithInvoice

    with unit_of_work(db):
        cmd = UpdateAssetWithInvoice(
            account_id=account_id,
            operator=operator,
            asset_id=asset_id,
            original_value=data.original_value,
            tax_amount=data.tax_amount,
            name=data.name,
            category=data.category,
            salvage_rate=data.salvage_rate,
            useful_life=data.useful_life,
            depreciation_method=data.depreciation_method,
            start_date=data.start_date,
            status=data.status,
        )
        result = dispatch_safe(cmd, db, "更新固定资产失败，请检查输入数据")

    asset = result["asset"]
    invoice = result[EntityType.INVOICE.value]
    db.refresh(asset)
    if invoice:
        db.refresh(invoice)

    return {
        "message": "固定资产更新成功",
        "asset": _to_out(asset).model_dump(),
        EntityType.INVOICE.value: {
            "id": invoice.id,
            "invoice_no": invoice.invoice_no,
            "amount_without_tax": float(invoice.amount_without_tax_l1),
            "tax_amount": float(invoice.tax_amount_l1),
            "amount_with_tax": float(invoice.amount_with_tax_l1),
        } if invoice else None
    }
