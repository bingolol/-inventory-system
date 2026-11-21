"""74be3b76^ 冻结基线升级到现役目录的回归（#173 真实账本形态）。

全新播种的库测不出历史不可覆盖问题：真实账本里 `ACC-GL-4001 v1`/`ACC-GL-4101 v1`
是带学习卡的 active 版本，`ACC-GL-6711 v1` 还是改写前的旧正文旧来源。本用例把
74be3b76^ 那次提交的整份 `backend/data/knowledge_rules/**` 冻结在
`tests/fixtures/knowledge_rules_74be3b76/`，先按旧目录播种，再套现役目录升级。
"""
import shutil
import tempfile
from pathlib import Path

import yaml

from knowledge.seed import apply_catalog, check_catalog
from knowledge.spec import Catalog, load_catalog
from models_knowledge import KnowledgeRule

BASELINE_DIR = Path(__file__).resolve().parents[1] / 'fixtures' / 'knowledge_rules_74be3b76'

# 冻结基线要按现役目标集补的显式缺口：#164 把资本公积/盈余公积迁到 3002/3101，
# 旧基线里没有这两条规则；同批 #168 把「在产品」借用的 1402 从科目表移除，
# 旧基线那条 1402 缺口在现役目标集下已不合法，按既有基线做法一并调整。
ADDED_BASELINE_GAPS = (('account', '3002'), ('account', '3101'))
REMOVED_BASELINE_GAPS = (('account', '1402'),)


def _source_tuples(row) -> list[tuple]:
    """规则版本来源的可比较元组列表。"""
    return sorted(
        (source.source_type, source.title, source.document_no, source.url,
         source.publish_date, source.review_date, source.excerpt,
         bool(source.is_primary)) for source in row.sources)


def _load_baseline() -> Catalog:
    """把冻结基线复制到临时目录并按现役目标集调整缺口后加载。"""
    with tempfile.TemporaryDirectory() as tmp:
        target = Path(tmp) / 'knowledge_rules'
        shutil.copytree(BASELINE_DIR, target)
        gaps_path = target / 'gaps.yaml'
        gaps = yaml.safe_load(gaps_path.read_text(encoding='utf-8'))['gaps']
        gaps = [gap for gap in gaps
                if (gap['target_type'], gap['target_key']) not in REMOVED_BASELINE_GAPS]
        gaps.extend({
            'target_type': target_type, 'target_key': target_key,
            'reason': f'74be3b76 冻结基线无 {target_type} {target_key} 规则',
            'scope': 'global', 'status': 'waived', 'source_note': '历史基线 fixture',
        } for target_type, target_key in ADDED_BASELINE_GAPS)
        gaps_path.write_text(
            yaml.safe_dump({'gaps': gaps}, allow_unicode=True, sort_keys=False),
            encoding='utf-8')
        return load_catalog(target)


def test_baseline_is_frozen_in_real_ledger_shape():
    """冻结基线必须保持真实账本形态：active 版本带学习卡、6711 是改写前旧正文旧来源。"""
    baseline = _load_baseline()
    assert len(baseline.rules) == 214
    assert len(baseline.gaps) == 35
    assert sum(1 for rule in baseline.rules if rule.learning_card) == 181

    for rule_id, title in (('ACC-GL-4001', '科目4001 资本公积'),
                           ('ACC-GL-4101', '科目4101 盈余公积')):
        rule = next(item for item in baseline.rules
                    if item.rule_id == rule_id and item.version == 1)
        assert (rule.status, rule.effective_to, rule.title) == ('active', None, title)
        assert rule.learning_card

    old = next(item for item in baseline.rules
               if item.rule_id == 'ACC-GL-6711' and item.version == 1)
    assert (old.status, old.effective_to, old.title) == ('active', None, '科目6711 资产处置损失')
    assert '资产处置损失' in old.body
    assert '税收滞纳金' not in old.body
    assert old.learning_card
    assert [source.excerpt for source in old.sources] == [
        '系统科目表 6711 资产处置损失（backend/finance_integration.py CHART_OF_ACCOUNTS）',
        '系统科目表 6711 资产处置损失（backend/finance_integration.py CHART_OF_ACCOUNTS）',
    ]


def test_apply_over_74be3b76_baseline_closes_cards_without_rewriting_history(db, catalog):
    """旧库升级：带卡 active 版本按约定摘卡关闭，6711 拆成 v1 superseded + v2 active，历史正文不改写。"""
    baseline = _load_baseline()
    apply_catalog(db, baseline)
    db.commit()
    assert db.query(KnowledgeRule).count() == 214
    assert check_catalog(db, baseline) == []

    old_6711 = next(item for item in baseline.rules
                    if item.rule_id == 'ACC-GL-6711' and item.version == 1)
    before = {(row.rule_id, row.version): (row.body, row.title, _source_tuples(row))
              for row in db.query(KnowledgeRule).all()}
    baseline_6711_sources = before[('ACC-GL-6711', 1)][2]
    assert baseline_6711_sources == sorted(
        (source.source_type, source.title, source.document_no, source.url,
         source.publish_date, source.review_date, source.excerpt,
         bool(source.is_primary)) for source in old_6711.sources)

    counts = apply_catalog(db, catalog)
    db.commit()
    assert counts == {
        'inserted': 79, 'updated': 73, 'unchanged': 141,
        'gaps_inserted': 0, 'gaps_updated': 1, 'gaps_unchanged': 31,
        'gaps_deleted': 3,
    }
    assert check_catalog(db, catalog) == []

    rows = {(row.rule_id, row.version): row for row in db.query(KnowledgeRule).all()}
    rewritten = sorted(
        key for key, (body, title, sources) in before.items()
        if key in rows and (rows[key].body, rows[key].title, _source_tuples(rows[key]))
        != (body, title, sources))
    assert rewritten == []

    v1 = rows[('ACC-GL-6711', 1)]
    assert (v1.status, v1.effective_to, v1.learning_card) == (
        'superseded', '2026-10-30', None)
    assert _source_tuples(v1) == baseline_6711_sources
    assert '资产处置损失' in v1.body

    # 6711 的当前 active 是 v3（#336 来源修正版本）；v2 在 2026-11-21 被关闭摘卡。
    v2 = rows[('ACC-GL-6711', 2)]
    assert (v2.status, v2.effective_from, v2.effective_to, v2.supersedes_id) == (
        'superseded', '2026-10-31', '2026-11-21', v1.id)
    assert '税收滞纳金' in v2.body
    assert v2.learning_card is None
    v3 = rows[('ACC-GL-6711', 3)]
    assert (v3.status, v3.effective_from, v3.supersedes_id) == (
        'active', '2026-11-22', v2.id)
    assert '税收滞纳金' in v3.body
    assert v3.learning_card

    for rule_id in ('ACC-GL-4001', 'ACC-GL-4101'):
        closed = rows[(rule_id, 1)]
        assert (closed.status, closed.effective_to, closed.learning_card) == (
            'superseded', '2026-11-01', None)

    # 4001 的当前 active 是 v3（#336 来源修正版本）；v2 在 2026-11-21 被关闭摘卡。
    v2_4001 = rows[('ACC-GL-4001', 2)]
    assert (v2_4001.status, v2_4001.effective_from, v2_4001.effective_to) == (
        'superseded', '2026-11-02', '2026-11-21')
    assert '生产成本' in v2_4001.body
    assert '资本公积' not in v2_4001.title
    assert v2_4001.learning_card is None
    v3_4001 = rows[('ACC-GL-4001', 3)]
    assert (v3_4001.status, v3_4001.effective_from, v3_4001.supersedes_id) == (
        'active', '2026-11-22', v2_4001.id)
    assert '生产成本' in v3_4001.body
    assert v3_4001.learning_card

    again = apply_catalog(db, catalog)
    db.commit()
    assert again == {
        'inserted': 0, 'updated': 0, 'unchanged': 293,
        'gaps_inserted': 0, 'gaps_updated': 0, 'gaps_unchanged': 32,
        'gaps_deleted': 0,
    }
