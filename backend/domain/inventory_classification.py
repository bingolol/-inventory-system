"""产品库存共用一份数量缓存时，材料与转售商品不能未经重分类混用。"""
from errors import BusinessError, ErrorCode
from account_codes import INVENTORY_GOODS, RAW_MATERIALS


def require_inventory_classification(previous_codes, quantities, intended_code):
    for product_id, codes in previous_codes.items():
        # 既有未标分类的采购沿用原来的库存商品科目。
        known_codes = {code or INVENTORY_GOODS for code in codes}
        conflict = bool(known_codes - {intended_code})
        unidentified_stock = (intended_code == RAW_MATERIALS and quantities.get(product_id, 0) > 0
                              and RAW_MATERIALS not in known_codes)
        if conflict or unidentified_stock:
            raise BusinessError(code=ErrorCode.INTAKE_CLASSIFICATION_CONFLICT)
