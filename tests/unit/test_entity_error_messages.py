"""实体错误消息完整性（T4，issue #5）

get_or_404 映射表每个模型构造的错误消息不得残留未解析的 {占位符}；
Supplier 不得误用客户码（显示「客户不存在」）。
"""
import sys
from pathlib import Path

_BACKEND = Path(__file__).resolve().parents[2] / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from errors import BusinessError, ErrorCode
from utils import ENTITY_ERROR_CODES


def test_all_entity_error_messages_resolve_placeholders():
    """每个映射按 get_or_404 的方式构造错误，消息不得含 { }"""
    for model_name, spec in ENTITY_ERROR_CODES.items():
        code, preset, id_key = spec
        data = {**preset, id_key: 42}
        msg = BusinessError(code=code, data=data).message
        assert "{" not in msg and "}" not in msg, (
            f"{model_name} 消息残留占位符: {msg}"
        )


def test_supplier_uses_supplier_semantics():
    """供应商不存在必须显示「供应商不存在」，不得误用客户码"""
    code, preset, id_key = ENTITY_ERROR_CODES["Supplier"]
    assert code is ErrorCode.ORDER_NOT_FOUND
    msg = BusinessError(code=code, data={**preset, id_key: 42}).message
    assert "供应商不存在" in msg
    assert "客户" not in msg


def test_unknown_model_fallback_resolves():
    """未登记模型的兜底也不得泄漏占位符"""
    msg = BusinessError(code=ErrorCode.ORDER_NOT_FOUND,
                        data={"order_type": "未知实体", "order_id": 42}).message
    assert "{" not in msg
