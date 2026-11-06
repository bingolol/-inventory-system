"""#242 回归：has_invoice 的上游签名默认会把下游 _require_bool 的拒绝路径架空。

调用链：
    create_sale_order(has_invoice: bool)        ← 上游不许给业务默认值
        └→ create_order(has_invoice=has_invoice)  ← 无条件透传
            └→ _require_bool(kwargs, "has_invoice")  ← 缺值时在这里拒

上游填了 True，下游就永远收不到缺值——拒绝写成空防线。
"""
import inspect


def test_create_sale_order_has_no_has_invoice_default():
    """上游签名不许给 has_invoice 业务默认值——那会让下游拒绝永远打不中。"""
    from commands.orders._lifecycle import OrderLifecycle

    sig = inspect.signature(OrderLifecycle.create_sale_order)
    assert "has_invoice" in sig.parameters, "签名里没有 has_invoice 参数"
    param = sig.parameters["has_invoice"]
    assert param.default is inspect.Parameter.empty, (
        "create_sale_order 的 has_invoice 仍有默认值 "
        f"{param.default!r}——上游已把值填成 True，下游 _require_bool 的拒绝路径永远打不中；"
        "缺值必须能一路传到下游")


def test_intake_still_rejects_missing_has_invoice():
    """下游拒绝仍在：上游撤默认后，缺值必须真的被拒。"""
    from commands.orders._intake import _require_bool
    from errors import BusinessError, ErrorCode

    try:
        _require_bool({}, "has_invoice", "是否有发票")
    except BusinessError as exc:
        assert exc.code == ErrorCode.TRUTH_SOURCE_FIELD_MISSING, exc.code
    else:
        raise AssertionError("_require_bool 没拒绝缺值——下游防线也不在")


def test_explicit_false_still_accepted():
    """显式 False 必须能通过：缺值与显式 False 可区分。"""
    from commands.orders._intake import _require_bool

    assert _require_bool({"has_invoice": False}, "has_invoice", "是否有发票") is False
    assert _require_bool({"has_invoice": True}, "has_invoice", "是否有发票") is True