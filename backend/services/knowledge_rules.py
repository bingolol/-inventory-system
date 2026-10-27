"""知识规则只读服务：查询、覆盖矩阵和按 rule_id 取展示元数据。"""
from sqlalchemy.orm import Session

from errors import BusinessError, ErrorCode
from knowledge.coverage import build_coverage, gaps_for_filters, gap_items
from knowledge.spec import (
    REPORT_TYPES, STATUS_ACTIVE, STATUS_DEPRECATED, STATUS_GAP, TAX_TYPES, scope_key,
)
from models_knowledge import KnowledgeRule
from schemas.knowledge_rules import KnowledgeRuleOut

RULE_PENDING = {
    'id': 'RULE-PENDING', 'requested_ids': [], 'title': '规则待补充',
    'source': '', 'source_clause': '', 'effective_period': '', 'status': 'missing',
    'gap_reason': '', 'conditions': {}, 'applies_to': {},
}


def rule_to_dict(row: KnowledgeRule) -> dict:
    """ORM → 只读响应；同名 JSON 字段由 Pydantic 自动映射。"""
    return KnowledgeRuleOut.model_validate(row).model_dump()


def _scope_of(row: KnowledgeRule) -> tuple:
    """取规则的唯一 scope 键。"""
    return (row.category, scope_key(row.applies_to or {}))


def _source_conflict(rows) -> None:
    """同 scope 多条 active 且来源不同则失败，不默认选一条。

    税种规则是同一 tax_type 下的一组子规则，不按 tax_type 强行合并；
    来源冲突只检查报表行和科目这种“一行一条”的 scope。
    """
    groups = {}
    for row in rows:
        if row.status != STATUS_ACTIVE or row.category not in ('report_line', 'account'):
            continue
        groups.setdefault(_scope_of(row), []).append(row)
    for key, group in groups.items():
        sources = {(row.source_doc, row.source_clause) for row in group}
        if len(group) > 1 and len(sources) > 1:
            detail = '; '.join(
                f'{row.rule_id}：{row.source_doc} / {row.source_clause}' for row in group
            )
            raise BusinessError(
                code=ErrorCode.KNOWLEDGE_RULE_SOURCE_CONFLICT,
                data={'details': detail, 'scope': dict(key[1]) if key[1] else {}},
            )


def _scope_siblings(db: Session, rows) -> list[KnowledgeRule]:
    """补全同 scope 的报表/科目规则，防止只引用一条时绕过来源冲突。"""
    keys = {_scope_of(row) for row in rows
            if row.category in ('report_line', 'account')}
    if not keys:
        return []
    all_rows = db.query(KnowledgeRule).filter(
        KnowledgeRule.category.in_(['report_line', 'account'])).all()
    return [row for row in all_rows if _scope_of(row) in keys]


def get_rule(db: Session, rule_id: str) -> dict:
    """按 rule_id 精确取规则；不存在抛 404，gap 规则正常返回。"""
    row = db.query(KnowledgeRule).filter(KnowledgeRule.rule_id == rule_id).first()
    if row is None:
        raise BusinessError(code=ErrorCode.KNOWLEDGE_RULE_NOT_FOUND,
                            data={'rule_id': rule_id})
    _source_conflict(_scope_siblings(db, [row]))
    return rule_to_dict(row)


def _parse_line_no(line_no):
    """把查询参数行次规范成正整数；非法值走业务错误码。"""
    if line_no is None:
        return None
    try:
        value = int(line_no)
    except (TypeError, ValueError):
        raise BusinessError(code=ErrorCode.KNOWLEDGE_RULE_INVALID,
                            data={'details': 'line_no 必须是正整数'})
    if value <= 0:
        raise BusinessError(code=ErrorCode.KNOWLEDGE_RULE_INVALID,
                            data={'details': 'line_no 必须是正整数'})
    return value


def _validate_filters(report_type, line_no, account_code, tax_type, business_scene) -> None:
    """校验过滤参数。"""
    if report_type is not None and report_type not in REPORT_TYPES:
        raise BusinessError(code=ErrorCode.KNOWLEDGE_RULE_INVALID,
                            data={'details': f'report_type 必须是 {REPORT_TYPES}'})
    if account_code is not None and not str(account_code).isdigit():
        raise BusinessError(code=ErrorCode.KNOWLEDGE_RULE_INVALID,
                            data={'details': 'account_code 必须是数字科目编码'})
    if tax_type is not None and tax_type not in TAX_TYPES:
        raise BusinessError(code=ErrorCode.KNOWLEDGE_RULE_INVALID,
                            data={'details': f'tax_type 必须是 {TAX_TYPES}'})
    if business_scene is not None and not str(business_scene).strip():
        raise BusinessError(code=ErrorCode.KNOWLEDGE_RULE_INVALID,
                            data={'details': 'business_scene 不能为空'})


def _matches(row: KnowledgeRule, report_type, line_no, account_code, tax_type,
             business_scene) -> bool:
    """过滤字段按原值精确比较，不做前导零等宽松归一。"""
    applies = row.applies_to or {}
    if report_type is not None and applies.get('report_type') != report_type:
        return False
    if line_no is not None and applies.get('line_no') != line_no:
        return False
    if account_code is not None and str(applies.get('account_code')) != str(account_code):
        return False
    if tax_type is not None and applies.get('tax_type') != tax_type:
        return False
    if business_scene is not None and applies.get('business_scene') != business_scene:
        return False
    return True


def list_rules(db: Session, *, report_type=None, line_no=None, account_code=None,
               tax_type=None, business_scene=None) -> dict:
    """过滤列表；没有匹配规则时返回显式 gap，不返回空对象。"""
    line_no = _parse_line_no(line_no)
    _validate_filters(report_type, line_no, account_code, tax_type, business_scene)
    rows = db.query(KnowledgeRule).all()
    matched = [
        row for row in rows
        if row.status != STATUS_DEPRECATED
        and _matches(row, report_type, line_no, account_code, tax_type, business_scene)
    ]
    _source_conflict(_scope_siblings(db, matched))
    items = sorted((rule_to_dict(row) for row in matched), key=lambda item: item['rule_id'])
    gaps = []
    if not items:
        gaps = gaps_for_filters(
            build_coverage(rows), report_type=report_type, line_no=line_no,
            account_code=account_code, tax_type=tax_type, business_scene=business_scene,
        )
    return {'items': items, 'total': len(items), 'gaps': gaps}


def coverage(db: Session) -> dict:
    """返回覆盖矩阵。"""
    return build_coverage(db.query(KnowledgeRule).all())


def gaps(db: Session) -> dict:
    """返回所有显式 gap 与 missing 项。"""
    report = coverage(db)
    items = gap_items(report)
    return {'items': items, 'total': len(items), 'summary': report['summary']}


def describe_rule_refs(db: Session, rule_ids) -> list[dict]:
    """给报表下钻/说明草稿用的规则元数据；缺失或 gap 统一显示“规则待补充”。"""
    ids = []
    for rule_id in rule_ids or []:
        rule_id = str(rule_id).strip()
        if rule_id and rule_id not in ids:
            ids.append(rule_id)
    if not ids:
        return [dict(RULE_PENDING)]

    rows = db.query(KnowledgeRule).filter(KnowledgeRule.rule_id.in_(ids)).all()
    by_id = {row.rule_id: row for row in rows}
    _source_conflict(_scope_siblings(db, rows))

    refs = []
    missing = []
    for rule_id in ids:
        row = by_id.get(rule_id)
        if row is None or row.status == STATUS_DEPRECATED:
            missing.append(rule_id)
            continue
        ref = {
            'id': rule_id,
            'title': row.title if row.status == STATUS_ACTIVE else '规则待补充',
            'source': (f'{row.source_doc}；{row.source_clause}'
                       if row.status == STATUS_ACTIVE else row.source_doc),
            'source_clause': row.source_clause,
            'effective_period': f'{row.effective_from} 至 {row.effective_to or "今"}',
            'status': row.status,
            'gap_reason': row.gap_reason,
            'conditions': row.conditions or {},
            'applies_to': row.applies_to or {},
        }
        if row.status == STATUS_GAP:
            ref['title'] = '规则待补充'
        refs.append(ref)
    if missing:
        pending = dict(RULE_PENDING)
        pending['requested_ids'] = missing
        refs.append(pending)
    return refs or [dict(RULE_PENDING)]
