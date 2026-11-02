"""关闭 active 版本时按「学习卡只挂 active 版本」约定摘卡的放行边界（#173 seed 护栏）。

护栏只放行 status/effective_to/learning_card 三项差异，正文、来源、示例一律继续拦截；
约定本体钉在 tests/unit/test_knowledge_rules_37.py（非 active 版本不得带学习卡）。
"""
from dataclasses import replace

import pytest

from knowledge.seed import apply_catalog, check_catalog
from knowledge.spec import Catalog, CatalogError
from models_knowledge import KnowledgeRule

RULE_ID = 'ACC-GL-2241'
CLOSE_DATE = '2026-10-30'


def _catalog_replacing(catalog, key, **changes) -> Catalog:
    """把目录里某个版本按 changes 改写后组成新目录，其余版本原样保留。"""
    return Catalog(
        rules=[replace(item, **changes) if item.key == key else item
               for item in catalog.rules],
        gaps=catalog.gaps,
    )


def _seeded_card_rule(db, catalog):
    """取现役目录里一条 active 且带学习卡的单版本规则，并把库先种成该形态。"""
    spec = next(item for item in catalog.rules if item.rule_id == RULE_ID)
    assert spec.version == 1
    assert spec.status == 'active'
    assert spec.learning_card
    apply_catalog(db, catalog)
    db.commit()
    row = db.query(KnowledgeRule).filter_by(rule_id=RULE_ID, version=1).one()
    assert row.status == 'active' and row.learning_card == spec.learning_card
    return spec, row


def test_closing_active_version_without_card_releases_and_removes_card(db, catalog):
    """放行形态：active 带卡 + 目录关闭该版本且不写卡 → 关闭成功、卡被摘、日期落地。"""
    spec, row = _seeded_card_rule(db, catalog)
    closing = _catalog_replacing(
        catalog, spec.key, status='superseded', effective_to=CLOSE_DATE,
        learning_card=None,
    )

    counts = apply_catalog(db, closing)
    db.commit()
    assert counts['updated'] == 1
    assert counts['inserted'] == 0

    db.refresh(row)
    assert row.status == 'superseded'
    assert row.effective_to == CLOSE_DATE
    assert row.learning_card is None
    assert row.body == spec.body
    assert check_catalog(db, closing) == []


def test_closing_active_version_with_different_card_is_rejected(db, catalog):
    """仍然要拦：关闭同时改写学习卡内容——卡是版本内容，不在放行三项之内。"""
    spec, row = _seeded_card_rule(db, catalog)
    changed_card = {**spec.learning_card, 'definition': '改写后的学习卡定义'}
    closing = _catalog_replacing(
        catalog, spec.key, status='superseded', effective_to=CLOSE_DATE,
        learning_card=changed_card,
    )

    with pytest.raises(CatalogError, match='禁止覆盖'):
        apply_catalog(db, closing)
    db.rollback()

    db.refresh(row)
    assert row.status == 'active'
    assert row.learning_card == spec.learning_card


def test_removing_card_while_version_stays_active_is_rejected(db, catalog):
    """仍然要拦：版本保持 active 却删掉学习卡，不能借关闭之名摘卡。"""
    spec, row = _seeded_card_rule(db, catalog)
    strip_card = _catalog_replacing(catalog, spec.key, learning_card=None)

    with pytest.raises(CatalogError, match='禁止覆盖'):
        apply_catalog(db, strip_card)
    db.rollback()

    db.refresh(row)
    assert row.status == 'active'
    assert row.learning_card == spec.learning_card


def test_closing_active_version_with_body_change_is_rejected(db, catalog):
    """仍然要拦：关闭时正文也被改写，差异超出放行三项。"""
    spec, row = _seeded_card_rule(db, catalog)
    closing = _catalog_replacing(
        catalog, spec.key, status='superseded', effective_to=CLOSE_DATE,
        learning_card=None, body=spec.body + ' 历史正文被改写。',
    )

    with pytest.raises(CatalogError, match='禁止覆盖'):
        apply_catalog(db, closing)
    db.rollback()

    db.refresh(row)
    assert row.status == 'active'
    assert row.body == spec.body
