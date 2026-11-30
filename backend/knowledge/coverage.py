"""覆盖矩阵：报表行 × 科目 × 税种 × 业务场景 × 交易场景，按目标期末解析规则版本。"""
from __future__ import annotations

from knowledge.resolver import RuleVersionConflict, resolve_target
from knowledge.targets import expected_targets

STATUS_ACTIVE = 'active'
STATUS_GAP = 'gap'
STATUS_WAIVED = 'waived'
STATUS_PENDING = 'pending'
STATUS_MISSING = 'missing'
STATUS_CONFLICT = 'conflict'


def _gap_index(gaps, account_id: int | None) -> dict:
    """建立目标到缺口的索引；ledger 缺口覆盖同目标的 global 缺口。"""
    index = {}
    for gap in gaps:
        if gap.scope == 'ledger' and gap.account_id != account_id:
            continue
        key = (gap.target_type, gap.target_key)
        current = index.get(key)
        if current is None or (gap.scope == 'ledger' and current.scope != 'ledger'):
            index[key] = gap
    return index


def _has_source(record) -> bool:
    """规则版本是否有至少一条可展示来源。"""
    return bool(record.sources) and any(
        source.document_no or source.url or source.title for source in record.sources)


def _item(target: dict, records, gap, as_of, account_id: int | None) -> dict:
    """解析一个目标的规则版本并给出覆盖状态。"""
    pending_rule_ids = []
    try:
        resolved = resolve_target(records, target['target_type'], target['target_key'],
                                  as_of=as_of, account_id=account_id)
    except RuleVersionConflict as exc:
        return {
            **target, 'status': STATUS_CONFLICT, 'rule_ids': [], 'rule_id': None,
            'version': None,
            'pending_rule_ids': pending_rule_ids, 'effective_from': None, 'effective_to': None,
            'source_title': '', 'document_no': '', 'url': '', 'review_date': '',
            'gap_reason': str(exc),
        }

    active = [record for record in resolved
              if record.rule.status in (STATUS_ACTIVE, 'superseded')]
    verified = [
        record for record in active
        if record.rule.verification_status == 'verified' and _has_source(record)
    ]
    pending_rule_ids = [
        record.rule.rule_id for record in active
        if record.rule.verification_status != 'verified' or not _has_source(record)
    ]
    if verified:
        primaries = [source for source in verified[0].sources if source.is_primary]
        if len(primaries) > 1 or not primaries:
            return {
                **target, 'status': STATUS_CONFLICT, 'rule_ids': [r.rule.rule_id for r in verified],
                'rule_id': verified[0].rule.rule_id, 'version': verified[0].rule.version,
                'pending_rule_ids': pending_rule_ids,
                'effective_from': verified[0].rule.effective_from,
                'effective_to': verified[0].rule.effective_to,
                'source_title': '', 'document_no': '', 'url': '', 'review_date': '',
                'gap_reason': '规则版本的来源主记录不唯一或缺失',
            }
        primary = primaries[0]
        return {
            **target, 'status': STATUS_ACTIVE,
            'rule_ids': [record.rule.rule_id for record in verified],
            'pending_rule_ids': pending_rule_ids,
            'rule_id': verified[0].rule.rule_id,
            'version': verified[0].rule.version,
            'effective_from': verified[0].rule.effective_from,
            'effective_to': verified[0].rule.effective_to,
            'source_title': primary.title if primary else '',
            'document_no': primary.document_no if primary else '',
            'url': primary.url if primary else '',
            'review_date': primary.review_date if primary else '',
            'gap_reason': '',
        }
    if active:
        reason = '规则存在但待核实或缺少可核验来源'
        return {
            **target, 'status': STATUS_PENDING,
            'rule_ids': [record.rule.rule_id for record in active],
            'pending_rule_ids': pending_rule_ids,
            'rule_id': active[0].rule.rule_id, 'version': active[0].rule.version,
            'effective_from': active[0].rule.effective_from,
            'effective_to': active[0].rule.effective_to,
            'source_title': '', 'document_no': '', 'url': '', 'review_date': '',
            'gap_reason': reason,
        }
    if gap is not None:
        return {
            **target, 'status': gap.status,
            'rule_ids': [], 'rule_id': None, 'version': None,
            'pending_rule_ids': pending_rule_ids,
            'effective_from': None, 'effective_to': None,
            'source_title': '', 'document_no': '', 'url': '', 'review_date': '',
            'gap_reason': gap.reason,
        }
    return {
        **target, 'status': STATUS_MISSING,
        'rule_ids': [], 'rule_id': None, 'version': None,
        'effective_from': None, 'effective_to': None,
        'source_title': '', 'document_no': '', 'url': '', 'review_date': '',
        'gap_reason': '没有 active 规则或显式缺口',
    }


def _counts(items: list[dict]) -> dict:
    """统计 active/gap/pending/missing/conflict 与规则级 pending。"""
    pending_ids = {
        rule_id for item in items for rule_id in item.get('pending_rule_ids', [])
    }
    return {
        'total': len(items),
        'active': sum(1 for item in items if item['status'] == STATUS_ACTIVE),
        'gaps': sum(1 for item in items
                    if item['status'] in (STATUS_GAP, STATUS_WAIVED, STATUS_PENDING,
                                          STATUS_MISSING, STATUS_CONFLICT)),
        'gap': sum(1 for item in items
                   if item['status'] in (STATUS_GAP, STATUS_WAIVED)),
        'waived': sum(1 for item in items if item['status'] == STATUS_WAIVED),
        'pending': sum(1 for item in items if item['status'] == STATUS_PENDING),
        'pending_rules': len(pending_ids),
        'pending_targets': sum(
            1 for item in items
            if item['status'] == STATUS_ACTIVE and item.get('pending_rule_ids')
        ),
        'missing': sum(1 for item in items if item['status'] == STATUS_MISSING),
        'conflicts': sum(1 for item in items if item['status'] == STATUS_CONFLICT),
    }


def build_coverage(records, gaps, as_of=None, account_id=None) -> dict:
    """生成覆盖矩阵；records 来自 resolver.load_records，gaps 来自 knowledge_rule_gaps。"""
    gap_index = _gap_index(gaps, account_id)
    all_targets = expected_targets()
    report_types = ('balance_sheet', 'income_statement', 'cash_flow_statement')
    reports = {}
    for report_type in report_types:
        items = [
            _item(target, records, gap_index.get((target['target_type'], target['target_key'])),
                  as_of, account_id)
            for target in all_targets
            if target['target_type'] == 'report_line'
            and target['target_key'].startswith(f'{report_type}:')
        ]
        reports[report_type] = {**_counts(items), 'items': items}
    account_items = [
        _item(target, records, gap_index.get((target['target_type'], target['target_key'])),
              as_of, account_id)
        for target in all_targets if target['target_type'] == 'account'
    ]
    tax_items = [
        _item(target, records, gap_index.get((target['target_type'], target['target_key'])),
              as_of, account_id)
        for target in all_targets if target['target_type'] == 'tax_type'
    ]
    scene_items = [
        _item(target, records, gap_index.get((target['target_type'], target['target_key'])),
              as_of, account_id)
        for target in all_targets if target['target_type'] == 'business_scene'
    ]
    transaction_items = [
        _item(target, records, gap_index.get((target['target_type'], target['target_key'])),
              as_of, account_id)
        for target in all_targets if target['target_type'] == 'transaction_scene'
    ]
    summary = _counts(
        [item for group in reports.values() for item in group['items']]
        + account_items + tax_items + scene_items + transaction_items
    )
    return {
        'reports': reports,
        'accounts': {**_counts(account_items), 'items': account_items},
        'taxes': {**_counts(tax_items), 'items': tax_items},
        'business_scenes': {**_counts(scene_items), 'items': scene_items},
        'transaction_scenes': {**_counts(transaction_items), 'items': transaction_items},
        'summary': summary,
    }


def gap_items(coverage) -> list[dict]:
    """所有非 active 的覆盖项，含显式缺口、待核实和 missing。"""
    items = []
    for group in coverage['reports'].values():
        items.extend(item for item in group['items'] if item['status'] != STATUS_ACTIVE)
    for group_name in ('accounts', 'taxes', 'business_scenes', 'transaction_scenes'):
        items.extend(item for item in coverage[group_name]['items']
                     if item['status'] != STATUS_ACTIVE)
    return items


def pending_rule_items(coverage) -> list[dict]:
    """active 目标下仍有 pending 规则的明细，不把目标降级。"""
    items = []
    groups = list(coverage['reports'].values()) + [
        coverage['accounts'], coverage['taxes'], coverage['business_scenes'],
        coverage['transaction_scenes'],
    ]
    for group in groups:
        for item in group['items']:
            pending_ids = item.get('pending_rule_ids') or []
            if item['status'] != STATUS_ACTIVE or not pending_ids:
                continue
            items.append({
                'target_type': item['target_type'],
                'target_key': item['target_key'],
                'label': item.get('label', ''),
                'rule_id': item.get('rule_id'),
                'pending_rule_ids': pending_ids,
                'pending_count': len(pending_ids),
            })
    return items


def validate_coverage(coverage) -> list[str]:
    """覆盖矩阵必须没有 missing/conflict；pending/gap 是显式状态。"""
    problems = []
    if coverage['summary']['missing']:
        problems.append(f'覆盖矩阵有 {coverage["summary"]["missing"]} 个 missing 目标')
    if coverage['summary']['conflicts']:
        problems.append(f'覆盖矩阵有 {coverage["summary"]["conflicts"]} 个版本冲突')
    for group_name in ('reports', 'accounts', 'taxes', 'business_scenes',
                       'transaction_scenes'):
        group = coverage[group_name]
        if isinstance(group, dict) and 'items' in group:
            groups = [group]
        else:
            groups = list(group.values())
        for sub in groups:
            for item in sub['items']:
                if item['status'] == STATUS_ACTIVE and not item['rule_ids']:
                    problems.append(f'{item["target_type"]}:{item["target_key"]} active 无规则')
    return problems
