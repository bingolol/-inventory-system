"""追加式决定日志的唯一写入服务。

网页、助手和报表契约共用同一乐观锁规则：
expected_revision 必须等于当前最大 revision，expected_fingerprint 必须是对象指纹。
"""
import re
from typing import Any

from sqlalchemy.exc import IntegrityError

from errors import BusinessError, ErrorCode
from models_todos import TodoDecision

# 兼容历史 report:<version_id>:...:income_tax 等键；新键仍使用小写、冒号分隔、无自由文本。
KEY_PATTERN = re.compile(r'^[a-z][a-z0-9_-]*(?::[a-z0-9_-]+){1,4}$')
FINGERPRINT_PATTERN = re.compile(r'^[0-9a-f]{64}$')


def validate_task_key(task_key: str) -> str:
    if not isinstance(task_key, str) or len(task_key) > 160 or not KEY_PATTERN.fullmatch(task_key):
        raise BusinessError(code=ErrorCode.TODO_INPUT_INVALID,
                            data={'details': '决定键必须小写、冒号分隔，禁止自由文本'})
    return task_key


def current_revision(db, account_id: int, task_key: str) -> int:
    latest = db.query(TodoDecision).filter(
        TodoDecision.account_id == account_id,
        TodoDecision.task_key == task_key,
    ).order_by(TodoDecision.revision.desc()).first()
    return latest.revision if latest else 0


def append_decision(db, account_id: int, task_key: str, expected_revision: int,
                    expected_fingerprint: str, payload: dict, operator: str) -> TodoDecision:
    """追加一条决定；冲突统一 TODO_STALE，不自动重试。"""
    validate_task_key(task_key)
    if not isinstance(expected_fingerprint, str) or not FINGERPRINT_PATTERN.fullmatch(expected_fingerprint):
        raise BusinessError(code=ErrorCode.TODO_INPUT_INVALID)
    revision = current_revision(db, account_id, task_key)
    if revision != expected_revision:
        raise BusinessError(code=ErrorCode.TODO_STALE)
    row = TodoDecision(
        account_id=account_id,
        task_key=task_key,
        revision=revision + 1,
        fingerprint=expected_fingerprint,
        payload=payload,
        operator=operator,
    )
    try:
        with db.begin_nested():
            db.add(row)
            db.flush()
    except IntegrityError:
        raise BusinessError(code=ErrorCode.TODO_STALE)
    return row
