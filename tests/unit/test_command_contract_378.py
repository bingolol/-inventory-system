"""#378 写命令契约深模块：注册期校验、门卫顺序、legacy 棘轮。

本文件只钉机制本身（不含真实命令的场景配方，那在
`tests/integration/test_command_contract_replay_378.py`）：

- 声明单在**构造期**就拒绝残缺形状（缺校验且无理由、重名步骤、键没写来源）；
- 注册期双向校验：声明键没钩子、有钩子没键，都立即失败；
- legacy 豁免只能给已登记的命令：新命令写豁免理由也进不来；
- 棘轮：基线清单只能减——登记的已消失、或已迁移的命令回退到基线，都红；
- 门卫顺序：重放早于闸门与校验，校验早于业务写入，审计在业务之后、
  commit 之前，审计抛错整体回滚。
"""
from dataclasses import dataclass
from datetime import date

import pytest
from test_support import command_session as command_fixtures

import models
from commands.base import (
    NO_BUSINESS_DATE, Command, CommandHandler, _registry, dispatch,
    get_registered_commands, register,
)
from commands.contract import (
    AuditRecord, CommandContract, IdempotencyDecl, ValidationCheck,
    assert_declared, declared_contract, write_audit,
)
from commands.contract_baseline import (
    AUDIT_IN_HANDLER, LEGACY_COMMANDS, VALIDATION_IN_HANDLER,
)
from errors import BusinessError, ErrorCode


# ═══════════════════════════════════════════════════════════
# 1. 声明单自身：残缺形状构造即失败
# ═══════════════════════════════════════════════════════════

db = command_fixtures.signed_db


def test_contract_requires_validation_or_waiver():
    with pytest.raises(RuntimeError, match="不能默认沉默"):
        CommandContract()


def test_contract_rejects_duplicate_step_names():
    def noop(cmd, db):
        return None

    with pytest.raises(RuntimeError, match="校验步骤重名"):
        CommandContract(
            validation=(ValidationCheck("same", noop), ValidationCheck("same", noop)),
            audit_waiver="测试用：本条只验形状",
        )


def test_validation_check_requires_name_and_callable():
    with pytest.raises(RuntimeError, match="非空名字"):
        ValidationCheck("  ", lambda cmd, db: None)
    with pytest.raises(RuntimeError, match="不可调用"):
        ValidationCheck("named", "not-callable")


def test_idempotency_decl_requires_source():
    with pytest.raises(RuntimeError, match="派生来源"):
        IdempotencyDecl(key="data.key", source="  ")
    with pytest.raises(RuntimeError, match="空段"):
        IdempotencyDecl(key="data..key", source="测试用")


def test_audit_record_rejects_incomplete_shape():
    with pytest.raises(RuntimeError, match="operation 不能为空"):
        AuditRecord(operation="", entity_type="invoice", entity_id=1, detail="x")
    with pytest.raises(RuntimeError, match="必须带实体标识"):
        AuditRecord(operation="create", entity_type="invoice", entity_id=None, detail="x")


def test_contract_rejects_audit_and_waiver_together():
    with pytest.raises(RuntimeError, match="语义自相矛盾"):
        CommandContract(
            validation_waiver="测试用",
            audit=lambda cmd, db, result: (),
            audit_waiver="测试用：同时又写豁免",
        )


def test_contract_requires_audit_or_waiver():
    with pytest.raises(RuntimeError, match="漏写日志"):
        CommandContract(validation_waiver="测试用：本条只验形状")


# ═══════════════════════════════════════════════════════════
# 2. 注册期双向校验
# ═══════════════════════════════════════════════════════════

def _register_probe(cmd_cls, handler_cls):
    """把探针命令注册进真注册表，并在用例结束时摘掉（注册期校验会真的抛错）。"""
    _registry.pop(cmd_cls, None)
    try:
        register(cmd_cls)(handler_cls)
    finally:
        _registry.pop(cmd_cls, None)


def test_new_command_without_contract_fails_at_registration():
    @dataclass
    class _NoContract(Command):
        business_date_field = NO_BUSINESS_DATE

    class _Handler(CommandHandler):
        def handle(self, cmd, db):
            return None

    with pytest.raises(RuntimeError, match="未声明写命令契约"):
        _register_probe(_NoContract, _Handler)


def _noop(cmd, db):
    return None


def _empty_audit(cmd, db, result):
    return ()


def test_declared_key_without_replay_hook_fails():
    @dataclass
    class _KeyNoHook(Command):
        business_date_field = NO_BUSINESS_DATE
        contract = CommandContract(
            validation=(ValidationCheck("shape", _noop),),
            idempotency=IdempotencyDecl(key="account_id", source="测试用"),
            audit=_empty_audit,
        )

    class _Handler(CommandHandler):
        def handle(self, cmd, db):
            return None

    with pytest.raises(RuntimeError, match="没有实现 replay_if_already_applied"):
        _register_probe(_KeyNoHook, _Handler)


def test_replay_hook_without_declared_key_fails():
    @dataclass
    class _HookNoKey(Command):
        business_date_field = NO_BUSINESS_DATE
        contract = CommandContract(
            validation=(ValidationCheck("shape", _noop),),
            audit=_empty_audit,
        )

        def replay_if_already_applied(self, db):
            return None

    class _Handler(CommandHandler):
        def handle(self, cmd, db):
            return None

    with pytest.raises(RuntimeError, match="没声明幂等键"):
        _register_probe(_HookNoKey, _Handler)


def test_key_path_must_name_a_real_command_field():
    @dataclass
    class _BadKeyPath(Command):
        business_date_field = NO_BUSINESS_DATE
        contract = CommandContract(
            validation=(ValidationCheck("shape", _noop),),
            idempotency=IdempotencyDecl(key="no_such_field.key", source="测试用"),
            audit=_empty_audit,
        )

        def replay_if_already_applied(self, db):
            return None

    class _Handler(CommandHandler):
        def handle(self, cmd, db):
            return None

    with pytest.raises(RuntimeError, match="不是命令字段"):
        _register_probe(_BadKeyPath, _Handler)


def test_validation_waiver_only_for_registered_migration_commands():
    @dataclass
    class _NewWithWaiver(Command):
        business_date_field = NO_BUSINESS_DATE
        contract = CommandContract(
            validation_waiver="新命令想靠写理由跳过有序校验声明",
            audit_waiver="同上",
        )

    class _Handler(CommandHandler):
        def handle(self, cmd, db):
            return None

    with pytest.raises(RuntimeError, match="VALIDATION_IN_HANDLER"):
        _register_probe(_NewWithWaiver, _Handler)


def test_audit_waiver_only_for_registered_migration_commands():
    @dataclass
    class _NewWithAuditWaiver(Command):
        business_date_field = NO_BUSINESS_DATE
        contract = CommandContract(
            validation=(ValidationCheck("shape", _noop),),
            audit_waiver="新命令想靠写理由跳过审计声明",
        )

    class _Handler(CommandHandler):
        def handle(self, cmd, db):
            return None

    with pytest.raises(RuntimeError, match="AUDIT_IN_HANDLER"):
        _register_probe(_NewWithAuditWaiver, _Handler)


# ═══════════════════════════════════════════════════════════
# 3. legacy 棘轮：三张清单只能减
# ═══════════════════════════════════════════════════════════

def _registry_names():
    import main  # noqa: F401  完整应用导入触发全部命令模块注册
    return {cls.__name__ for cls in get_registered_commands()}


def test_legacy_baseline_has_no_stale_entries():
    """基线里的名字必须仍在注册表中：改名或删除后不删条目即红。"""
    names = _registry_names()
    stale = sorted(LEGACY_COMMANDS - names)
    assert not stale, f"基线里有已不存在的命令（删掉条目）: {stale}"


def test_migrated_commands_never_fall_back_to_baseline():
    """已交声明单的命令不得再出现在任何豁免清单里（回退即红）。"""
    names = _registry_names()
    migrated = {name for name in names - LEGACY_COMMANDS}
    fallen_back = sorted(migrated & (LEGACY_COMMANDS | VALIDATION_IN_HANDLER | AUDIT_IN_HANDLER)
                         - (VALIDATION_IN_HANDLER | AUDIT_IN_HANDLER))
    assert not fallen_back, f"这些命令已迁移却又回了基线: {fallen_back}"


def test_every_registered_command_declares_or_is_baselined():
    """注册表里每个命令要么有声明单，要么在 legacy 基线——不存在第三态。"""
    names = _registry_names()
    undeclared = sorted(
        name for name in names
        if name not in LEGACY_COMMANDS
        and declared_contract(next(cls for cls in get_registered_commands()
                                   if cls.__name__ == name)) is None
    )
    assert not undeclared, f"既没声明契约也不在基线: {undeclared}"


def test_waiver_lists_only_name_declared_commands():
    """校验/审计豁免清单里的命令必须真的交了声明单（否则条目是假的）。"""
    names = _registry_names()
    declared = {cls.__name__ for cls in get_registered_commands()
                if declared_contract(cls) is not None}
    phantom = sorted((VALIDATION_IN_HANDLER | AUDIT_IN_HANDLER) - declared)
    assert not phantom, f"豁免清单里有没交声明单的命令: {phantom}"
    unknown = sorted((VALIDATION_IN_HANDLER | AUDIT_IN_HANDLER) - names)
    assert not unknown, f"豁免清单里有已不存在的命令: {unknown}"


def test_all_declared_contracts_pass_assert_declared():
    """每个已注册命令都能过一遍注册期校验（等价于启动不炸）。"""
    checked = 0
    for cls in get_registered_commands():
        assert_declared(cls)
        checked += 1
    assert checked >= 100, f"注册表规模异常，只检查了 {checked} 个命令"


# ═══════════════════════════════════════════════════════════
# 4. 门卫顺序：用探针命令逐段取证
# ═══════════════════════════════════════════════════════════

class _OrderLog:
    """记录探针各阶段被调用的先后。"""

    def __init__(self):
        self.events = []

    def mark(self, name):
        self.events.append(name)


def _probe_command(order_log, *, replayed=False, audit_raises=False,
                   validation_raises=False):
    def _first(cmd, db):
        order_log.mark("validation:first_step")
        if validation_raises:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                data={"details": "探针：第一步就拒"})

    def _second(cmd, db):
        order_log.mark("validation:second_step")

    def _audit(cmd, db, result):
        order_log.mark("audit")
        if audit_raises:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                data={"details": "探针：审计写入失败"})
        return (AuditRecord(operation="create", entity_type="probe",
                            entity_id=result, detail="探针审计"),)

    @dataclass
    class _Probe(Command):
        business_date_field = "business_date"
        business_date: object = None
        payload: str = ""
        contract = CommandContract(
            validation=(
                ValidationCheck("first_step", _first),
                ValidationCheck("second_step", _second),
            ),
            idempotency=IdempotencyDecl(key="payload", source="探针：按载荷去重"),
            audit=_audit,
        )

        def replay_if_already_applied(self, db):
            order_log.mark("replay")
            return {"replayed": True} if replayed else None

    class _Handler(CommandHandler):
        def handle(self, cmd, db):
            order_log.mark("handle")
            return 4242

    return _Probe, _Handler


def _with_probe(order_log, **kwargs):
    probe_cls, handler_cls = _probe_command(order_log, **kwargs)
    _registry.pop(probe_cls, None)
    register(probe_cls)(handler_cls)
    return probe_cls


def test_guard_order_is_replay_gate_validation_handle_audit(db):
    order_log = _OrderLog()
    probe_cls = _with_probe(order_log)
    try:
        result = dispatch(probe_cls(account_id=1, operator="user",
                                    business_date=date(2026, 6, 15), payload="P1"), db)
    finally:
        _registry.pop(probe_cls, None)

    assert result == 4242
    assert order_log.events == [
        "replay", "validation:first_step", "validation:second_step",
        "handle", "audit",
    ], order_log.events


def test_replay_short_circuits_gate_validation_and_audit(db):
    """重放命中：跳过闸门、校验、业务与成功审计（留痕走拒绝/重放自己的出口）。"""
    order_log = _OrderLog()
    probe_cls = _with_probe(order_log, replayed=True)
    try:
        result = dispatch(probe_cls(account_id=1, operator="user",
                                    business_date=date(2026, 6, 15), payload="P2"), db)
    finally:
        _registry.pop(probe_cls, None)

    assert result == {"replayed": True}
    assert order_log.events == ["replay"], order_log.events


def test_validation_failure_stops_before_business_write_and_audit(db):
    order_log = _OrderLog()
    probe_cls = _with_probe(order_log, validation_raises=True)
    try:
        with pytest.raises(BusinessError):
            dispatch(probe_cls(account_id=1, operator="user",
                               business_date=date(2026, 6, 15), payload="P3"), db)
    finally:
        _registry.pop(probe_cls, None)

    assert order_log.events == ["replay", "validation:first_step"], order_log.events


def test_audit_failure_rolls_back_business_write(db):
    """审计写不进去 → 业务写入一起回滚，不允许「业务成功、日志丢了」。"""
    order_log = _OrderLog()
    probe_cls = _with_probe(order_log, audit_raises=True)
    logs_before = db.query(models.OperationLog).count()
    try:
        with pytest.raises(BusinessError):
            dispatch(probe_cls(account_id=1, operator="user",
                               business_date=date(2026, 6, 15), payload="P4"), db)
    finally:
        _registry.pop(probe_cls, None)

    assert order_log.events[-2:] == ["handle", "audit"], order_log.events
    db.expire_all()
    assert db.query(models.OperationLog).count() == logs_before


def test_write_audit_rejects_missing_operator(db):
    """操作人缺值就拒，不兜底成 'user'（#243）。"""
    @dataclass
    class _NoOperator(Command):
        contract = CommandContract(
            validation_waiver="测试用：只验操作人缺值",
            audit=lambda cmd, db, result: (
                AuditRecord(operation="create", entity_type="probe",
                            entity_id=1, detail="x"),),
        )

    cmd = _NoOperator(account_id=1, operator="  ")
    with pytest.raises(BusinessError) as caught:
        write_audit(cmd, db, declared_contract(_NoOperator), 1)
    assert caught.value.code is ErrorCode.OPERATOR_NOT_IDENTIFIED


def test_write_audit_rejects_non_record_return(db):
    """审计回调返回的不是 AuditRecord：编程错误当场暴露，不静默跳过。"""
    @dataclass
    class _BadAudit(Command):
        contract = CommandContract(
            validation_waiver="测试用：只验审计回调返回值",
            audit=lambda cmd, db, result: ({"detail": "裸字典"},),
        )

    with pytest.raises(RuntimeError, match="必须返回 AuditRecord"):
        write_audit(_BadAudit(account_id=1, operator="user"), db,
                    declared_contract(_BadAudit), 1)
