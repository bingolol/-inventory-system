"""按账套和订单类型读取原单，供命令与效果校验共用。"""
from crud.orders import get_purchase_order, get_sale_order
from errors import BusinessError, ErrorCode


def load_order(db, account_id, order_type, order_id):
    """按订单类型取单据；不存在时抛 ORDER_NOT_FOUND（比价 guard 共用）。"""
    if order_type == "sale":
        order, label = get_sale_order(db, account_id, order_id), "销售单"
    elif order_type == "purchase":
        order, label = get_purchase_order(db, account_id, order_id), "采购单"
    else:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details": f"未知订单类型: {order_type}"})
    if not order:
        raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND,
                            data={"order_type": label, "order_id": order_id})
    return order, label
