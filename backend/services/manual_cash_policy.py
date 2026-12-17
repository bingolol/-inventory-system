"""Central fail-closed policy for paused manual-cash mutations."""
from errors import BusinessError, ErrorCode


def require_manual_cash_writes_enabled():
    message = "手工现金新建、编辑、删除和冲红未开放，本次未记账，不自动改到银行。"
    raise BusinessError(code=ErrorCode.VALIDATION_ERROR, message=message,
                        data={"details": message},
                        ai_instruction="STOP_RETRYING. 不要改参数或改记银行；只可查历史。")
