"""月结预检 HTTP 层验收（P0-3 只读 preview + P1-2 两套校验分离回归）。

判据本体在 tests/unit/test_month_end_preview.py（命令层）。本文件补：
  - **HTTP 契约**：GET /api/finance/month-close/preview 200 可读、can_close 语义、
    待核/阻断不伪装通过；
  - **只读回归（票面回归#5）**：preview 前后逐表断言无变化——account_moves 行数
    与凭证源类型集合、ledger_accounts 余额、折旧/摊销凭证数、project 及项目成本
    状态、业务确认记录（business_facts）、BankReconciliation 状态、操作日志；
  - **P1-2 回归（票面回归#8）**：确认月结后无 6401 结转凭证、无用工性质变更，
    LaborEngagement.PENDING 行仍被人工结转拒绝；
  - **CLI 同构**：scripts.month_close_precheck 输出与端点同一形状；
  - **展示状态与执行权限分离**：未建调节表显示未对账但不阻断、已确认显示已对账、
    读取失败显示不可用；closed_state 取 is_period_closed 唯一判据；待核事项只读汇总。
"""
import importlib.util
import json
from pathlib import Path
from decimal import Decimal

import models
import models_bank
from models_facts import BusinessFactRecord
from models_finance import (
    AccountMove, AccountMoveLine, LedgerAccount, LedgerAccountBalance,
)
from operation_result import EntityType

# CLI 在仓库根 scripts/（backend/scripts 在分层契约的服务层，不得 import 命令层），
# 且根 scripts 与 backend/scripts 同名冲突，按文件路径加载。
_CLI_PATH = Path(__file__).resolve().parents[2] / "scripts" / "month_close_precheck.py"
_cli_spec = importlib.util.spec_from_file_location("month_close_precheck_cli", _CLI_PATH)
cli_main = importlib.util.module_from_spec(_cli_spec)
_cli_spec.loader.exec_module(cli_main)
cli_main = cli_main.main

PERIOD = "2026-06"
HEADERS = {"X-Account-ID": "1", "X-Operator": "user"}
PENDING = "用工性质待核"
LABOR_EVIDENCE = "bigboss 口述：与联通项目有关，临时工按次结算；用工关系待进一步确认"

EXPECTED_KEYS = {
    "period", "account_id", "readonly", "can_close", "blockers", "qualification",
    "projected_income_tax", "projected_pnl_carry", "unclosed_projects",
    "bank_reconciliation", "closed_state", "pending_items", "sources",
}


def _error(response):
    body = response.json()
    return body.get("error") or body.get("entity", {}).get("error", {})


def _project(client, name) -> int:
    response = client.post('/api/projects', json={
        'name': name, 'status': 'active'}, headers=HEADERS)
    assert response.status_code == 200, response.text
    return response.json()['data']['id']


def _advance(client, amount='200.00') -> dict:
    """个人垫付（借 4001 生产成本/贷 2241 其他应付款），P1-2 真实事项形状。"""
    response = client.post('/api/personal-advances', json={
        'advancer_name': '陈洪亮',
        'amount': amount,
        'advance_date': '2026-06-07',
        'debit_account_code': '4001',
        'description': '临时工费用（用工性质待核）',
    }, headers=HEADERS)
    assert response.status_code == 200, response.text
    body = response.json()
    return {'id': body['entity_id'], 'advance_no': body['data']['advance_no']}


def _link_labor(client, project_id, advance_id) -> int:
    payload = {
        'project_id': project_id,
        'entry_type': 'labor',
        'personal_advance_id': advance_id,
        'entry_date': '2026-06-07',
        'withholding_tax_amount': '0.00',
        'labor_engagement': PENDING,
        'labor_evidence_source': 'user_statement',
        'labor_evidence_detail': LABOR_EVIDENCE,
        'notes': '200 元临时工，用工性质待核',
    }
    response = client.post('/api/projects/cost-entries', json=payload, headers=HEADERS)
    assert response.status_code == 200, response.text
    return response.json()['entity_id']


def _outsource_entry(client, project_id, amount='2087.00') -> int:
    """外包归集行（挂应付不付款）：借 4001，月结前置判据的未结转行。"""
    response = client.post('/api/projects/cost-entries', json={
        'project_id': project_id, 'entry_type': 'outsource_services',
        'amount': amount, 'entry_date': '2026-06-10', 'channel': 'payable',
        'withholding_tax_amount': '0.00',
    }, headers=HEADERS)
    assert response.status_code == 200, response.text
    return response.json()['entity_id']


def _labor_fact(db, entry_id):
    return db.query(BusinessFactRecord).filter_by(
        subject_type=EntityType.PROJECT_COST_ENTRY.value,
        subject_id=entry_id, fact_kind='labor_engagement').one()


def _snapshot(db):
    """逐表快照：preview 前后必须完全一致（只读红线，票面回归#5）。"""
    lines = db.query(AccountMoveLine).all()
    moves = db.query(AccountMove).all()
    return {
        "move_count": len(moves),
        "move_source_types": sorted({m.source_type for m in moves if m.source_type}),
        # 折旧/摊销凭证数（按 source_type 计数，preview 不得新增）
        "depreciation_moves": sum(1 for m in moves if m.source_type == "depreciation"),
        "amortization_moves": sum(1 for m in moves if m.source_type == "amortization"),
        "line_count": len(lines),
        "line_debit_sum": sum((ln.debit_l2 or Decimal("0") for ln in lines), Decimal("0")),
        "line_credit_sum": sum((ln.credit_l2 or Decimal("0") for ln in lines), Decimal("0")),
        "ledger_balance_sum": sum(
            (b.balance_l4 or Decimal("0") for b in db.query(LedgerAccountBalance)),
            Decimal("0")),
        "projects": [(p.id, p.name, p.status) for p in db.query(models.Project)],
        "entries": [(e.id, e.project_id, e.entry_type, str(e.amount_l1),
                     e.source_type, e.source_id)
                    for e in db.query(models.ProjectCostEntry)],
        "transfers": db.query(models.ProjectCostTransfer).count(),
        "business_facts": [(f.id, f.subject_id, f.fact_kind, f.value)
                           for f in db.query(BusinessFactRecord)],
        "bank_recs": [(r.id, r.period, r.status)
                      for r in db.query(models_bank.BankReconciliation)],
        "op_logs": db.query(models.OperationLog).count(),
    }


class TestPreviewHttpContract:
    def test_preview_clean_state_can_close(self, db, client):
        """干净账态（资格已确认、无阻断）：200 + can_close=True + 全键齐。"""
        response = client.get(f'/api/finance/month-close/preview?period={PERIOD}',
                              headers=HEADERS)
        assert response.status_code == 200, response.text
        body = response.json()
        assert EXPECTED_KEYS <= set(body)
        assert body["readonly"] is True
        assert body["period"] == PERIOD
        assert body["blockers"] == []
        assert body["can_close"] is True
        assert body["qualification"]["status"] == "confirmed"
        assert body["projected_income_tax"]["postable"] is True

    def test_preview_pending_qualification_not_masked(self, db, client):
        """资格仍待核；本账态零差额不把不存在的计提/冲回变成阻断。"""
        from tests.factories import clear_qualification_facts
        clear_qualification_facts(db, 1)
        before = _snapshot(db)
        response = client.get(f'/api/finance/month-close/preview?period={PERIOD}',
                              headers=HEADERS)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["can_close"] is True
        assert body["qualification"]["status"] == "unconfirmed"
        assert body["qualification"]["small_micro_unconfirmed"] is True
        assert set(body["qualification"]["missing_fields"]) == \
            {"从业人数", "资产总额", "行业限制判定"}
        assert body["projected_income_tax"]["delta"] == 0
        assert body["projected_income_tax"]["postable"] is True
        assert not any(b["code"] == "INCOME_TAX_QUALIFICATION_PENDING" for b in body["blockers"])
        db.expire_all()
        assert _snapshot(db) == before

    def test_preview_bank_unconfirmed_blocker(self, db, client):
        """③银行对账未确认 → 阻断项，can_close=False。"""
        ba = models.BankAccount(account_id=1, bank_name="工商银行",
                                account_number="622200002", balance_l4=Decimal("0"))
        db.add(ba)
        db.flush()
        db.add(models_bank.BankReconciliation(
            bank_account_id=ba.id, account_id=1, period=PERIOD, status="matching"))
        db.commit()

        response = client.get(f'/api/finance/month-close/preview?period={PERIOD}',
                              headers=HEADERS)

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["can_close"] is False
        assert body["bank_reconciliation"]["all_confirmed"] is False
        blocker = next(b for b in body["blockers"] if "银行对账" in b["message"])
        assert blocker["code"] == "VALIDATION_ERROR"
        assert "工商银行" in blocker["message"] and "matching" in blocker["message"]

    def test_preview_unclosed_projects_blocker_and_shape(self, db, client):
        """④未结转项目 → 阻断项，unclosed_projects 形态与命令层函数一致。"""
        project_id = _project(client, "联通园区弱电柜改造")
        _outsource_entry(client, project_id, "587.00")
        _outsource_entry(client, project_id, "1500.00")

        response = client.get(f'/api/finance/month-close/preview?period={PERIOD}',
                              headers=HEADERS)

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["can_close"] is False
        blocker = next(b for b in body["blockers"]
                       if b["code"] == "MONTH_END_CONFIRM_REQUIRED")
        assert "collect_unclosed_project_costs" in blocker["source"]
        unclosed = body["unclosed_projects"]
        assert unclosed["total_unclosed"] == 2087.00
        assert unclosed["production_cost_balance"] == 2087.00
        assert set(unclosed["items"][0]) == {
            "project_id", "project_name", "entry_count", "unclosed_amount"}

    def test_preview_invalid_period_rejected(self, client):
        """period 校验与 POST body 同一口径：非法格式 422。"""
        response = client.get('/api/finance/month-close/preview?period=2026-13',
                              headers=HEADERS)
        assert response.status_code == 422, response.text


class TestQualificationPreviewExecuteConsistency:
    """实际执行的写入回归独立建账，不污染共享HTTP读契约夹具。"""

    def test_preview_pending_qualification_zero_delta_matches_execute(self, db, client, fresh_tables):
        """资格待核且计提差额为零：仍显示待核，但与执行一致不阻断零税结转。"""
        from tests.factories import clear_qualification_facts
        clear_qualification_facts(db, 1)
        before = _snapshot(db)
        tax_sources = (EntityType.TAX_INCOME.value, EntityType.TAX_INCOME_REVERSAL.value)
        taxes_before = db.query(AccountMove).filter(AccountMove.source_type.in_(tax_sources)).count()

        response = client.get(f'/api/finance/month-close/preview?period={PERIOD}',
                              headers=HEADERS)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["can_close"] is True
        assert body["qualification"]["status"] == "unconfirmed"
        assert body["qualification"]["small_micro_unconfirmed"] is True
        assert set(body["qualification"]["missing_fields"]) == \
            {"从业人数", "资产总额", "行业限制判定"}
        assert body["projected_income_tax"]["delta"] == 0
        assert body["projected_income_tax"]["postable"] is True
        assert "差额为零" in body["qualification"]["note"] and "待核" in body["qualification"]["note"]
        assert not any(b["code"] == "INCOME_TAX_QUALIFICATION_PENDING" for b in body["blockers"])
        db.expire_all()
        assert _snapshot(db) == before

        closed = client.post('/api/finance/month-close', headers=HEADERS,
                             json={"period": PERIOD, "require_confirm": True})
        assert closed.status_code == 200, closed.text
        assert closed.json()["closed_state"]["closed"] is True
        assert closed.json()["income_tax_unconfirmed"] is True
        db.expire_all()
        assert db.query(AccountMove).filter(AccountMove.source_type.in_(tax_sources)).count() == taxes_before

    def test_preview_pending_qualification_nonzero_delta_blocks_both(self, db, client, fresh_tables):
        """非零计提差额仍为待核参考值：预检阻断且执行409不写凭证。"""
        from tests.factories import api_create_customer, api_create_product, clear_qualification_facts
        customer, _ = api_create_customer(client, HEADERS)
        product, _ = api_create_product(client, HEADERS, track_inventory=False, category="服务",
                                        name="虚构应税服务", purchase_price=0, sale_price=1000)
        sale = client.post('/api/sales/no-invoice', headers=HEADERS, json={
            "customer_id": customer, "business_date": "2026-06-08", "payment_status": "unpaid",
            "idempotency_key": "qual-preview-nonzero", "evidence": "虚构服务收据",
            "items": [{"product_id": product, "quantity": 1, "gross_unit_price": "1000.00"}],
        })
        assert sale.status_code == 200, sale.text
        clear_qualification_facts(db, 1)
        before = _snapshot(db)
        response = client.get(f'/api/finance/month-close/preview?period={PERIOD}',
                              headers=HEADERS)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["can_close"] is False
        assert body["qualification"]["status"] == "unconfirmed"
        assert body["qualification"]["small_micro_unconfirmed"] is True
        assert body["projected_income_tax"]["delta"] > 0
        assert body["projected_income_tax"]["postable"] is False
        blocker = next(b for b in body["blockers"]
                       if b["code"] == "INCOME_TAX_QUALIFICATION_PENDING")
        assert blocker["message"] and blocker["source"]
        db.expire_all()
        assert _snapshot(db) == before
        blocked = client.post('/api/finance/month-close', headers=HEADERS,
                              json={"period": PERIOD, "require_confirm": True})
        assert blocked.status_code == 409, blocked.text
        assert _error(blocked)["code"] == "INCOME_TAX_QUALIFICATION_PENDING"
        db.expire_all()
        assert _snapshot(db) == before


class TestPreviewReadOnlyRegression:
    def test_preview_leaves_every_table_untouched(self, db, client):
        """回归#5：preview 前后逐表断言无变化（含业务确认记录与操作日志）。"""
        # 布景：未结转项目 + 银行调节表（draft）+ 收入凭证
        project_id = _project(client, "只读回归项目")
        _outsource_entry(client, project_id, "2087.00")
        ba = models.BankAccount(account_id=1, bank_name="建设银行",
                                account_number="622200003", balance_l4=Decimal("0"))
        db.add(ba)
        db.flush()
        db.add(models_bank.BankReconciliation(
            bank_account_id=ba.id, account_id=1, period=PERIOD, status="draft"))
        db.commit()

        before = _snapshot(db)

        response = client.get(f'/api/finance/month-close/preview?period={PERIOD}',
                              headers=HEADERS)
        assert response.status_code == 200, response.text

        db.expire_all()
        assert _snapshot(db) == before


class TestPreviewCli:
    def test_cli_output_same_shape_as_endpoint(self, db, client, capsys):
        """⑧CLI 直连同一只读函数，输出 JSON 与端点响应同构。"""
        project_id = _project(client, "CLI 同构项目")
        _outsource_entry(client, project_id, "200.00")

        exit_code = cli_main(["--account-id", "1", "--period", PERIOD])
        assert exit_code == 2  # 有未结转项目阻断 → 退出码 2

        cli_result = json.loads(capsys.readouterr().out)

        direct = client.get(f'/api/finance/month-close/preview?period={PERIOD}',
                            headers=HEADERS).json()
        assert cli_result == direct
        assert cli_result["can_close"] is False


class TestP12ConfirmedCloseKeepsTwoGates:
    """回归#8：确认月结不自动结转 200 元项目成本、不改用工性质；待核行人工结转仍拒。"""

    def test_confirmed_close_no_6401_no_labor_change(self, db, client):
        project_id = _project(client, "联通园区弱电柜改造")
        advance = _advance(client)
        entry_id = _link_labor(client, project_id, advance['id'])

        # 确认月结（require_confirm=False 的既有语义：提示不阻断）
        response = client.post('/api/finance/month-close', json={
            'period': PERIOD, 'require_confirm': False}, headers=HEADERS)
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["status"] == "ok"
        assert result["unclosed_projects"] is not None
        assert result["unclosed_projects"]["total_unclosed"] == 200.00
        assert any("不会自动结转项目成本" in w for w in result["unclosed_projects"]["warnings"])

        db.expire_all()
        # 拍板红线：无 6401 结转凭证、4001 无贷记（成本原样留存 4001）
        pnl_lines = (
            db.query(AccountMoveLine, LedgerAccount.code)
            .join(LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id)
            .filter(LedgerAccount.code.like("6401%")).all()
        )
        assert pnl_lines == [], "确认月结不得生成 6401 项目结转凭证"
        credit_4001 = (
            db.query(AccountMoveLine.credit_l2)
            .join(LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id)
            .filter(LedgerAccount.code.like("4001%")).all()
        )
        assert all((row[0] or Decimal("0")) == Decimal("0") for row in credit_4001)

        # 用工性质原样待核：月结确认不改事实
        fact = _labor_fact(db, entry_id)
        assert fact.value == PENDING

        # 月结后向已月结月份结转被期间锁拒绝（#464）
        moves_before = db.query(AccountMove).count()
        locked = client.post('/api/projects/transfers', json={
            'project_id': project_id, 'transfer_date': '2026-06-30',
        }, headers=HEADERS)
        assert locked.status_code == 409, locked.text
        assert _error(locked)['code'] == 'PERIOD_CLOSED'
        db.expire_all()
        assert db.query(AccountMove).count() == moves_before

        # 两套校验分离：未月结月份待核行人工结转仍被拒（与月结确认无关）
        transfer = client.post('/api/projects/transfers', json={
            'project_id': project_id, 'transfer_date': '2026-07-01',
        }, headers=HEADERS)
        assert transfer.status_code == 422, transfer.text
        assert _error(transfer)['code'] == 'PROJECT_LABOR_ENGAGEMENT_PENDING'
        db.expire_all()
        assert db.query(AccountMove).count() == moves_before

class TestBankStateSemanticsHttp:
    """银行对账展示状态：未对账 ≠ 已对账，且不改变既有执行门禁。

    类内共用同一个库（class 级重置），所以每条用例先清掉银行账户与收件，
    保证断言的是本条用例自己布置的账态。
    """

    def _clean(self, db):
        db.query(models_bank.BankReconciliation).delete()
        db.query(models.BankAccount).delete()
        db.query(models.InvoiceIntake).delete()
        db.commit()

    def _bank_account(self, db, number="622200101"):
        ba = models.BankAccount(account_id=1, bank_name="农业银行",
                                account_number=number, balance_l4=Decimal("0"))
        db.add(ba)
        db.flush()
        return ba

    def test_no_reconciliation_shows_not_started_and_still_closable(self, db, client):
        self._clean(db)
        self._bank_account(db)
        db.commit()

        body = client.get(f'/api/finance/month-close/preview?period={PERIOD}',
                          headers=HEADERS).json()

        bank = body["bank_reconciliation"]
        assert bank["state"] == "not_started"
        assert bank["all_confirmed"] is False, "没有调节表不得返回全部已确认"
        assert bank["blocking"] is False
        # 执行规则不变：未建调节表照旧可月结
        assert body["can_close"] is True

    def test_confirmed_reconciliation_shows_confirmed(self, db, client):
        self._clean(db)
        ba = self._bank_account(db, "622200102")
        db.add(models_bank.BankReconciliation(
            bank_account_id=ba.id, account_id=1, period=PERIOD, status="confirmed"))
        db.commit()

        bank = client.get(f'/api/finance/month-close/preview?period={PERIOD}',
                          headers=HEADERS).json()["bank_reconciliation"]

        assert bank["state"] == "confirmed"
        assert bank["all_confirmed"] is True
        assert bank["blocking"] is False

    def test_pending_items_readonly_and_present(self, db, client):
        """待核清单只读：拿到清单前后逐表快照不变。"""
        self._clean(db)
        self._bank_account(db, "622200103")
        db.add(models.InvoiceIntake(account_id=1, source="upload", status="pending",
                                    original_filename="水电费.jpg",
                                    amount_with_tax=Decimal("120.00")))
        db.commit()
        before = _snapshot(db)

        body = client.get(f'/api/finance/month-close/preview?period={PERIOD}',
                          headers=HEADERS).json()

        db.expire_all()
        assert _snapshot(db) == before
        pending = body["pending_items"]
        assert pending["total"] >= 2  # 待处理原件 + 银行对账未开始
        sources = {i["source_type"] for i in pending["items"]}
        assert "invoice_intake" in sources
        assert "bank_reconciliation" in sources
        assert pending["coverage_gaps"], "覆盖缺口必须显式声明"
        for item in pending["items"]:
            assert {"source_type", "subject", "period", "amount", "impact",
                    "route", "detail"} <= set(item)

    def test_closed_state_after_close(self, db, client):
        """已月结状态取 is_period_closed：月结前 False，月结后 True，且与 can_close 分开。"""
        self._clean(db)
        # 有收入才真正产生 period_close 结转凭证（空账本不会过账结转凭证）
        from tests.unit.test_engine_period_close import post_manual_move
        from account_codes import MAIN_BUSINESS_INCOME
        from models_finance import Ledger
        from tests.factories import ensure_default_account
        from datetime import datetime
        ensure_default_account(db, account_id=1)
        ledger = db.query(Ledger).filter(Ledger.code == "test").one()
        post_manual_move(db, ledger.id, [
            (MAIN_BUSINESS_INCOME, Decimal("0"), Decimal("800.00")),
        ], datetime(2026, 6, 10))
        db.commit()

        before = client.get(f'/api/finance/month-close/preview?period={PERIOD}',
                            headers=HEADERS).json()
        assert before["closed_state"]["closed"] is False

        response = client.post('/api/finance/month-close', json={
            'period': PERIOD, 'require_confirm': False}, headers=HEADERS)
        assert response.status_code == 200, response.text

        after = client.get(f'/api/finance/month-close/preview?period={PERIOD}',
                           headers=HEADERS).json()
        assert after["closed_state"]["closed"] is True
        assert after["closed_state"]["label"] == "已月结"
        # 已月结不冒充资料已核清：待核清单照样返回
        assert after["pending_items"]["total"] is not None

class TestBankGateUnchangedByDisplayFix:
    """展示修复不改执行规则：有调节表未确认照旧拒绝月结；无调节表照旧允许。"""

    def _clean(self, db):
        db.query(models_bank.BankReconciliation).delete()
        db.query(models.BankAccount).delete()
        db.commit()

    def _bank_account(self, db, number="622200201"):
        ba = models.BankAccount(account_id=1, bank_name="中国银行",
                                account_number=number, balance_l4=Decimal("0"))
        db.add(ba)
        db.flush()
        return ba

    def test_unconfirmed_reconciliation_blocks_execution(self, db, client):
        self._clean(db)
        ba = self._bank_account(db, "622200201")
        db.add(models_bank.BankReconciliation(
            bank_account_id=ba.id, account_id=1, period=PERIOD, status="draft"))
        db.commit()

        response = client.post('/api/finance/month-close', json={
            'period': PERIOD, 'require_confirm': False}, headers=HEADERS)

        assert response.status_code == 422, response.text
        assert "银行对账未完成" in response.text
        assert _error(response)["code"] == "MONTH_END_PRECHECK_FAILED"
        db.expire_all()
        assert db.query(AccountMove).count() == 0, "被拒绝的月结不得留下任何凭证"

    def test_missing_reconciliation_still_allows_execution(self, db, client):
        self._clean(db)
        self._bank_account(db, "622200202")
        db.commit()

        response = client.post('/api/finance/month-close', json={
            'period': PERIOD, 'require_confirm': False}, headers=HEADERS)

        assert response.status_code == 200, response.text
        assert response.json()["status"] == "ok"
