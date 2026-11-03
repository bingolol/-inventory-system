"""税务与会计知识规则库：版本化规则、来源、关联对象与显式缺口。"""
from datetime import datetime

from sqlalchemy import (
    Boolean, Column, DateTime, ForeignKey, Index, Integer, JSON, String, Text,
    UniqueConstraint,
)
from sqlalchemy.orm import relationship
from database import Base


class KnowledgeRule(Base):
    """规则版本；同一 rule_id 可有多个版本，历史报表按目标期末解析。"""

    __tablename__ = 'knowledge_rules'
    __table_args__ = (
        UniqueConstraint('rule_id', 'version', name='uq_knowledge_rule_version'),
        Index('ix_knowledge_rule_scope', 'rule_id', 'scope', 'account_id', 'status'),
        Index('ix_knowledge_rule_status', 'status'),
    )

    id = Column(Integer, primary_key=True)
    rule_id = Column(String(64), nullable=False, index=True)
    version = Column(Integer, nullable=False, default=1)
    domain = Column(String(20), nullable=False)  # accounting | tax
    scope = Column(String(10), nullable=False, default='global')  # global | ledger
    account_id = Column(Integer, ForeignKey('accounts.id'), nullable=True, index=True)
    title = Column(String(200), nullable=False)
    body = Column(Text, nullable=False)
    conditions = Column(JSON, nullable=False, default=dict)
    effective_from = Column(String(10), nullable=False)
    effective_to = Column(String(10), nullable=True)
    supersedes_id = Column(Integer, ForeignKey('knowledge_rules.id'), nullable=True)
    status = Column(String(20), nullable=False, default='active')
    verification_status = Column(String(20), nullable=False, default='verified')
    verification_note = Column(Text, nullable=False, default='')
    examples = Column(JSON, nullable=False, default=list)
    common_errors = Column(JSON, nullable=False, default=list)
    # 学习卡：{definition, judge_points, common_errors?, impact}；可空，缺失时页面显示“待补充”。
    learning_card = Column(JSON, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.now)
    updated_at = Column(DateTime, nullable=False, default=datetime.now, onupdate=datetime.now)

    sources = relationship('KnowledgeRuleSource', back_populates='rule_version',
                           cascade='all, delete-orphan', lazy='selectin')
    links = relationship('KnowledgeRuleLink', back_populates='rule_version',
                         cascade='all, delete-orphan', lazy='selectin')


class KnowledgeRuleSource(Base):
    """规则版本的政策/文档来源；active 税种规则至少一条官方来源。"""

    __tablename__ = 'knowledge_rule_sources'
    __table_args__ = (
        Index('ix_knowledge_source_rule', 'rule_version_id'),
        Index('ix_knowledge_source_type', 'source_type'),
    )

    id = Column(Integer, primary_key=True)
    rule_version_id = Column(Integer, ForeignKey('knowledge_rules.id'), nullable=False,
                             index=True)
    # 「证据出自哪份官方文件」，不是「来自哪张单」——与 source_ref 的来源引用是两套
    # 词汇，不参与 #203 第 11 条的形状统一，取值也不得并入 EntityType/ReportSourceKind；
    # 本列取值真相源见 knowledge.spec.SOURCE_TYPES。
    source_type = Column(String(30), nullable=False, comment='官方文件出处类型（非来源引用）')
    title = Column(String(300), nullable=False)
    document_no = Column(String(200), nullable=False, default='')
    url = Column(String(1000), nullable=False, default='')
    publish_date = Column(String(10), nullable=False, default='')
    review_date = Column(String(10), nullable=False, default='')
    excerpt = Column(Text, nullable=False, default='')
    is_primary = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime, nullable=False, default=datetime.now)

    rule_version = relationship('KnowledgeRule', back_populates='sources')


class KnowledgeRuleLink(Base):
    """规则版本关联的报表行、科目、税种、业务场景或交易场景。"""

    __tablename__ = 'knowledge_rule_links'
    __table_args__ = (
        UniqueConstraint('rule_version_id', 'target_type', 'target_key',
                         name='uq_knowledge_link_target'),
        Index('ix_knowledge_link_target', 'target_type', 'target_key'),
    )

    id = Column(Integer, primary_key=True)
    rule_version_id = Column(Integer, ForeignKey('knowledge_rules.id'), nullable=False,
                             index=True)
    target_type = Column(String(30), nullable=False)
    target_key = Column(String(120), nullable=False)

    rule_version = relationship('KnowledgeRule', back_populates='links')


class KnowledgeRuleGap(Base):
    """显式缺口：目标没有可覆盖规则或已决定暂不建规则。"""

    __tablename__ = 'knowledge_rule_gaps'
    __table_args__ = (
        UniqueConstraint('target_type', 'target_key', 'scope_key',
                         name='uq_knowledge_gap_target'),
        Index('ix_knowledge_gap_target', 'target_type', 'target_key'),
    )

    id = Column(Integer, primary_key=True)
    target_type = Column(String(30), nullable=False)
    target_key = Column(String(120), nullable=False)
    scope = Column(String(10), nullable=False, default='global')
    account_id = Column(Integer, ForeignKey('accounts.id'), nullable=True)
    scope_key = Column(String(64), nullable=False, default='global')
    reason = Column(Text, nullable=False)
    status = Column(String(20), nullable=False, default='waived')
    source_note = Column(Text, nullable=False, default='')
    created_at = Column(DateTime, nullable=False, default=datetime.now)
    updated_at = Column(DateTime, nullable=False, default=datetime.now, onupdate=datetime.now)
