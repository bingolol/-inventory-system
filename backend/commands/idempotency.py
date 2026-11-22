"""幂等重放模块——「幂等键 → 首次结果」的唯一拥有者。

顺序契约由 dispatch 固定：`Command.replay_if_already_applied` 先于月结闸门执行，
重试一笔已成功的写入返回首次结果，不被后来的月结拦成 PERIOD_CLOSED。
命令只保留两件事：键怎么派生（业务口径，各域自持）、命中时返回什么形状
（对外契约，各域自持）；键归一化、显式键前缀、内容指纹、键家族加代、
冲红感知的家族解析在这里统一。

重放标记形状（changes.replayed / _idempotent / idempotent_replay）是对外契约，
不在此统一；各域的命中结果装配函数与 handler 回退共用同一份实现。
"""
from typing import Any, Callable, Optional, Tuple, Type

from sqlalchemy.orm import Session


def normalize_key(raw: Any) -> Optional[str]:
    """键归一化：空串/空白一律视为未提供（不落库、不参与唯一约束）。"""
    key = (raw or "").strip()
    return key or None


def explicit_key(data: Any) -> Optional[str]:
    """显式键统一口径：client_request_id_l1 映射为 client:<值>，idempotency_key 映射为 key:<值>。"""
    legacy = (getattr(data, "client_request_id_l1", None) or "").strip()
    if legacy:
        return f"client:{legacy}"
    explicit = (getattr(data, "idempotency_key", None) or "").strip()
    if explicit:
        return f"key:{explicit}"
    return None


def fingerprint(prefix: str, fields) -> str:
    """内容指纹键：字段逐个 str 化后用 | 连接再哈希；前缀隔离不同实体的键空间。"""
    import hashlib

    raw = "|".join(str(field) for field in fields)
    return f"auto:{prefix}:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()


def find_by_key(db: Session, model: type, account_id: int, key: Optional[str]):
    """按（账本，幂等键）查已落库行；键为空或未命中返回 None。"""
    if not key:
        return None
    return db.query(model).filter(
        model.account_id == account_id,
        model.idempotency_key == key,
    ).first()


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
