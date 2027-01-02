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


@dataclass(frozen=True)
class LedgerScope:
    """Adapter DTO; T1 supplies authenticated facts. This is not an authorizer."""

    account_id: int
    ledger_uid: str
    workspace_id: str
    instance_id: str
    restore_epoch: str
    authenticated_user_id: str
    session_uid: str
    gl_ledger_id: int | None = None
    lifecycle_revision: int | None = None
    session_kind: str | None = None
    membership_generation: str | None = None
    parent_session_uid: str | None = None

    def __post_init__(self):
        if type(self.account_id) is not int or self.account_id <= 0:
            raise ImpactContractError("invalid account scope", "实际账套标识无效")
        if self.session_kind not in ("browser", "mcp_device") or not self.membership_generation:
            raise ImpactContractError("missing real session kind or membership generation", "缺少真实会话类型或成员授权代际")
        if self.session_kind == "mcp_device" and not self.parent_session_uid:
            raise ImpactContractError("device must have its real parent authority", "外部助手缺少真实上级授权会话")
        if type(self.lifecycle_revision) is not int or self.lifecycle_revision <= 0:
            raise ImpactContractError("missing verified ledger lifecycle revision", "账套实际状态版本未核实")
        if self.gl_ledger_id is not None and (type(self.gl_ledger_id) is not int or self.gl_ledger_id <= 0):
            raise ImpactContractError("invalid GL owner identity", "总账所属标识无效")
        if any(
            not item
            for item in (
                self.ledger_uid,
                self.workspace_id,
                self.instance_id,
                self.restore_epoch,
                self.authenticated_user_id,
                self.session_uid,
            )
        ):
            raise ImpactContractError("missing authenticated scope", "实际工作区、实例、恢复代、账号或会话身份缺失")
