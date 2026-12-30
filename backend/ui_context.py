"""私有界面提示：本人本次有效登录，确切账套仍可访问，才可用于问答。"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Optional

from errors import BusinessError, ErrorCode
from ledger_authority import AuthorizedLedger, AuthorizedWorkspace, read_ledger_from_verified_workspace
from models import UserViewContext


TTL_SECONDS = 1800


@dataclass
class UiContext:
    """不返回会话令牌或工作区内部标识。"""

    account_id: int
    route: str
    page_title: str
    period: str
    updated_at: float

    def to_dict(self) -> dict:
        return {
            "account_id": self.account_id,
            "route": self.route,
            "page_title": self.page_title,
            "period": self.period,
            "updated_at": self.updated_at,
        }


def _public(row: UserViewContext) -> UiContext:
    return UiContext(row.viewed_account_id, row.route, row.page_title, row.period, row.updated_at)


def save(db, scope: AuthorizedLedger, *, route: str, page_title: str, period: str) -> UiContext:
    """在真实选账写事务内替换本次登录的提示，不影响任何业务原单。"""
    row = db.get(UserViewContext, scope.session_uid)
    if row is None:
        row = UserViewContext(session_uid=scope.session_uid)
        db.add(row)
    row.authenticated_user_id = scope.authenticated_user_id
    row.workspace_id = scope.workspace_id
    row.restore_epoch = scope.restore_epoch
    row.viewed_account_id = scope.account_id
    row.ledger_uid = scope.ledger_uid
    row.lifecycle_revision = scope.lifecycle_revision
    row.membership_generation = scope.membership_generation
    row.route = route
    row.page_title = page_title
    row.period = period
    row.updated_at = time.time()
    db.flush()
    return _public(row)


def _owned_row(db, scope, *, session_uid):
    return db.query(UserViewContext).filter_by(
        session_uid=session_uid, authenticated_user_id=scope.authenticated_user_id,
        workspace_id=scope.workspace_id, restore_epoch=scope.restore_epoch,
    ).filter(UserViewContext.updated_at >= time.time() - TTL_SECONDS).one_or_none()


def _matches_granted_book(row, scope):
    return (row.viewed_account_id, row.ledger_uid, row.lifecycle_revision, row.membership_generation) == (
        scope.account_id, scope.ledger_uid, scope.lifecycle_revision, scope.membership_generation)


def load_paired(db, grant: AuthorizedLedger) -> Optional[UiContext]:
    """仅显示真实母登录在设备获准的同一本账内的私人最近页。"""
    if getattr(grant, "session_kind", None) != "mcp_device" or not grant.parent_session_uid:
        return None
    row = _owned_row(db, grant, session_uid=grant.parent_session_uid)
    return _public(row) if row is not None and _matches_granted_book(row, grant) else None


def load(db, scope: AuthorizedLedger | AuthorizedWorkspace) -> Optional[UiContext]:
    """只读本人现会话快照；权限过期或页面未报告时返回未知，绝不借用别人。"""
    row = _owned_row(db, scope, session_uid=scope.session_uid)
    if row is None:
        return None
    if isinstance(scope, AuthorizedLedger):
        if not _matches_granted_book(row, scope):
            return None
    else:
        try:
            current = read_ledger_from_verified_workspace(db, scope, account_id=row.viewed_account_id,
                ledger_uid=row.ledger_uid, lifecycle_revision=row.lifecycle_revision)
            if not _matches_granted_book(row, current):
                return None
        except BusinessError as error:
            if error.code in (ErrorCode.ACCOUNT_ACCESS_DENIED, ErrorCode.LEDGER_IDENTITY_MISMATCH):
                return None
            raise
    return _public(row)


def describe(context: Optional[UiContext]) -> dict:
    """给 AI 看的上下文描述：把「有什么」和「这意味着什么」一起给。"""
    if context is None:
        return {
            "available": False,
            "note": ("前端还没上报界面状态（可能没打开界面，或还没切过页面）。"
                     "不知道用户在哪个页面/哪个月时，直接问用户，不要猜。"),
        }
    payload: dict[str, Any] = {"available": True, **context.to_dict()}
    hints = []
    if context.page_title:
        hints.append(f"用户此刻在「{context.page_title}」页面")
    if context.period:
        hints.append(f"当前期间是 {context.period}")
    if context.account_id:
        hints.append(f"当前账本是 #{context.account_id}")
    payload["note"] = ("；".join(hints) + "。这些是前端上报的默认值，"
                       "用户明确说了别的就以用户为准。") if hints else "前端未提供页面与期间。"
    return payload
