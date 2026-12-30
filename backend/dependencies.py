from __future__ import annotations

import hashlib
from datetime import datetime
from typing import Optional
from fastapi import Query as _Query
from fastapi.params import Query as _QueryParam
from sqlalchemy.orm import Session

import models
from instance_identity import get_restore_epoch


class Pagination:
    def __init__(
        self,
        page: int = _Query(1, ge=1, description="页码"),
        page_size: int = _Query(20, ge=1, le=1000, description="每页数量"),
    ):
        self.page = _resolve_query(page, 1)
        self.page_size = _resolve_query(page_size, 20)
        self.skip = (self.page - 1) * self.page_size
        self.limit = self.page_size


class DateRange:
    def __init__(
        self,
        start_date: Optional[str] = _Query(None, description="开始日期 (YYYY-MM-DD)"),
        end_date: Optional[str] = _Query(None, description="结束日期 (YYYY-MM-DD)"),
    ):
        from utils import parse_date, end_of_day

        start = _resolve_query(start_date)
        end = _resolve_query(end_date)
        self.start = parse_date(start) if start else None
        self.end = end_of_day(parse_date(end)) if end else None


def _resolve_query(value, fallback=None):
    """非FastAPI调用时将Query对象还原为其默认值"""
    if isinstance(value, _QueryParam):
        return value.default
    if value is not None:
        return value
    return fallback




def get_user_from_token(token: str, db: Session) -> models.User | None:
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    now = datetime.now()
    row = db.query(models.UserToken).filter(
        models.UserToken.access_token_hash == token_hash,
        models.UserToken.access_expires_at > now,
        models.UserToken.restore_epoch == get_restore_epoch(),
        models.UserToken.session_uid.is_not(None),
    ).first()
    if row is None:
        return None
    user = db.query(models.User).filter(models.User.id == row.user_id, models.User.is_active == True).first()
    return user
