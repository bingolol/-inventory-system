"""不可变账本代际：数字 ID 只保留作关系键，代际由系统首次分配。"""

from contextlib import contextmanager
from contextvars import ContextVar
import re
from uuid import uuid4

from sqlalchemy import text

from errors import BusinessError, ErrorCode


LEDGER_UID_HEADER = "X-Ledger-UID"
_UID_PATTERN = re.compile(r"[0-9a-f]{32}")
_ledger_write_binding = ContextVar("ledger_write_binding", default=None)


def new_ledger_uid() -> str:
    return uuid4().hex


def valid_ledger_uid(uid) -> bool:
    return isinstance(uid, str) and _UID_PATTERN.fullmatch(uid) is not None


def read_ledger_uid(db, account_id: int) -> str | None:
    from models import Account

    return db.query(Account.ledger_uid).filter(Account.id == account_id).scalar()


def require_ledger_uid(db, account_id: int, supplied) -> None:
    if not valid_ledger_uid(supplied) or read_ledger_uid(db, account_id) != supplied:
        raise BusinessError(code=ErrorCode.LEDGER_IDENTITY_MISMATCH)


@contextmanager
def ledger_write_scope(binding):
    """绑定自治事务，不能由业务入参或当前新选择改写。"""
    token = _ledger_write_binding.set(binding)
    try:
        yield
    finally:
        _ledger_write_binding.reset(token)


def current_ledger_write_binding():
    return _ledger_write_binding.get()


def parse_account_id(value) -> int | None:
    if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 19:
        number = int(value)
        if 0 < number < 2**63:  # SQLite INTEGER 是有符号 64 位。
            return number
    return None


def account_id_from_path(path: str) -> int | None:
    parts = path.split("/")
    if len(parts) >= 4 and parts[:3] == ["", "api", "accounts"]:
        return parse_account_id(parts[3])
    return None


_UID_INDEX = "uq_accounts_ledger_uid"
_UID_INDEX_SQL = f"CREATE UNIQUE INDEX {_UID_INDEX} ON accounts (ledger_uid)"
_GUARDS = {
    "account_identity_valid_insert": (
        "CREATE TRIGGER account_identity_valid_insert BEFORE INSERT ON accounts "
        "WHEN NEW.ledger_uid IS NULL OR length(NEW.ledger_uid) <> 32 "
        "OR NEW.ledger_uid GLOB '*[^0-9a-f]*' "
        "BEGIN SELECT RAISE(ABORT, 'invalid ledger identity'); END"
    ),
    "account_identity_not_replaced": (
        "CREATE TRIGGER account_identity_not_replaced BEFORE INSERT ON accounts "
        "WHEN EXISTS (SELECT 1 FROM accounts AS active WHERE active.id = NEW.id "
        "OR active.ledger_uid = NEW.ledger_uid OR active.code = NEW.code) "
        "BEGIN SELECT RAISE(ABORT, 'existing ledger identity'); END"
    ),
    "account_identity_not_retired": (
        "CREATE TRIGGER account_identity_not_retired BEFORE INSERT ON accounts "
        "WHEN EXISTS (SELECT 1 FROM deleted_ledger_identities AS removed "
        "WHERE removed.ledger_uid = NEW.ledger_uid OR removed.account_id = NEW.id) "
        "BEGIN SELECT RAISE(ABORT, 'retired ledger identity'); END"
    ),
    "account_identity_keep_retired": (
        "CREATE TRIGGER account_identity_keep_retired AFTER DELETE ON accounts "
        "BEGIN INSERT INTO deleted_ledger_identities (ledger_uid, account_id, deleted_at) "
        "VALUES (OLD.ledger_uid, OLD.id, CURRENT_TIMESTAMP); END"
    ),
    "account_identity_retired_no_update": (
        "CREATE TRIGGER account_identity_retired_no_update BEFORE UPDATE ON deleted_ledger_identities "
        "BEGIN SELECT RAISE(ABORT, 'immutable retired ledger identity'); END"
    ),
    "account_identity_retired_no_delete": (
        "CREATE TRIGGER account_identity_retired_no_delete BEFORE DELETE ON deleted_ledger_identities "
        "BEGIN SELECT RAISE(ABORT, 'immutable retired ledger identity'); END"
    ),
    "account_identity_preserve_retired_row": (
        "CREATE TRIGGER account_identity_preserve_retired_row BEFORE UPDATE ON accounts "
        "WHEN EXISTS (SELECT 1 FROM deleted_ledger_identities AS removed "
        "WHERE removed.ledger_uid=OLD.ledger_uid AND removed.account_id=OLD.id) "
        "BEGIN SELECT RAISE(ABORT, 'retired ledger is sealed'); END"
    ),
    "account_identity_immutable": (
        "CREATE TRIGGER account_identity_immutable BEFORE UPDATE OF id, ledger_uid ON accounts "
        "WHEN NEW.id IS NOT OLD.id OR NEW.ledger_uid IS NOT OLD.ledger_uid "
        "BEGIN SELECT RAISE(ABORT, 'immutable ledger identity'); END"
    ),
}


_GL_UID_INDEX_SQL = "CREATE UNIQUE INDEX uq_ledgers_account_uid ON ledgers (account_uid)"
_GL_GUARDS = {
    "gl_owner_known_insert": (
        "CREATE TRIGGER gl_owner_known_insert BEFORE INSERT ON ledgers "
        "WHEN NEW.account_uid IS NOT NULL AND NOT EXISTS "
        "(SELECT 1 FROM accounts WHERE ledger_uid=NEW.account_uid AND gl_ownership_verified=1) "
        "BEGIN SELECT RAISE(ABORT, 'general ledger owner not verified'); END"
    ),
    "gl_owner_known_update": (
        "CREATE TRIGGER gl_owner_known_update BEFORE UPDATE OF account_uid ON ledgers "
        "WHEN NEW.account_uid IS NOT OLD.account_uid AND (OLD.account_uid IS NOT NULL "
        "OR NEW.account_uid IS NULL OR NOT EXISTS "
        "(SELECT 1 FROM accounts WHERE ledger_uid=NEW.account_uid AND gl_ownership_verified=1)) "
        "BEGIN SELECT RAISE(ABORT, 'immutable general ledger owner'); END"
    ),
}


def general_ledger_ownership_problems(conn):
    from sqlalchemy import inspect
    if not inspect(conn).has_table("ledgers"):
        return []
    installed = _installed(conn, "trigger")
    failures = [name for name, ddl in _GL_GUARDS.items() if installed.get(name) != ddl]
    if _installed(conn, "index").get("uq_ledgers_account_uid") != _GL_UID_INDEX_SQL:
        failures.append("uq_ledgers_account_uid")
    return ["总账永久归属约束缺失或过期：" + name for name in failures]


def _installed(conn, kind):
    return dict(conn.execute(text(
        "SELECT name, sql FROM sqlite_master WHERE type = :kind"
    ), {"kind": kind}).all())


def schema_problems(conn) -> list[str]:
    installed = _installed(conn, "trigger")
    problems = [f"账本代际约束缺失或过期 {name}" for name, sql in _GUARDS.items()
                if installed.get(name) != sql]
    if _installed(conn, "index").get(_UID_INDEX) != _UID_INDEX_SQL:
        problems.append(f"账本代际唯一索引缺失或不符 {_UID_INDEX}")
    if not problems:
        invalid = conn.execute(text(
            "SELECT id FROM accounts WHERE ledger_uid IS NULL OR length(ledger_uid) <> 32 "
            "OR ledger_uid GLOB '*[^0-9a-f]*' LIMIT 1"
        )).first()
        if invalid is not None:
            problems.append("现有账本缺少有效代际")
        watermark = conn.execute(text(
            "SELECT 1 FROM account_id_high_water WHERE id = 1 "
            "AND max_account_id >= (SELECT COALESCE(MAX(id), 0) FROM accounts)"
        )).first()
        if watermark is None:
            problems.append("账本编号高水位缺失或低于现有账本")
        conflict = conn.execute(text(
            "SELECT 1 FROM accounts AS active JOIN deleted_ledger_identities AS removed "
            "ON (removed.ledger_uid = active.ledger_uid OR removed.account_id = active.id) "
            "WHERE removed.ledger_uid <> active.ledger_uid OR removed.account_id <> active.id LIMIT 1"
        )).first()
        if conflict is not None:
            problems.append("现有账本错误地复用已删除身份")
    return problems


# 保持调度器/接口使用一个权威入口；惰性导入以避免基础身份与授权策略的模块环。
def require_authorized_ledger(db, *, account_id, authority=None, write=False, check_write_intent=False):
    from ledger_authority import require_authorized_ledger as authorize
    return authorize(db, account_id=account_id, authority=authority, write=write,
                     check_write_intent=check_write_intent)


def require_gl_ledger_owner(db, scope, gl_ledger_id):
    from ledger_authority import require_gl_ledger_owner as require_owner
    return require_owner(db, scope, gl_ledger_id)


def normal_ledger_filter():
    """正常发现不显示永久注销表中的身份；原账及审计仍可供离线核对。"""
    from sqlalchemy import exists
    from models import Account, DeletedLedgerIdentity
    return ~exists().where(DeletedLedgerIdentity.account_id == Account.id)


def retirement_absence_sql(account_alias: str) -> str:
    """仅固定内部SQL别名；授权不能把已注销账当作可读封存。"""
    if account_alias not in {"a"}:
        raise ValueError("unknown account alias")
    return ("NOT EXISTS (SELECT 1 FROM deleted_ledger_identities AS retired "
            f"WHERE retired.account_id={account_alias}.id)")
