"""当前库存按产品汇总：阻止不同存货科目混入同一产品。"""
from sqlalchemy import func
from models import PurchaseOrder, PurchaseItem, Inventory
from errors import BusinessError, ErrorCode


def require_inventory_classification(db, account_id, product_ids, intended_code):
    previous = db.query(PurchaseOrder).join(PurchaseItem).filter(
        PurchaseOrder.account_id == account_id, PurchaseOrder.status != 'cancelled',
        PurchaseItem.product_id.in_(product_ids),
        func.coalesce(PurchaseOrder.inventory_account_code_l3, '1405') != intended_code).first()
    if previous:
        raise BusinessError(code=ErrorCode.INTAKE_CLASSIFICATION_CONFLICT)
    if intended_code == '1403':
        for product_id in product_ids:
            inventory = db.query(Inventory).filter_by(account_id=account_id, product_id=product_id).first()
            known_materials = db.query(PurchaseOrder).join(PurchaseItem).filter(
                PurchaseOrder.account_id == account_id, PurchaseItem.product_id == product_id,
                PurchaseOrder.inventory_account_code_l3 == '1403').first()
            if inventory and inventory.quantity_l4 > 0 and not known_materials:
                raise BusinessError(code=ErrorCode.INTAKE_CLASSIFICATION_CONFLICT)
