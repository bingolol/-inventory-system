"""命令和总账共同使用的工作区身份与实际影响错误。"""
from dataclasses import dataclass

from errors import BusinessError, ErrorCode


class ImpactContractError(BusinessError):
    """Actual-effect contract is inconsistent; never authorize a write on it."""

    def __init__(self, reason: str, details: str):
        super().__init__(code=ErrorCode.RULE_VIOLATION, data={
            "details": f"业务实际影响契约未通过：{details}，请核对原次及已授权操作，不会按不明范围入账。",
            "stage": "impact_contract",
            "contract_reason": reason,
        })


@dataclass(frozen=True)
class WorkspaceScope:
    """Real authenticated workspace administrator, not a fake ledger zero/first account."""
    workspace_id: str
    instance_id: str
    restore_epoch: str
    authenticated_user_id: str
    session_uid: str
    role: str

    def __post_init__(self):
        if not all((self.workspace_id, self.instance_id, self.restore_epoch,
                    self.authenticated_user_id, self.session_uid)) or self.role != "admin":
            raise ImpactContractError("missing authenticated workspace administrator", "未核实实际工作区管理员身份")
