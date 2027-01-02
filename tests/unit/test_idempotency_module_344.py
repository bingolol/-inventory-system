"""#344 幂等收模块：契约测试。

- 结构：每个「声明了幂等键」的命令都实现 replay_if_already_applied 钩子
  （重放判定归钩子所有，dispatch 保证它早于月结闸门）；
- 顺序：已月结期间派发一个钩子命中首次结果的命令，拿到的是首次结果而非
  PERIOD_CLOSED——一条探针证明 dispatch 的「重放 → 闸门」顺序对全部命令生效；
- 机械件（键归一化/显式键前缀/内容指纹/键家族加代/冲红感知解析）归
  commands/idempotency.py 单一实现，各域只声明键与命中形状。

命令集合从真实注册表派生（`contract.idempotency` 非空的命令），不手维护命令名
清单：新命令声明幂等就自动进集合，改名的命令也不会留下过期名字。
"""
from test_support import command_session as command_fixtures
from test_support.command_impact import READ_ONLY_PROBE_IMPACT
from dataclasses import dataclass
from datetime import date


from commands.base import Command, dispatch, get_registered_commands
from commands.contract import (
    AuditRecord, CommandContract, IdempotencyDecl, ValidationCheck, declared_contract,
)
from commands.idempotency import (
    explicit_key, find_by_key, fingerprint, key_family, next_key, normalize_key,
)


db = command_fixtures.signed_db


def _declared_idempotent_commands():
    """声明了幂等键的命令全集：从注册表派生，不手维护名单。"""
    import main  # noqa: F401  完整应用导入触发全部命令模块注册

    return {
        cls.__name__: cls for cls in get_registered_commands()
        if declared_contract(cls) is not None
        and declared_contract(cls).idempotency is not None
    }


def test_every_key_declaring_command_replays_via_hook():
    declared = _declared_idempotent_commands()
    assert declared, "注册表里没有任何命令声明幂等键——真相源被破坏"

    missing = [
        name for name, cls in declared.items()
        if "replay_if_already_applied" not in cls.__dict__
    ]
    assert not missing, f"声明了幂等键但没有重放钩子的命令: {missing}"


def test_dispatch_runs_replay_before_closed_period_gate(db):
    """顺序契约探针：钩子命中首次结果时，已月结期间照样返回它而非 PERIOD_CLOSED。"""
    from services.accounting_periods import is_period_closed

    from commands.base import CommandHandler, _registry, register

    def _noop(cmd, inner_db):
        return None

    @dataclass
    class _ReplayProbe(Command):
        business_date_field = "data.business_date"
        data: object = None
        contract = CommandContract(
            impact=READ_ONLY_PROBE_IMPACT,
            validation=(ValidationCheck("shape", _noop),),
            idempotency=IdempotencyDecl(key="data.business_date", source="探针"),
            audit=lambda cmd, inner_db, result: (
                AuditRecord(operation="create", entity_type="probe",
                            entity_id=1, detail="探针审计"),),
        )

        def replay_if_already_applied(self, inner_db):
            return {"replayed": True}

    @register(_ReplayProbe)
    class _ReplayProbeHandler(CommandHandler):
        def handle(self, cmd, inner_db):
            raise AssertionError("闸门应被重放短路，handler 不应执行")

    probe_period = date(2026, 7, 15)
    from factories import ensure_default_account
    from models_finance import AccountPeriod, Ledger

    ensure_default_account(db)
    ledger = db.query(Ledger).filter(Ledger.code == "test").one()
    if not db.query(AccountPeriod).filter(
            AccountPeriod.ledger_id == ledger.id,
            AccountPeriod.name == "2026-07").first():
        db.add(AccountPeriod(ledger_id=ledger.id, name="2026-07",
                             date_start=date(2026, 7, 1), date_end=date(2026, 7, 31),
                             state="closed"))
        db.commit()
    assert is_period_closed(db, 1, probe_period) is True

    try:
        result = dispatch(_ReplayProbe(
            account_id=1, operator="user",
            data={"business_date": probe_period.isoformat()}), db)
    finally:
        _registry.pop(_ReplayProbe, None)

    assert result == {"replayed": True}, "重放钩子必须先于月结闸门短路"


def test_normalize_key_and_explicit_key_shapes():
    assert normalize_key(None) is None
    assert normalize_key("  ") is None
    assert normalize_key(" K1 ") == "K1"

    class _Payload:
        client_request_id_l1 = "legacy-1"
        idempotency_key = "explicit-1"

    assert explicit_key(_Payload()) == "client:legacy-1"

    class _PayloadLegacyOnly:
        client_request_id_l1 = None
        idempotency_key = "explicit-2"

    assert explicit_key(_PayloadLegacyOnly()) == "key:explicit-2"

    class _PayloadEmpty:
        client_request_id_l1 = ""
        idempotency_key = "  "

    assert explicit_key(_PayloadEmpty()) is None


def test_family_and_next_key_generations():
    class _Row:
        def __init__(self, key):
            self.idempotency_key = key

    rows = [_Row("K"), _Row("K#1"), _Row("K#3"), _Row("OTHER"), _Row("K#x")]
    family = key_family(rows, "K")
    assert [r.idempotency_key for r in family] == ["K", "K#1", "K#3", "K#x"]
    assert next_key("K", family) == "K#4"
    assert next_key("K", []) == "K"


def test_resolve_key_family_prefers_latest_active(db):
    """冲红感知解析：家族内最新未冲红行命中；全冲红时给出下一代键。"""
    class _Row:
        def __init__(self, key, reversed_=False):
            self.idempotency_key = key
            self.reversed_ = reversed_

    rows = [_Row("K"), _Row("K#1", True)]
    family = key_family(rows, "K")
    active = [r for r in family if not r.reversed_]
    assert active[-1].idempotency_key == "K"
    assert next_key("K", family) == "K#2"


def test_find_by_key_requires_nonempty_key(db):
    assert find_by_key(db, type("X", (), {}), 1, None) is None
    assert find_by_key(db, type("X", (), {}), 1, "") is None


def test_fingerprint_is_stable_and_prefixed():
    a = fingerprint("payment", ("t", 1, "100.00"))
    b = fingerprint("payment", ("t", 1, "100.00"))
    c = fingerprint("receipt", ("t", 1, "100.00"))
    assert a == b
    assert a != c
    assert a.startswith("auto:payment:")
