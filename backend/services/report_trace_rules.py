"""下钻知识规则归因：按目标及期末有效版本引用已有规则及显式缺口。

不参与金额计算，也不改知识库规则。
"""
from __future__ import annotations

from sqlalchemy.orm import Session

from errors import BusinessError, ErrorCode
from knowledge.resolver import load_records, resolve_target
from models_knowledge import KnowledgeRuleGap

from services.knowledge_rules import describe_rule_refs
from account_codes import (
    CITY_CONSTRUCTION_TAX_PAYABLE, EDUCATION_SURCHARGE_PAYABLE, IIT_PAYABLE, INCOME_TAX_PAYABLE,
    LOCAL_EDUCATION_SURCHARGE_PAYABLE, VAT_INPUT, VAT_OUTPUT, VAT_SMALL_SCALE, VAT_UNPAID,
    VAT_UNPAID_TRANSFER,
)


# 应交税费明细科目到税种目标的映射；只覆盖 #36 已有税种规则的核心税种。
# 消费税、资源税等科目只取科目规则，不硬套到增值税/附加税目标。
ACCOUNT_TAX_TYPES = {
    VAT_OUTPUT: 'vat', VAT_INPUT: 'vat', VAT_SMALL_SCALE: 'vat',
    VAT_UNPAID_TRANSFER: 'vat', VAT_UNPAID: 'vat',
    INCOME_TAX_PAYABLE: 'cit', IIT_PAYABLE: 'iit',
    CITY_CONSTRUCTION_TAX_PAYABLE: 'surcharge', EDUCATION_SURCHARGE_PAYABLE: 'surcharge', LOCAL_EDUCATION_SURCHARGE_PAYABLE: 'surcharge',
}
# 利润表行到税种目标：金额没有税种明细科目时仍能引用对应税种规则。
LINE_TAX_TYPES = {
    ('income_statement', 3): ('surcharge',),
    ('income_statement', 6): ('surcharge',),
    ('income_statement', 10): ('surcharge',),
    ('income_statement', 31): ('cit',),
}


def trace_conflict_rule(code, details: str) -> dict:
    """规则元数据不可解析时的降级提示，不阻断金额下钻。"""
    title = ('规则版本冲突' if code == ErrorCode.KNOWLEDGE_RULE_VERSION_CONFLICT
             else '规则来源冲突')
    return {
        'id': 'RULE-CONFLICT', 'title': title,
        'source': details, 'source_clause': '',
        'effective_period': '', 'status': 'conflict',
        'gap_reason': details, 'conditions': {}, 'targets': [],
    }


def rules_for_trace(db: Session, rule_ids, as_of=None, account_id=None) -> list[dict]:
    """下钻用规则元数据；来源/版本冲突降级为一行提示，不阻断金额下钻。"""
    try:
        return describe_rule_refs(db, rule_ids, as_of=as_of, account_id=account_id)
    except BusinessError as exc:
        if exc.code not in (ErrorCode.KNOWLEDGE_RULE_SOURCE_CONFLICT,
                            ErrorCode.KNOWLEDGE_RULE_VERSION_CONFLICT):
            raise
        return [trace_conflict_rule(exc.code, exc.data.get('details', '') or exc.message)]


def _account_target_keys(code: str) -> list[str]:
    """科目目标键：先精确科目，再逐级上溯到上级科目（640302 → 640301 → 6403）。"""
    text = str(code or '').strip()
    keys = [text] if text else []
    while len(text) > 4:
        text = text[:-2]
        keys.append(text)
    return keys


def _target_rule_ids(records, target_type: str, target_key: str, *, as_of,
                     account_id) -> list[str]:
    """用现有 resolver 取目标期末有效版本，只返回 rule_id。"""
    return [record.rule.rule_id for record in resolve_target(
        records, target_type, target_key, as_of=as_of, account_id=account_id,
    )]


def _gap_reasons(db: Session, target_type: str, keys) -> dict[str, str]:
    """批量读取显式缺口的说明，避免逐项查询。"""
    wanted = [key for key in dict.fromkeys(keys) if key]
    if not wanted:
        return {}
    rows = db.query(KnowledgeRuleGap).filter(
        KnowledgeRuleGap.target_type == target_type,
        KnowledgeRuleGap.target_key.in_(wanted),
    ).order_by(KnowledgeRuleGap.id).all()
    reasons = {}
    for row in rows:
        reasons.setdefault(row.target_key, row.reason)
    return reasons


def _component_gap_reason(code: str, reasons: dict[str, str]) -> str:
    for key in _account_target_keys(code):
        if reasons.get(key):
            return reasons[key]
    return '知识库没有该科目的生效规则'


def rules_for_components(db: Session, components: list[dict], statement: str,
                          line_no, *, as_of: str, account_id: int) -> dict:
    """按报表行/科目/税种目标解析当前有效规则编号，并回填每个组成项。

    只引用 rule_id，不复制规则正文；目标期末没有生效版本时不虚构规则。
    返回规则编号、税种规则编号和缺口说明，供抽屉显示“规则待补充”的依据。
    """
    records = load_records(db)
    cache: dict[tuple[str, str], list[str]] = {}

    def ids_for(target_type: str, target_key: str) -> list[str]:
        key = (target_type, target_key)
        if key not in cache:
            cache[key] = _target_rule_ids(records, target_type, target_key,
                                          as_of=as_of, account_id=account_id)
        return cache[key]

    line_key = f'{statement}:{line_no}'
    rule_ids = set(ids_for('report_line', line_key))
    tax_types = set(LINE_TAX_TYPES.get((statement, line_no), ()))
    account_codes = []
    account_ids: dict[str, set[str]] = {}
    for item in components:
        code = str(item.get('account_code') or '').strip()
        if not code or code in account_ids:
            continue
        account_codes.append(code)
        account_ids[code] = {
            rule_id for key in _account_target_keys(code)
            for rule_id in ids_for('account', key)
        }
        tax_type = ACCOUNT_TAX_TYPES.get(code)
        if tax_type:
            tax_types.add(tax_type)
    tax_ids = {tax_type: set(ids_for('tax_type', tax_type)) for tax_type in tax_types}
    all_tax_ids = {rule_id for ids in tax_ids.values() for rule_id in ids}
    for item in components:
        code = str(item.get('account_code') or '').strip()
        ids = set(account_ids.get(code, ()))
        tax_type = ACCOUNT_TAX_TYPES.get(code)
        component_tax_ids = set(tax_ids.get(tax_type, ()))
        ids.update(component_tax_ids)
        item['rule_ids'] = sorted(ids)
        item['tax_rule_ids'] = sorted(component_tax_ids)
        rule_ids.update(ids)
    rule_ids.update(all_tax_ids)

    account_gap_keys = [key for code in account_codes for key in _account_target_keys(code)]
    account_gaps = _gap_reasons(db, 'account', account_gap_keys)
    for item in components:
        if not item.get('rule_ids'):
            item['gap_reason'] = _component_gap_reason(
                str(item.get('account_code') or '').strip(), account_gaps)

    line_gap = _gap_reasons(db, 'report_line', [line_key]).get(line_key, '')
    return {'rule_ids': sorted(rule_ids), 'tax_rule_ids': sorted(all_tax_ids),
            'line_gap_reason': line_gap}
