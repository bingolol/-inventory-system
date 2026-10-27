"""知识规则只读响应模型。"""
from pydantic import BaseModel, ConfigDict


class KnowledgeRuleOut(BaseModel):
    """knowledge_rules 的只读输出，字段与 ORM 同名。"""

    model_config = ConfigDict(from_attributes=True)

    rule_id: str
    category: str
    title: str
    body: str
    applies_to: dict
    conditions: dict
    effective_from: str
    effective_to: str | None = None
    version: int
    source_doc: str
    source_clause: str
    official_url: str
    examples: list
    common_errors: list
    policy_fact_keys: list
    status: str
    gap_reason: str
