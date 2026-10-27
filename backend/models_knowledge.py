"""税务与会计规则知识库；规则为全局只读数据，不随账本变化。"""
from datetime import datetime

from sqlalchemy import Column, DateTime, Index, Integer, JSON, String, Text, UniqueConstraint
from database import Base


class KnowledgeRule(Base):
    """全局知识规则；source/effective 必填，gap 用同一表显式记录缺口。"""

    __tablename__ = 'knowledge_rules'
    __table_args__ = (
        UniqueConstraint('rule_id', name='uq_knowledge_rule_id'),
        Index('ix_knowledge_rule_scope', 'category', 'status'),
    )
    id = Column(Integer, primary_key=True)
    rule_id = Column(String(64), nullable=False, index=True)
    category = Column(String(20), nullable=False)
    title = Column(String(200), nullable=False)
    body = Column(Text, nullable=False)
    applies_to = Column(JSON, nullable=False, default=dict)
    conditions = Column(JSON, nullable=False, default=dict)
    effective_from = Column(String(10), nullable=False)
    effective_to = Column(String(10), nullable=True)
    version = Column(Integer, nullable=False, default=1)
    source_doc = Column(String(300), nullable=False)
    source_clause = Column(String(300), nullable=False)
    official_url = Column(String(1000), nullable=False, default='')
    examples = Column(JSON, nullable=False, default=list)
    common_errors = Column(JSON, nullable=False, default=list)
    policy_fact_keys = Column(JSON, nullable=False, default=list)
    status = Column(String(20), nullable=False, default='active')
    gap_reason = Column(Text, nullable=False, default='')
    created_at = Column(DateTime, nullable=False, default=datetime.now)
    updated_at = Column(DateTime, nullable=False, default=datetime.now, onupdate=datetime.now)
