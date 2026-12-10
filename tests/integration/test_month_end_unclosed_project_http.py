"""月结「未结转项目」提示的接口层验收（#168 第二片）。

判据本体在 tests/unit/test_month_end_unclosed_project.py（命令层）。本文件只补
**HTTP 契约这一层**：`POST /api/finance/month-close` 的两种形态都必须是真存在的——
未确认时 409 走既有确认通道 MONTH_END_CONFIRM_REQUIRED，确认后 200 且响应携带
提示项。前端和记账助手消费的是响应体，命令层绿不代表这两个入口拿得到提示。
"""
from datetime import datetime
from decimal import Decimal

import pytest

import models
from account_codes import PRODUCTION_COST
from enums import ProjectCostEntryType, ProjectStatus
from helpers import make_headers, field
from models_finance import AccountMove, AccountMoveLine, Ledger, LedgerAccount
from tests.factories import ensure_default_account
from tests.unit.test_engine_period_close import post_manual_move

PERIOD = "2026-06"
PROJECT_NAME = "联通园区弱电柜改造"


@pytest.fixture
def unclosed_ledger(db):
    """一个项目两笔归集行（587.00 + 1,500.00），4001 借方挂账 2,087.00，均未结转 6401。"""
    ensure_default_account(db, account_id=1)
    ledger = db.query(Ledger).filter(Ledger.code == "test").one()
    project = models.Project(account_id=1, name=PROJECT_NAME, status=ProjectStatus.ACTIVE)
    db.add(project)
    db.flush()
    for amount in ("587.00", "1500.00"):
        db.add(models.ProjectCostEntry(
            account_id=1, project_id=project.id,
            entry_type=ProjectCostEntryType.ISSUE_MATERIALS,
            amount_l1=Decimal(amount),
        ))
    post_manual_move(db, ledger.id, [
        (PRODUCTION_COST, Decimal("2087.00"), Decimal("0")),
    ], datetime(2026, 6, 20))
    db.commit()
    return db


def _production_cost_credit_total(db) -> Decimal:
    rows = (
        db.query(AccountMoveLine)
        .join(LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id)
        .filter(LedgerAccount.code == PRODUCTION_COST)
        .all()
    )
    return sum((line.credit_l2 or Decimal("0") for line in rows), Decimal("0")).quantize(
        Decimal("0.01"))


def test_month_end_http_blocks_until_confirmed_when_projects_unclosed(client, unclosed_ledger):
    """未确认时：409 + 既有确认通道错误码，提示带可核对数字，且没有任何写库。"""
    db = unclosed_ledger
    moves_before = db.query(AccountMove).count()

    response = client.post('/api/finance/month-close',
                           json={'period': PERIOD, 'require_confirm': True},
                           headers=make_headers())

    assert response.status_code == 409, response.text
    body = response.json()
    assert body['ok'] is False
    # 结构化错误在 dispatch 的 entity 包装里：前端与助手都从这里取 code 与提示
    error = field(body, "error")
    assert error['code'] == 'MONTH_END_CONFIRM_REQUIRED'
    assert error['action'] == 'user_confirm'
    assert error['data']['require_confirm'] is True
    assert error['data']['unclosed_projects']['total_unclosed'] == 2087.00
    assert error['data']['unclosed_projects']['production_cost_balance'] == 2087.00
    assert PROJECT_NAME in error['data']['user_message']
    assert '2,087.00' in error['data']['user_message']
    # 阻断发生在任何计提/结转写库之前
    db.expire_all()
    assert db.query(AccountMove).count() == moves_before


def test_month_end_http_completes_after_confirmation_without_project_transfer(
        client, unclosed_ledger):
    """确认后：200 完成月结，响应携带提示项，且没有生成任何贷记 4001 的结转分录。"""
    db = unclosed_ledger

    response = client.post('/api/finance/month-close',
                           json={'period': PERIOD, 'require_confirm': False},
                           headers=make_headers())

    assert response.status_code == 200, response.text
    body = response.json()
    assert body['ok'] is True
    result = body['entity']
    assert result['status'] == 'ok'
    unclosed = result['unclosed_projects']
    assert unclosed is not None
    assert unclosed['total_unclosed'] == 2087.00
    assert any('尚未结转到 6401 主营业务成本' in warning for warning in unclosed['warnings'])
    # 拍板红线：月结不自动结转项目成本——4001 累计贷方仍为 0，借方余额原样滞留存货类
    db.expire_all()
    assert _production_cost_credit_total(db) == Decimal('0.00')


# MonthClose.vue / FinancialReports.vue 实际读取的键。前端带 X-Operator: user，
# 不走 AI 网关的 {ok, entity} 信封，拿到的是 handler 透传的扁平结果 dict。
FRONTEND_READ_KEYS = ("curr_vat", "target_income_tax", "depreciation_count")


def test_month_close_response_contains_keys_read_by_pages(client, unclosed_ledger):
    """月结响应必须含页面读取的全部键，且没有信封 data（页面直接读顶层）。"""
    response = client.post('/api/finance/month-close',
                           json={'period': PERIOD, 'require_confirm': False},
                           headers={**make_headers(), 'X-Operator': 'user'})

    assert response.status_code == 200, response.text
    body = response.json()
    assert 'data' not in body, f'前端直接读顶层，实际键: {sorted(body)}'
    missing = [key for key in FRONTEND_READ_KEYS if key not in body]
    assert not missing, f'月结响应缺页面读取键 {missing}; 实际键: {sorted(body)}'
