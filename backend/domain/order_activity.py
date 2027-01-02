"""Order activity requires a known, original order status."""
from enums import ORDER_STATUS_VALUES, OrderStatus


def order_activity(status: str | None) -> bool | None:
    """True: completed; False: known inactive; None: unverified history."""
    if status not in ORDER_STATUS_VALUES:
        return None
    return status == OrderStatus.COMPLETED
