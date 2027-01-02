"""Canonical invoice number/code normalization, independent of transport and storage."""
from typing import Optional

from errors import BusinessError, ErrorCode
from utils import normalize_business_key


_NO_INVOICE_SENTINEL = "无票"


def normalize_invoice_no(value: Optional[str]) -> Optional[str]:
    """发票号码归一化：NFKC（全角转半角）+ 去所有空白 + 大写。

    空串或纯空格明确拒绝，不允许落空号码；None 用于更新时表示「本次不改号码」。
    「无票」是保留哨兵值：归一化后完全相等即显式拒绝，含前缀的票号
    （如「无票-2026-001」）不受影响；无票业务走正式无票采购入口。
    只在录入 schema 与命令层调用；InvoiceOut 回显路径不调用。
    """
    if value is None:
        return None
    normalized = normalize_business_key(value)
    if not normalized:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "发票号码不能为空"},
            ai_instruction="STOP_RETRYING. 请提供真实发票号码；无票采购请走正式无票采购入口。",
        )
    if normalized == _NO_INVOICE_SENTINEL:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "发票号码不能为『无票』；无票业务请走正式无票采购入口"},
            ai_instruction="STOP_RETRYING. 『无票』是无票业务的保留哨兵值，不能当发票号码；"
                           "无票采购请走正式无票采购入口。",
        )
    return normalized


def normalize_invoice_code(value: Optional[str]) -> Optional[str]:
    """发票代码归一化：NFKC + 去所有空白 + 大写；空值表示未填（走无代码唯一索引）。"""
    if value is None:
        return None
    return normalize_business_key(value)
