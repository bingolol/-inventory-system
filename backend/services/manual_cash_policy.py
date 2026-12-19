"""Central fail-closed policy for paused manual-cash mutations."""
from errors import BusinessError, ErrorCode


def require_manual_cash_writes_enabled():
    """手工现金写入（新建、编辑、删除、冲红）未开放时拒绝；口径只在这一个函数里定义。

    调用点分两类，增删要同步更新 tests/unit/test_manual_cash_gate_layout.py 的冻结清单：
    - 入口闸：每个停用的写命令在命令处理器第一行调用（HTTP 与 MCP 共用），一个入口只放一处；
      MCP 工具层只有「预演也要停」的入口才另调一次，因为预演不走命令处理器。
    - 通用兜底：冲红凭证的原凭证含库存现金分录（finance_integration.reverse_journal）、
      任何凭证的分录碰库存现金（engine_journal.JournalEngine.post）。
    中间层不按「来源类型是现金流」单独设闸。
    """
    details = "手工现金新建、编辑、删除和冲红未开放，本次未记账，不自动改到银行。"
    raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                        data={"details": details},
                        ai_instruction="STOP_RETRYING. 不要改参数或改记银行；只可查历史。")
