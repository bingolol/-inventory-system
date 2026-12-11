"""界面上下文：前端把「用户此刻在看什么」写到后端，MCP 读它。

为什么要有这个东西
------------------
AI 要少思考、直接动工，就得知道用户此刻在看哪个月、哪个页面。否则每次都要问
「你说的这月是几月」「你说的是哪张报表」——这正是「让 AI 少思考」要消灭的往返。

数据流
------
前端：路由切换 / 期间选择变化 → POST /api/ui-context 写入（每个实例一行，后写覆盖）
MCP ：AI 调 get_ui_context 工具读取 → 直接知道账本、页面、期间

边界
----
- 这是「提示」不是「真相源」：页面与期间只影响 AI 的默认值，不参与任何账务计算。
  写错、过期、缺失都不该让业务报错，读不到就返回空。
- 按实例隔离：一个实例一行，与 instance_identity 同一把尺子。
- 不做历史：只有「此刻」有意义，覆盖写。
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any, Optional

TABLE = "ui_context"


@dataclass
class UiContext:
    """前端此刻的状态快照。字段都可空：前端没在某个页面时就是空。"""

    instance_id: str
    account_id: Optional[int] = None
    route: str = ""
    page_title: str = ""
    period: str = ""
    updated_at: float = 0.0

    def to_dict(self) -> dict:
        return {
            "account_id": self.account_id,
            "route": self.route,
            "page_title": self.page_title,
            "period": self.period,
            "updated_at": self.updated_at,
        }


def _ensure_table() -> None:
    from middleware.confirm_middleware import _bypass_write_guard
    from sqlalchemy import text

    with _bypass_write_guard(), _connect() as conn:
        conn.execute(text(
            "CREATE TABLE IF NOT EXISTS " + TABLE + " ("
            "  instance_id VARCHAR(120) PRIMARY KEY,"
            "  account_id INTEGER,"
            "  route VARCHAR(300) NOT NULL DEFAULT '',"
            "  page_title VARCHAR(200) NOT NULL DEFAULT '',"
            "  period VARCHAR(20) NOT NULL DEFAULT '',"
            "  updated_at REAL NOT NULL"
            ")"
        ))
        conn.commit()


def _connect():
    from database import _engine
    return _engine.connect()


def save(instance_id: str, *, account_id: Optional[int], route: str,
         page_title: str, period: str) -> UiContext:
    """写入（覆盖）本实例的界面上下文。"""
    from middleware.confirm_middleware import _bypass_write_guard
    from sqlalchemy import text

    if not instance_id:
        raise ValueError("instance_id 不能为空：界面上下文按实例隔离")

    now = time.time()
    _ensure_table()
    with _bypass_write_guard(), _connect() as conn:
        conn.execute(text("DELETE FROM " + TABLE + " WHERE instance_id = :i"),
                     {"i": instance_id})
        conn.execute(text(
            "INSERT INTO " + TABLE + " "
            "(instance_id, account_id, route, page_title, period, updated_at) "
            "VALUES (:i, :a, :r, :t, :p, :u)"
        ), {"i": instance_id, "a": account_id, "r": route or "",
            "t": page_title or "", "p": period or "", "u": now})
        conn.commit()
    return UiContext(instance_id=instance_id, account_id=account_id, route=route or "",
                     page_title=page_title or "", period=period or "", updated_at=now)


def load(instance_id: str) -> Optional[UiContext]:
    """读本实例的界面上下文；没有就返回 None（不是错误）。"""
    from sqlalchemy import text

    if not instance_id:
        return None
    _ensure_table()
    with _connect() as conn:
        row = conn.execute(text(
            "SELECT account_id, route, page_title, period, updated_at "
            "FROM " + TABLE + " WHERE instance_id = :i"
        ), {"i": instance_id}).fetchone()
    if row is None:
        return None
    return UiContext(instance_id=instance_id, account_id=row[0], route=row[1],
                     page_title=row[2], period=row[3], updated_at=row[4])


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
