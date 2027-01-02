"""orders — 订单/发票命令包

公开接口：所有 Command 类在此导出，路由层统一从 commands.orders 导入。
内部模块前缀 _ 表示私有，不直接引用。
"""

# 导入各模块以触发 @register 装饰器
from . import _order  # noqa: F401
from . import _invoice  # noqa: F401
from . import _invoice_reversal  # noqa: F401
from . import _no_invoice  # noqa: F401
from . import _no_invoice_sale  # noqa: F401
from . import _event_handlers  # noqa: F401

# 参数化订单命令（通过 order_type 区分 sale/purchase）
from ._order import (
    validate_order_update,
    CreateOrder,
    CancelOrder,
    ReturnOrder,
    DeleteOrder,
    UpdateOrderItems,
    UpdateOrderFields,
    RestoreOrder,
    ConfirmSuspendedOrder,
)

# 无票采购 / 无票销售入口
from ._no_invoice import CreateNoInvoicePurchase, audit_rejected_no_invoice
from ._no_invoice_sale import CreateNoInvoiceSale, audit_rejected_no_invoice_sale

from ._sale import sale_edit_options
from ._lifecycle import can_edit_order

# 发票专有命令
from ._invoice import (
    CreateInvoice,
    UpdateInvoice,
    CertifyInvoice,
    CreateInvoiceWithFixedAsset,
    UpdateAssetWithInvoice,
)
from ._invoice_reversal import ReverseInvoice

__all__ = [
    # 参数化订单命令
    "CreateOrder",
    "CancelOrder",
    "ReturnOrder",
    "DeleteOrder",
    "UpdateOrderItems",
    "sale_edit_options",
    "can_edit_order",
    "validate_order_update",
    "UpdateOrderFields",
    "RestoreOrder",
    "ConfirmSuspendedOrder",
    # 无票采购 / 无票销售入口
    "CreateNoInvoicePurchase",
    "audit_rejected_no_invoice",
    "CreateNoInvoiceSale",
    "audit_rejected_no_invoice_sale",
    # 发票命令
    "CreateInvoice",
    "UpdateInvoice",
    "CertifyInvoice",
    "CreateInvoiceWithFixedAsset",
    "ReverseInvoice",
    "UpdateAssetWithInvoice",
]
