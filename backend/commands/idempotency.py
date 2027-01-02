"""幂等重放模块——「幂等键 → 首次结果」的唯一拥有者。

顺序契约由 dispatch 固定：`Command.replay_if_already_applied` 先于月结闸门执行，
重试一笔已成功的写入返回首次结果，不被后来的月结拦成 PERIOD_CLOSED。
命令只保留两件事：键怎么派生（业务口径，各域自持）、命中时返回什么形状
（对外契约，各域自持）；键归一化、显式键前缀、内容指纹、键家族加代、
冲红感知的家族解析在这里统一。

重放标记形状（changes.replayed / _idempotent / idempotent_replay）是对外契约，
不在此统一；各域的命中结果装配函数与 handler 回退共用同一份实现。
"""
from typing import Any, Callable, Optional, Tuple
from hashlib import sha256

from sqlalchemy.orm import Session

from errors import BusinessError, ErrorCode

from domain.idempotency_keys import (
    normalize_key as normalize_key, explicit_key as explicit_key, fingerprint as fingerprint,
)


def find_by_key(db: Session, model: type, account_id: int, key: Optional[str]):
    """按（账本，幂等键）查已落库行；键为空或未命中返回 None。"""
    if not key:
        return None
    return db.query(model).filter(
        model.account_id == account_id,
        model.idempotency_key == key,
    ).first()


def _legacy_generation_parent(key: str) -> Optional[str]:
    """Only the exact decimal suffix the historical next_key() could generate."""
    parent, separator, suffix = key.rpartition("#")
    if (separator and suffix.isascii() and suffix.isdecimal()
            and suffix[0] != "0"):
        return parent
    return None


def resolve_explicit_cash_key(db: Session, model: type, account_id: int, key: str, *,
                              is_reversed: Callable[[Any], bool], entity: str, label: str,
                              check_reversed: Optional[Callable[[Any], None]] = None):
    """Resolve one literal user request without treating other keys as generations.

    Historical explicit keys ending in #N could have been generated on reversal
    or supplied independently. Preserve the old exact row when its identity is
    provable, but refuse a collision with a real reversed parent. Newly supplied
    generation-shaped keys use a disjoint storage namespace so their exact
    identity stays distinguishable even if a different parent is later reversed.
    """
    parent_key = _legacy_generation_parent(key)
    # A legacy payment alias already preserves the literal request in its own
    # unique client_request_id_l1 column. Only the free-form key lacks that
    # discriminator, and needs a separate namespace for new #N-shaped keys.
    encode_literal = parent_key is not None and key.startswith("key:")
    storage_key = "literal:cash:" + sha256(key.encode("utf-8")).hexdigest() if encode_literal else key
    legacy = find_by_key(db, model, account_id, key)
    literal = find_by_key(db, model, account_id, storage_key) if encode_literal else None
    parent = find_by_key(db, model, account_id, parent_key) if legacy is not None and parent_key else None

    # The preserved legacy payment alias is independent exact request evidence.
    alias_is_literal = (key.startswith("client:") and legacy is not None
                        and getattr(legacy, "client_request_id_l1", None) == key[len("client:"):])
    if ((legacy is not None and literal is not None)
            or (parent is not None and is_reversed(parent) and not alias_is_literal)):
        raise BusinessError(
            code=ErrorCode.DUPLICATE_ENTRY,
            data={"field": "idempotency_key", "status": "ambiguous_legacy_key",
                  f"{entity}_id": legacy.id,
                  "details": f"历史{label} #{legacy.id} 的请求号与旧冲红代号重合，无法核实唯一原次；本次未新增。"},
            ai_instruction="STOP_RETRYING. 先核对历史原单、原始请求及银行流水，不猜原次、不换键重录。",
        )

    original = literal if literal is not None else legacy
    if original is None:
        return None, storage_key
    if is_reversed(original):
        if check_reversed is not None:
            check_reversed(original)
        raise BusinessError(
            code=ErrorCode.DUPLICATE_ENTRY,
            data={"field": "idempotency_key", "status": "reversed",
                  f"{entity}_id": original.id,
                  "details": f"原{label} #{original.id} 已冲红，本次核对没有新增{label}。"},
            ai_instruction=(f"STOP_RETRYING. 原{label}已冲红。先核对原流水；"
                            "仅当确认是另一笔真实业务才使用新请求键，不要换键重录原笔。"),
        )
    return original, original.idempotency_key


def key_family(rows, base_key: str) -> list:
    """同基键的全部代际行：base 本身 + base#N 后代。"""
    return [
        row for row in rows
        if row.idempotency_key == base_key
        or row.idempotency_key.startswith(base_key + "#")
    ]


def next_key(base_key: str, family) -> str:
    """下一代表键：家族里最大 #N + 1；无家族时用基键本身。"""
    if not family:
        return base_key
    generations = []
    for row in family:
        key = row.idempotency_key
        if key == base_key:
            continue
        suffix = key[len(base_key) + 1:]
        if suffix.isdigit():
            generations.append(int(suffix))
    return f"{base_key}#{max(generations, default=0) + 1}"


def resolve_key_family(db: Session, model: type, account_id: int, base_key: str, *,
                       is_reversed: Callable[[Any], bool]) -> Tuple[Optional[Any], str]:
    """冲红感知的家族解析：家族内未冲红的最新行算命中；全被冲红时给出下一代键。

    返回 (命中行或 None, 本次生效键)。「已被冲红算不算命中」的业务规则由
    is_reversed 谓词声明，机械部分（家族筛选、加代）在这里。
    """
    rows = db.query(model).filter(
        model.account_id == account_id,
        model.idempotency_key.isnot(None),
    ).order_by(model.id.asc()).all()
    family = key_family(rows, base_key)
    active = [row for row in family if not is_reversed(row)]
    if active:
        return active[-1], active[-1].idempotency_key
    return None, next_key(base_key, family)
