"""Business idempotency key normalization, shared by read and write paths."""
from typing import Any, Optional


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
