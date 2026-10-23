"""按当前账本查询产品采购分类和库存数量，不作业务准入判断。"""
from models import PurchaseOrder, PurchaseItem, Inventory


def inventory_classification_state(db, account_id, product_ids):
    rows = db.query(PurchaseItem.product_id, PurchaseOrder.inventory_account_code_l3).join(PurchaseOrder).filter(
        PurchaseOrder.account_id == account_id, PurchaseOrder.status != 'cancelled',
        PurchaseItem.product_id.in_(product_ids)).all()
    codes = {product_id: [] for product_id in product_ids}
    for product_id, code in rows:
        codes[product_id].append(code)
    quantities = {row.product_id: row.quantity_l4 for row in db.query(Inventory).filter(
        Inventory.account_id == account_id, Inventory.product_id.in_(product_ids))}
    return codes, quantities
