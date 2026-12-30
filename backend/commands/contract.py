"""写命令契约——每张写命令的「声明单」，与按固定顺序检查它的门卫。

门卫（`commands.base.dispatch`）的顺序是固定的：

**查声明 → 开事务 → 重试判定 → 月结闸门 → 跑校验 → 执行业务 → 写审计 → 提交**

命令通过 `ClassVar contract` 交一张声明单，回答三个问题：

- `validation`：我有哪些校验？有序、命名、可定位失败环节。确实不需要校验时
  必须显式写 `validation_waiver` 说明理由——不能默认沉默。
- `idempotency`：我的幂等键是什么？键的字段路径或取值回调，与
  `replay_if_already_applied` 双向绑定：声明了键就必须实现钩子，实现了钩子就
  必须声明键。两边只有一边，注册即失败。
- `audit`：我成功要留什么审计？命令在生产现场组装内容并返回结构化记录，
  `dispatch` 用唯一 `log_op` sink 在同一事务里落库；审计抛错整体回滚。
  确实不迁移审计的必须显式写 `audit_waiver`。

不声明契约的存量命令登记在 `contract_baseline.LEGACY_COMMANDS`，只能减少：
新命令不声明在注册期就失败，不存在「忘写就静默放行」的第三态。
"""
from dataclasses import dataclass, fields, is_dataclass
from typing import Any, Callable, Iterable, Optional, Tuple, Union

from .confirmation import ConfirmationDecl
from .impact_contract import ImpactDecl

Validator = Callable[[Any, Any], None]
"""校验回调签名：(cmd, db) -> None；不通过时抛 BusinessError。"""

AuditCallback = Callable[[Any, Any, Any], Iterable["AuditRecord"]]
"""审计回调签名：(cmd, db, result) -> 0…n 条 AuditRecord；文案在命令现场组装。"""

KeyResolver = Callable[[Any, Any], Any]
"""幂等键取值回调签名：(cmd, db) -> 键。"""


@dataclass(frozen=True)
class ValidationCheck:
    """一条有序校验。

    `name` 是失败环节的定位名（测试与排查都靠它指认「卡在哪一步」），不能为空；
    `run` 是 (cmd, db) 回调，拒绝时抛 BusinessError——门卫不解释业务口径。
    """

    name: str
    run: Validator

    def __post_init__(self):
        if not isinstance(self.name, str) or not self.name.strip():
            raise RuntimeError("ValidationCheck 必须有非空名字：失败时要能指出卡在哪一步")
        if not callable(self.run):
            raise RuntimeError(f"ValidationCheck {self.name!r} 的校验回调不可调用")


@dataclass(frozen=True)
class IdempotencyDecl:
    """幂等键声明。

    `key` 是点号路径（如 "data.idempotency_key"、"expense.request_id"）或
    (cmd, db) -> 键的取值回调（键由多个字段派生时用回调）。`source` 写明键从
    哪个字段或哪条规则派生，写给人看——它是「这个键凭什么唯一」的唯一说明。
    """

    key: Union[str, KeyResolver]
    source: str

    def __post_init__(self):
        if isinstance(self.key, str):
            if not self.key.strip():
                raise RuntimeError("幂等键路径不能为空：空键等于没有幂等")
            if any(not part.strip() for part in self.key.split(".")):
                raise RuntimeError(f"幂等键路径有空段：{self.key!r}")
        elif not callable(self.key):
            raise RuntimeError("幂等键声明必须是点号路径或 (cmd, db) 取值回调")
        if not isinstance(self.source, str) or not self.source.strip():
            raise RuntimeError("幂等键必须写明派生来源：说不清键从哪来就等于没有键")


@dataclass(frozen=True)
class AuditRecord:
    """一条待落库的审计记录：门卫负责写，命令负责说清写了什么。"""

    operation: str
    entity_type: str
    entity_id: int
    detail: str
    business_source: Optional[dict] = None

    def __post_init__(self):
        for name in ("operation", "entity_type", "detail"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise RuntimeError(f"审计记录的 {name} 不能为空：残缺日志查不回业务事实")
        if self.entity_id is None:
            raise RuntimeError(
                "审计记录必须带实体标识：没有标识的日志查不回任何一张单")


@dataclass(frozen=True)
class CommandContract:
    """一张写命令的声明单。"""

    validation: Tuple[ValidationCheck, ...] = ()
    validation_waiver: str = ""
    idempotency: Optional[IdempotencyDecl] = None
    audit: Optional[AuditCallback] = None
    replay_audit: Optional[AuditCallback] = None
    audit_waiver: str = ""
    # 不可逆操作声明：声明后，命令执行前必须有人在前端确认（闸在 dispatch）
    confirmation: Optional["ConfirmationDecl"] = None
    # Required actual effect declaration for the shared authenticated transaction.
    impact: Optional[ImpactDecl] = None

    def __post_init__(self):
        if self.impact is not None and not isinstance(self.impact, ImpactDecl):
            raise RuntimeError("impact 必须是 ImpactDecl")
        if not self.validation and not self.validation_waiver.strip():
            raise RuntimeError(
                "契约必须声明校验步骤，或写明无需校验的理由——不能默认沉默")
        names = [check.name for check in self.validation]
        if len(set(names)) != len(names):
            raise RuntimeError(f"校验步骤重名：{names}；名字要能唯一定位失败环节")
        if self.audit is not None and self.audit_waiver.strip():
            raise RuntimeError("声明了 audit 又写豁免理由，语义自相矛盾")
        if self.audit is None and not self.audit_waiver.strip():
            raise RuntimeError(
                "契约必须声明审计回调，或写明本批不迁移审计的理由——"
                "否则「漏写日志」又变回合法运行路径")
        if self.audit is not None and not callable(self.audit):
            raise RuntimeError("审计声明必须是 (cmd, db, result) 回调")
        if self.replay_audit is not None and (not callable(self.replay_audit) or self.idempotency is None):
            raise RuntimeError("重放审计必须有明确幂等契约和回调")


def declared_contract(cmd_type: type) -> Optional[CommandContract]:
    """命令声明的契约；未声明返回 None（仅存量清单内允许）。"""
    contract = getattr(cmd_type, "contract", None)
    if contract is None:
        return None
    if not isinstance(contract, CommandContract):
        raise RuntimeError(
            f"{cmd_type.__name__}.contract 必须是 CommandContract，收到 {type(contract).__name__}")
    return contract


def overrides_replay_hook(cmd_type: type) -> bool:
    """命令是否自己实现了重放钩子（在类自身命名空间里查，避免与基类比较形成循环导入）。"""
    return "replay_if_already_applied" in cmd_type.__dict__


def _check_key_path(cmd_type: type, key: str) -> None:
    """键路径第一段必须是命令字段：声明写错字段名要当场失败，而不是永远取不到键。"""
    head = key.split(".")[0]
    if not is_dataclass(cmd_type):
        return
    if head not in {field.name for field in fields(cmd_type)}:
        raise RuntimeError(
            f"{cmd_type.__name__} 的幂等键路径 {key!r} 首段 {head!r} 不是命令字段")


def assert_declared(cmd_type: type) -> Optional[CommandContract]:
    """注册期与派发期共用的声明检查。

    返回契约（可能为 None，表示存量未迁移）；声明缺失、声明与实现不一致、
    或存量清单外的新命令没交声明单，一律抛 RuntimeError——编程错误不留给运行时。
    """
    from .contract_baseline import (
        AUDIT_IN_HANDLER, LEGACY_COMMANDS, VALIDATION_IN_HANDLER,
    )

    contract = declared_contract(cmd_type)
    has_hook = overrides_replay_hook(cmd_type)
    name = cmd_type.__name__

    if contract is None:
        if name not in LEGACY_COMMANDS:
            raise RuntimeError(
                f"{name} 未声明写命令契约：新命令必须交声明单——"
                "validation（或无需校验的理由）、idempotency（键 + 重放钩子）、"
                "audit（或本批不迁移审计的理由）")
        if has_hook:
            raise RuntimeError(
                f"{name} 实现了 replay_if_already_applied 却没声明幂等键："
                "键与钩子必须成对，否则「什么时候会重放」无处可查")
        return None

    if contract.validation_waiver.strip() and name not in VALIDATION_IN_HANDLER:
        raise RuntimeError(
            f"{name} 用 validation_waiver 跳过了有序校验声明，但它不在 "
            "contract_baseline.VALIDATION_IN_HANDLER 里：豁免是迁移期的存量台账，"
            "只能给已登记的命令用，新命令必须把校验提成具名步骤")
    if contract.audit_waiver.strip() and name not in AUDIT_IN_HANDLER:
        raise RuntimeError(
            f"{name} 用 audit_waiver 跳过了审计声明，但它不在 "
            "contract_baseline.AUDIT_IN_HANDLER 里：审计豁免是迁移期台账，"
            "新命令必须提供 audit 回调——「漏写日志」不能重新变成合法运行路径")

    if contract.idempotency is not None and not has_hook:
        raise RuntimeError(
            f"{name} 声明了幂等键却没有实现 replay_if_already_applied："
            "声明键等于承诺同键重试返回首次结果，钩子是兑现承诺的唯一位置")
    if contract.idempotency is None and has_hook:
        raise RuntimeError(
            f"{name} 实现了 replay_if_already_applied 却没声明幂等键："
            "钩子在按什么键重放，必须写进声明单")
    if contract.idempotency is not None and isinstance(contract.idempotency.key, str):
        _check_key_path(cmd_type, contract.idempotency.key)
    return contract


def write_audit(cmd: Any, db: Any, contract: Optional[CommandContract], result: Any, *, replay=False) -> int:
    """把命令现场组装的审计记录写进唯一 log_op sink；返回落库条数。

    审计与业务在同一事务：这里抛错会让整笔写入回滚，不允许「业务成功、日志丢了」。
    """
    callback = None if contract is None else contract.replay_audit if replay else contract.audit
    if callback is None:
        return 0
    records = list(callback(cmd, db, result) or ())
    if not records:
        return 0
    from crud.base import log_op
    from errors import BusinessError, ErrorCode

    if not (getattr(cmd, "operator", "") or "").strip():
        # 操作人由命令一路带上来；缺值就拒，不兜底成 'user'（#243）
        raise BusinessError(code=ErrorCode.OPERATOR_NOT_IDENTIFIED)
    for record in records:
        if not isinstance(record, AuditRecord):
            raise RuntimeError(
                f"{type(cmd).__name__} 的审计回调必须返回 AuditRecord，"
                f"收到 {type(record).__name__}")
        account_id = cmd.account_id
        # Bootstrap account audit belongs to the actual created row; there is
        # no existing ledger reference before a workspace administrator creates it.
        from commands.account_commands import CreateAccount
        if type(cmd) is CreateAccount:
            from ledger_authority import require_authorized_workspace
            from models import Account
            require_authorized_workspace(db, write=True, admin_only=True)
            account_id = result.id
            if db.get(Account, account_id) is None or record.entity_type != "account" or record.entity_id != account_id:
                raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR, data={"details": "建账审计必须绑定实际新账套"})
        log_op(db, account_id, record.operation, record.entity_type,
               record.entity_id, record.detail, operator=cmd.operator,
               business_source=record.business_source)
    return len(records)
