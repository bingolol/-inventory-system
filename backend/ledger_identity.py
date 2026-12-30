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
    "account_identity_immutable": (
        "CREATE TRIGGER account_identity_immutable BEFORE UPDATE OF id, ledger_uid ON accounts "
        "WHEN NEW.id IS NOT OLD.id OR NEW.ledger_uid IS NOT OLD.ledger_uid "
        "BEGIN SELECT RAISE(ABORT, 'immutable ledger identity'); END"
    ),
}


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
    return problems
