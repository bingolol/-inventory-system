"""无形资产 CRUD"""

from datetime import datetime
from sqlalchemy.orm import Session

import models, schemas
from ..base import log_op, require_explicit_operator
from services.asset_category import ensure_intangible_asset_category_change
from utils import get_or_404
from lineage import writes
from models import IntangibleAsset

# 原值是摊销基数真相源，启用日期定摊销起始期间
@writes(IntangibleAsset.original_value_l1)
@writes(IntangibleAsset.start_date_l1)
@writes(IntangibleAsset.useful_life_l3)
def create_intangible_asset(db: Session, account_id: int, data: schemas.IntangibleAssetCreate, *, operator: str):
    """创建无形资产"""
    require_explicit_operator(operator)
    asset = models.IntangibleAsset(
        account_id=account_id,
        asset_code=data.asset_code,
        name=data.name,
        category=data.category,
        original_value_l1=data.original_value,
        useful_life_l3=data.useful_life,
        start_date_l1=datetime.strptime(data.start_date, "%Y-%m-%d").date(),
        accumulated_amortization_l4=data.accumulated_amortization,
        status=data.status
    )
    db.add(asset)
    db.flush()
    log_op(db, account_id, "create", "intangible_asset", asset.id, f"创建无形资产: {data.name}", operator=operator)
    return asset
    return asset


def get_intangible_asset(db: Session, account_id: int, asset_id: int):
    return get_or_404(db, models.IntangibleAsset, asset_id, account_id)


def list_intangible_assets(db: Session, account_id: int, status: str = None):
    query = db.query(models.IntangibleAsset).filter(models.IntangibleAsset.account_id == account_id)
    if status:
        query = query.filter(models.IntangibleAsset.status == status)
    return query.order_by(models.IntangibleAsset.created_at.desc()).all()


def update_intangible_asset(db: Session, account_id: int, asset_id: int, data: schemas.IntangibleAssetUpdate, *, operator: str):
    require_explicit_operator(operator)
    asset = get_intangible_asset(db, account_id, asset_id)
    if not asset:
        return None
    changes = data.model_dump(exclude_unset=True)
    if "category" in changes:
        ensure_intangible_asset_category_change(stored_category=asset.category,
                                                incoming_category=changes["category"])
    for key, value in changes.items():
        if key == "start_date" and value:
            value = datetime.strptime(value, "%Y-%m-%d").date()
        setattr(asset, key, value)
    db.flush()
    log_op(db, account_id, "update", "intangible_asset", asset_id, f"更新无形资产: {asset.name}", operator=operator)
    return asset


def delete_intangible_asset(db: Session, account_id: int, asset_id: int, *, operator: str):
    require_explicit_operator(operator)
    asset = get_intangible_asset(db, account_id, asset_id)
    if not asset:
        return False
    log_op(db, account_id, "delete", "intangible_asset", asset_id, f"删除无形资产: {asset.name}", operator=operator)
    db.delete(asset)
    db.flush()
    return True
