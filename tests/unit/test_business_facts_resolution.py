"""事实状态合并：推导优先、人工记录带来源、冲突显示待核对。"""
from datetime import datetime
from types import SimpleNamespace

from services.business_facts import resolve_fact


def record(value, confirmed=True):
    return SimpleNamespace(value=value, source_type='user_statement', source_detail='虚构用户口述',
                           confirmed=confirmed, updated_at=datetime(2026, 10, 26, 10, 0))


def test_derived_only_keeps_basis():
    item = resolve_fact('reimbursement', {'value': '未报销', 'basis': '按垫付偿还记录推导：已偿还 0 元'}, None)
    assert item['value'] == '未报销'
    assert item['source'] == 'derived'
    assert item['basis'] == '按垫付偿还记录推导：已偿还 0 元'


def test_reserved_usage_is_compatible_with_stock():
    item = resolve_fact('usage', {'value': '在库', 'basis': '净数量 2 件'}, record('备用'))
    assert item['value'] == '备用'
    assert item['source'] == 'recorded'
    assert item['conflict'] is False
    assert item['basis'] == '净数量 2 件'


def test_conflicting_usage_stays_pending_review_without_merging():
    item = resolve_fact('usage', {'value': '在库', 'basis': '净数量 2 件'}, record('已领用'))
    assert item['value'] == '待核对'
    assert item['source'] == 'conflict'
    assert item['recorded']['value'] == '已领用'
    assert item['derived']['value'] == '在库'
    assert item['confirmed'] is True


def test_reimbursement_mismatch_is_conflict_and_unknown_is_none():
    item = resolve_fact('reimbursement', {'value': '未报销', 'basis': '无还款记录'}, record('已报销'))
    assert item['value'] == '待核对'
    assert item['conflict'] is True
    assert resolve_fact('usage', None, None) is None
