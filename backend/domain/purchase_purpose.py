"""采购用途与存货科目的唯一映射。

发票快捷入口、助手采购工具与收件业务事实共用本模块：
- materials（维修/生产材料）→ 1403 原材料
- resale（转售商品）→ 1405 库存商品
用途值集唯一出处是 enums.PurchasePurpose（经 /api/enums 下发，前端不抄）；
未填写按 resale 处理，保持旧入口的 1405 行为；其他值明确拒绝，不按商品名称猜测。
"""
from typing import Optional

from enums import PurchasePurpose
from errors import BusinessError, ErrorCode
from account_codes import INVENTORY_GOODS, RAW_MATERIALS

PURCHASE_PURPOSE_INVENTORY_ACCOUNT = {
    PurchasePurpose.MATERIALS: RAW_MATERIALS,
    PurchasePurpose.RESALE: INVENTORY_GOODS,
}


def resolve_inventory_account_code(purpose: Optional[str]) -> str:
    """把用户确认的采购用途映射为存货科目；未填写沿用 1405，未知用途拒绝。"""
    if purpose in (None, ""):
        return PURCHASE_PURPOSE_INVENTORY_ACCOUNT[PurchasePurpose.RESALE]
    code = PURCHASE_PURPOSE_INVENTORY_ACCOUNT.get(purpose)
    if code is None:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"不支持的采购用途 {purpose}，只能选 materials（材料）或 resale（商品）"},
        )
    return code
