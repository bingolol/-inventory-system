"""待办决定只保存处理意图，不承载会计余额。"""
from datetime import datetime
from sqlalchemy import Column, Integer, String, JSON, DateTime, ForeignKey, UniqueConstraint
from database import Base


class TodoDecision(Base):
    __tablename__ = 'todo_decisions'
    __table_args__ = (UniqueConstraint('account_id', 'task_key', 'revision'),)
    id = Column(Integer, primary_key=True)
    account_id = Column(Integer, ForeignKey('accounts.id'), nullable=False, index=True)
    task_key = Column(String(160), nullable=False)
    revision = Column(Integer, nullable=False)
    fingerprint = Column(String(64), nullable=False)
    payload = Column(JSON, nullable=False)
    operator = Column(String(50), nullable=False)
    created_at = Column(DateTime, nullable=False, default=datetime.now)
