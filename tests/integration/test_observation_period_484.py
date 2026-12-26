"""#484 观察期试运行与放行条件：接口集成验收。

验收覆盖：
1. 每条规则处于只报告观察期，接口显式标注「试运行」，不显示全量通过；
2. 影响当前余额的历史错误持续显示，不把初次扫描得到的错误余额定为正确基准；
3. 放行阻断条件覆盖：已证实漏冲、重复入账、对象错配、无法解释的内部差异、
   关键事实缺失或读取失败；
4. 仅缺外部调节表显示「未对账」不阻断；已有调节表未确认仍阻断；
5. 分类待确认与已证实账务错误分开显示；核对只读，不改业务数据。
"""
import uuid

import pytest

import commands.month_end_preview as preview_mod
import commands.reconciliation_summary as summary_mod
from commands.reversal_ops import reverse_single_receipt
from test_support.journal_bypass import suppress_cash_journal_reversal
from factories import (
    api_create_bank_account,
    api_create_customer,
    api_create_product,
    api_create_supplier,
)
from helpers import field, get_account_id, make_headers
from models import (
    BankAccount,
    BankTransaction,
    Inventory,
    OperationLog,
    OpeningBalance,
    Payment,
    Receipt,
    StockMove,
)
from models_bank import BankReconciliation
from models_finance import AccountMove, AccountMoveLine
from operation_result import EntityType
from services.observation_period import (
    CONDITION_BANK_UNCONFIRMED,
    CONDITION_DUPLICATE_ENTRY,
    CONDITION_KEY_FACT_OR_READ_FAILURE,
    CONDITION_MISSED_REVERSAL,
)

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _fresh_each_test(fresh_tables):
    yield


def _h():
    return make_headers(operator="user", account_id=get_account_id())


def _key(prefix="obs"):
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def _opening(client, *, date_str="2026-01-01", bank="0", inventory="0",
             capital="0", items=None):
    payload = {
        "date": date_str,
        "cash_balance": "0", "bank_balance": bank, "accounts_receivable": "0",
        "inventory_value": inventory,
        "fixed_assets_original": "0", "accumulated_depreciation": "0",
        "intangible_assets_original": "0", "accumulated_amortization": "0",
        "accounts_payable": "0", "tax_payable": "0", "long_term_borrowings": "0",
        "paid_in_capital": capital, "retained_earnings": "0",
        "force": False,
    }
    if items is not None:
        payload["items"] = [
            {"product_id": pid, "quantity": qty, "unit_cost": str(cost)}
            for pid, qty, cost in items
        ]
    resp = client.post("/api/opening-balances", json=payload, headers=_h())
    assert resp.status_code in (200, 201), resp.text
    return resp.json()


def _no_invoice_purchase(client, supplier_id, product_id, qty, unit_price,
                         date_str="2026-06-01"):
    resp = client.post("/api/purchases/no-invoice", json={
        "supplier_id": supplier_id,
        "business_date": date_str,
        "payment_method": "company",
        "payment_status": "unpaid",
        "purpose": "resale",
        "items": [{"product_id": product_id, "quantity": qty,
                   "unit_price": str(unit_price)}],
        "idempotency_key": _key("buy"),
    }, headers=_h())
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]["purchase_id"]


def _no_invoice_sale(client, product_id, qty, gross_unit_price,
                     date_str="2026-06-10", customer_id=None):
    resp = client.post("/api/sales/no-invoice", json={
        "customer_id": customer_id,
        "business_date": date_str,
        "payment_status": "unpaid",
        "items": [{"product_id": product_id, "quantity": qty,
                   "gross_unit_price": str(gross_unit_price)}],
        "idempotency_key": _key("sell"),
        "evidence": "手写收据",
    }, headers=_h())
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]["sale_id"]


def _sale_return(client, sale_id, product_id, qty, date_str="2026-06-20"):
    resp = client.post(f"/api/sales/{sale_id}/return", headers=_h(), json={
        "return_date": date_str,
        "reason": "测试退货",
        "items": [{"product_id": product_id, "quantity": qty}],
    })
    assert resp.status_code == 200, resp.text
    return field(resp.json(), "entity_id") or resp.json()


def _receipt(client, sale_id, bank_id, amount, date_str="2026-06-20"):
    resp = client.post("/api/receipts", json={
        "receipt_type": "sale",
        "related_entity_type": "sale_order",
        "related_entity_id": sale_id,
        "amount": str(amount),
        "receipt_method": "company",
        "receipt_date": f"{date_str}T00:00:00",
        "bank_account_id": bank_id,
    }, headers=_h())
    assert resp.status_code in (200, 201), resp.text
    return field(resp.json(), "entity_id")


def _payment(client, purchase_id, bank_id, amount, date_str="2026-06-25"):
    resp = client.post("/api/payments", json={
        "payment_method": "company", "withholding_tax_amount": 0,
        "payment_type": "purchase",
        "related_entity_type": "purchase_order",
        "related_entity_id": purchase_id,
        "amount": str(amount),
        "payment_date": f"{date_str}T00:00:00",
        "bank_account_id": bank_id,
    }, headers=_h())
    assert resp.status_code in (200, 201), resp.text
    return field(resp.json(), "entity_id")


def _summary(client, date_str="2026-06-30"):
    resp = client.get("/api/accounting/reconciliation-summary",
                      params={"date": date_str}, headers=_h())
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["check"] == "reconciliation_summary"
    assert data["read_only"] is True
    return data


def _by_key(summary):
    return {row["key"]: row for row in summary["checks"]}


def _dup_move(db, orig_move, *, name_suffix="DUP"):
    lines = db.query(AccountMoveLine).filter(
        AccountMoveLine.move_id == orig_move.id).all()
    dup = AccountMove(
        ledger_id=orig_move.ledger_id,
        journal_id=orig_move.journal_id,
        name=f"{orig_move.name or 'M'}-{name_suffix}-{uuid.uuid4().hex[:4]}",
        move_type=orig_move.move_type,
        date_l1=orig_move.date_l1,
        state="posted",
        ref=orig_move.ref,
        source_type=orig_move.source_type,
        source_id=orig_move.source_id,
        amount_total_l2=float(orig_move.amount_total_l2),
        amount_untaxed_l2=float(orig_move.amount_untaxed_l2),
        amount_tax_l2=float(orig_move.amount_tax_l2),
        is_reversal=False,
    )
    db.add(dup)
    db.flush()
    for line in lines:
        db.add(AccountMoveLine(
            move_id=dup.id,
            ledger_account_id=line.ledger_account_id,
            debit_l2=float(line.debit_l2),
            credit_l2=float(line.credit_l2),
            name=line.name,
            partner_id=line.partner_id,
            partner_type=line.partner_type,
        ))
    return dup


def _setup_202_error(client, db):
    """已知错例：202 元收款后冲销，只冲流水不冲原收款凭证。"""
    h = _h()
    pid, _ = api_create_product(client, h)
    customer_id, _ = api_create_customer(client, h)
    bank_id, _ = api_create_bank_account(client, h)
    _opening(client, inventory="100", capital="100", items=[(pid, 20, "5")])
    sale_id = _no_invoice_sale(
        client, pid, 1, "202.00", date_str="2026-06-10", customer_id=customer_id)
    receipt_id = _receipt(client, sale_id, bank_id, "202.00", date_str="2026-06-20")
    with suppress_cash_journal_reversal():
        reverse_single_receipt(db, get_account_id(), receipt_id)
    db.commit()
    db.expire_all()
    reversal = db.query(Receipt).filter(
        Receipt.description == f"冲销收款 #{receipt_id}").one()
    mirror_tx = db.query(BankTransaction).filter(
        BankTransaction.source_type == EntityType.RECEIPT.value,
        BankTransaction.source_id == reversal.id,
    ).one()
    original_voucher = db.query(AccountMove).filter(
        AccountMove.source_type == EntityType.RECEIPT.value,
        AccountMove.source_id == receipt_id,
        AccountMove.is_reversal == False,  # noqa: E712
    ).order_by(AccountMove.id).first()
    assert original_voucher is not None
    return {
        "pid": pid,
        "customer_id": customer_id,
        "bank_id": bank_id,
        "sale_id": sale_id,
        "receipt_id": receipt_id,
        "reversal_id": reversal.id,
        "mirror_tx_id": mirror_tx.id,
        "voucher_id": original_voucher.id,
    }


def _fingerprint(db):
    db.expire_all()
    return {
        "stock_moves": db.query(StockMove).count(),
        "moves": db.query(AccountMove).count(),
        "lines": db.query(AccountMoveLine).count(),
        "inventory": [
            (row.product_id, str(row.quantity_l4), str(row.total_value_l4))
            for row in db.query(Inventory).order_by(Inventory.id).all()
        ],
        "banks": [
            (row.id, str(row.balance_l4))
            for row in db.query(BankAccount).order_by(BankAccount.id).all()
        ],
        "openings": db.query(OpeningBalance).count(),
        "receipts": db.query(Receipt).count(),
        "payments": db.query(Payment).count(),
        "bank_transactions": db.query(BankTransaction).count(),
        "operation_logs": db.query(OperationLog).count(),
    }


class TestCleanSampleObservation:
    def test_干净样例_观察期试运行且放行条件就绪(self, client, db):
        h = _h()
        pid, _ = api_create_product(client, h)
        supplier_id, _ = api_create_supplier(client, h)
        customer_id, _ = api_create_customer(client, h)
        bank_id, _ = api_create_bank_account(client, h)

        _opening(client, bank="1000", inventory="500", capital="1500",
                 items=[(pid, 10, "50")])
        purchase_id = _no_invoice_purchase(client, supplier_id, pid, 2, "50")
        sale_id = _no_invoice_sale(
            client, pid, 1, "113.00", customer_id=customer_id)
        _sale_return(client, sale_id, pid, 1)
        _receipt(client, sale_id, bank_id, "113.00")
        _payment(client, purchase_id, bank_id, "100.00")

        before = _fingerprint(db)
        data = _summary(client)

        observation = data["observation"]
        assert observation["state"] == "trial_run"
        assert observation["state_label"] == "试运行"
        assert observation["report_only"] is True
        assert observation["full_pass"] is False
        assert observation["blocking_enabled"] is False
        assert observation["blocking_scope"] == "observation_rules"
        assert observation["release_blocking_enabled"] is True
        assert "不参与月结阻断" in observation["scope_note"]
        assert len(observation["rules"]) == 5
        for rule in observation["rules"]:
            assert rule["observation_label"] == "试运行"
            assert rule["observation_state"] == "trial_run"
            assert rule["blocking_enabled"] is False
            assert rule["criteria"] == [
                "已知错例能检出", "正常样例不误拦", "历史差异有逐项处置路径",
            ]
        assert "试运行" in observation["note"]
        assert "不显示全量通过" in observation["note"]

        rows = _by_key(data)
        business = rows["business_reconciliation"]
        assert business["state"] == "verified_in_scope"
        assert business["trial_run"] is True
        assert business["full_pass"] is False
        assert business["observation_label"] == "试运行"
        assert business["confirmed_errors"] == []
        assert business["pending_classification"] == []
        assert business["confirmed_error_count"] == 0
        assert business["pending_classification_count"] == 0
        assert business["history_errors"] == []
        assert business["history_error"] is None
        assert business["history_error_count"] == 0
        assert "不显示全量通过" in business["note"]

        bank = rows["bank_reconciliation"]
        assert bank["state"] == "not_started"
        assert bank["state_label"] == "未对账"
        assert bank["blocking"] is False

        release = data["release_conditions"]
        assert release["observation_state"] == "trial_run"
        assert release["observation_label"] == "试运行"
        # #485 起放行条件接入月结阻断：不再标只报告，但观察期仍不显示全量通过
        assert release["report_only"] is False
        assert release["blocking_enabled"] is True
        assert release["ready"] is True
        assert release["would_block_month_end"] is False
        assert release["blockers"] == []
        assert release["confirmed_error_count"] == 0
        assert release["pending_classification_count"] == 0
        assert release["pending_classification_separated"] is True
        assert release["bank"]["state"] == "not_started"
        assert release["bank"]["state_label"] == "未对账"
        assert release["bank"]["unreconciled"] is True
        assert release["bank"]["blocking"] is False
        assert "试运行" in release["note"]
        assert "不显示全量通过" in release["note"]

        # 报表页、月结预览与助手共用同一份核对结果
        preview_resp = client.get("/api/finance/month-close/preview",
                                  params={"period": "2026-06"}, headers=h)
        assert preview_resp.status_code == 200, preview_resp.text
        assert preview_resp.json()["reconciliation"] == data

        assert _fingerprint(db) == before


class TestConfirmedConditions:
    def test_202元错例_已证实漏冲阻断条件与历史错误持续显示(self, client, db):
        ctx = _setup_202_error(client, db)
        before = _fingerprint(db)
        data = _summary(client)

        business = _by_key(data)["business_reconciliation"]
        assert business["state"] == "differences_found"
        receipt_errors = [
            row for row in business["confirmed_errors"]
            if row["category"] == "receipt_voucher"
        ]
        assert len(receipt_errors) == 1, business["confirmed_errors"]
        error = receipt_errors[0]
        assert error["blocking_condition"] == CONDITION_MISSED_REVERSAL
        assert error["blocking_condition_label"] == "已证实漏冲"
        assert error["source_document"]["id"] == ctx["receipt_id"]

        release = data["release_conditions"]
        assert release["ready"] is False
        assert release["would_block_month_end"] is True
        assert release["blocking_enabled"] is True
        missed = [b for b in release["blockers"]
                  if b["condition"] == CONDITION_MISSED_REVERSAL]
        assert len(missed) == 1, release["blockers"]
        assert "已证实漏冲" in missed[0]["message"]
        assert f"收款 #{ctx['receipt_id']}" in missed[0]["message"]
        assert "原收款凭证仍生效" in missed[0]["message"]
        assert "请按原单处理后重新核对" in missed[0]["message"]
        assert release["confirmed_error_count"] >= 1

        # 未建外部调节表显示「未对账」不阻断，也不冒充已对账
        bank = _by_key(data)["bank_reconciliation"]
        assert bank["state"] == "not_started"
        assert bank["state_label"] == "未对账"
        assert bank["blocking"] is False
        assert release["bank"]["state_label"] == "未对账"
        assert release["bank"]["unreconciled"] is True

        # 影响当前余额的历史错误持续显示
        history_errors = business["history_errors"]
        assert history_errors, business
        matched = [
            row for row in history_errors
            if row["category"] == "receipt_voucher"
            and row["source_document"]["id"] == ctx["receipt_id"]
        ]
        assert len(matched) == 1, history_errors
        june_error = matched[0]
        assert june_error["affects_current_balance"] is True
        assert june_error["first_anomaly_month"] == "2026-06"
        assert june_error["last_seen_month"] == "2026-06"
        assert june_error["carried_over"] is False
        assert june_error["blocking_condition"] == CONDITION_MISSED_REVERSAL
        assert "持续显示" in june_error["baseline_note"]
        assert "不把初次扫描得到的错误余额当作正确基准" in june_error["baseline_note"]
        assert business["history_error_count"] == len(history_errors)

        # 次月没有新业务：历史错误仍持续显示，且不把错误余额当正确基准
        july = _summary(client, "2026-07-31")
        july_business = _by_key(july)["business_reconciliation"]
        july_matched = [
            row for row in july_business["history_errors"]
            if row["category"] == "receipt_voucher"
            and row["source_document"]["id"] == ctx["receipt_id"]
        ]
        assert len(july_matched) == 1, july_business["history_errors"]
        july_error = july_matched[0]
        assert july_error["affects_current_balance"] is True
        assert july_error["carried_over"] is True
        assert july_error["first_anomaly_month"] == "2026-06"
        assert july_error["last_seen_month"] == "2026-07"
        assert july_error["lifecycle"] == "carried_over"
        assert july_error["blocking_condition"] == CONDITION_MISSED_REVERSAL
        assert july["release_conditions"]["ready"] is False

        replay_resp = client.get(
            "/api/accounting/history-replay",
            params={"start_month": "2026-07", "end_month": "2026-07"},
            headers=_h(),
        )
        assert replay_resp.status_code == 200, replay_resp.text
        replay = replay_resp.json()
        bank_balance = next(
            row for row in replay["months"][0]["balances"] if row["key"] == "bank")
        assert bank_balance["has_difference"] is True
        assert bank_balance["closing_difference"] == "202.00"
        assert bank_balance["expected_closing"] == "0.00"

        assert _fingerprint(db) == before

    def test_重复入账与分类待确认分开显示(self, client, db):
        _opening(client, inventory="300", capital="300", items=None)
        db.expire_all()
        orig = db.query(AccountMove).filter(
            AccountMove.source_type == EntityType.OPENING_BALANCE.value,
            AccountMove.is_reversal == False,  # noqa: E712
        ).first()
        assert orig is not None
        _dup_move(db, orig)
        db.commit()

        before = _fingerprint(db)
        data = _summary(client)
        business = _by_key(data)["business_reconciliation"]

        assert business["state"] == "differences_found"
        duplicate_errors = [
            row for row in business["confirmed_errors"]
            if row["blocking_condition"] == CONDITION_DUPLICATE_ENTRY
        ]
        assert duplicate_errors, business["confirmed_errors"]
        assert all(
            row["blocking_condition_label"] == "重复入账"
            for row in duplicate_errors
        )

        pending = business["pending_classification"]
        assert pending, business
        assert any(row["category"] == "opening_amount_only" for row in pending)
        pending_keys = {row["key"] for row in pending}
        confirmed_keys = {row["key"] for row in business["confirmed_errors"]}
        assert pending_keys.isdisjoint(confirmed_keys)
        assert business["confirmed_error_count"] == len(business["confirmed_errors"])
        assert business["pending_classification_count"] == len(pending)
        assert "两类分开显示" in business["note"]

        release = data["release_conditions"]
        assert release["ready"] is False
        duplicate_blocker = next(
            b for b in release["blockers"]
            if b["condition"] == CONDITION_DUPLICATE_ENTRY)
        assert "重复入账" in duplicate_blocker["message"]
        assert release["pending_classification_count"] == len(pending)
        assert release["pending_classification_separated"] is True
        # 分类待确认不单独成为阻断项
        assert not any(
            b["condition"] == CONDITION_KEY_FACT_OR_READ_FAILURE
            for b in release["blockers"]
        )

        assert _fingerprint(db) == before

    def test_关键事实缺失或读取失败阻断月结放行(self, client, monkeypatch):
        # ① 银行对账读取失败
        def boom_bank(db_, account_id, period):
            raise RuntimeError("模拟调节表读取失败")

        monkeypatch.setattr(preview_mod, "read_bank_reconciliation_status", boom_bank)
        data = _summary(client)
        assert _by_key(data)["bank_reconciliation"]["state"] == "unavailable"
        release = data["release_conditions"]
        assert release["ready"] is False
        read_blocker = next(
            b for b in release["blockers"]
            if b["condition"] == CONDITION_KEY_FACT_OR_READ_FAILURE)
        assert "读取失败" in read_blocker["message"]
        assert "银行对账状态读取失败" in read_blocker["message"]
        assert release["read_failure_count"] >= 1

        monkeypatch.undo()

        # ② 业务核对读取失败（未运行，不冒充通过、计数不填零）
        def boom_reconcile(*args, **kwargs):
            raise RuntimeError("模拟独立核对读取失败")

        monkeypatch.setattr(summary_mod, "reconcile", boom_reconcile)
        data2 = _summary(client)
        business = _by_key(data2)["business_reconciliation"]
        assert business["state"] == "not_run"
        assert business["confirmed_error_count"] is None
        assert business["pending_classification_count"] is None
        assert business["history_error_count"] is None
        release2 = data2["release_conditions"]
        assert release2["ready"] is False
        read_blocker2 = next(
            b for b in release2["blockers"]
            if b["condition"] == CONDITION_KEY_FACT_OR_READ_FAILURE)
        assert "业务核对未运行" in read_blocker2["message"]
        assert "数据读取失败" in read_blocker2["message"]

        monkeypatch.undo()

        # ③ 必查项关键事实缺失（如商品档案缺失）阻断并写明原因
        def missing_fact_reconcile(*args, **kwargs):
            return {
                "status": "passed",
                "items": [],
                "summary": {
                    "total": 0, "differences": 0, "pending": 0,
                    "by_section": {}, "by_direction": {"overstated": 0, "understated": 0},
                },
                "coverage": {
                    "sections": ["销售、采购、退货"],
                    "skipped": [{
                        "section": "orders",
                        "object": "销售单 XS-1 商品 #9",
                        "reason": "商品档案缺失，跳过出入库数量核对",
                        "kind": "key_fact_missing",
                    }],
                    "note": "",
                },
                "ai_instruction": "status=passed 表示本次已核范围相符。",
            }

        monkeypatch.setattr(summary_mod, "reconcile", missing_fact_reconcile)
        data3 = _summary(client)
        release3 = data3["release_conditions"]
        assert release3["ready"] is False
        missing_blocker = next(
            b for b in release3["blockers"]
            if b["condition"] == CONDITION_KEY_FACT_OR_READ_FAILURE)
        assert "关键事实缺失" in missing_blocker["message"]
        assert "商品档案缺失" in missing_blocker["message"]
        assert release3["missing_key_fact_count"] == 1


class TestPendingAndBankRules:
    def test_单纯分类待确认不阻断且不当作已证实错误(self, client, db):
        _opening(client, inventory="300", capital="300", items=None)
        before = _fingerprint(db)
        data = _summary(client)

        business = _by_key(data)["business_reconciliation"]
        assert business["state"] == "needs_review"
        assert business["state_label"] == "待核"
        assert business["confirmed_errors"] == []
        assert business["confirmed_error_count"] == 0
        assert len(business["pending_classification"]) >= 1
        assert business["pending_classification_count"] == len(
            business["pending_classification"])
        assert any(
            row["category"] == "opening_amount_only"
            for row in business["pending_classification"]
        )
        assert "分类待确认" in business["note"]
        assert "不等于已证实错账" in business["note"]

        release = data["release_conditions"]
        assert release["ready"] is True
        assert release["blockers"] == []
        assert release["confirmed_error_count"] == 0
        assert release["pending_classification_count"] == len(
            business["pending_classification"])
        assert release["pending_classification_separated"] is True

        assert _fingerprint(db) == before

    def test_仅缺外部调节表显示未对账_已有调节表未确认仍阻断(self, client, db):
        h = _h()
        bank_id, _ = api_create_bank_account(client, h)

        # 仅缺外部调节表：显示「未对账」，不阻断，不冒充已对账
        data = _summary(client)
        bank = _by_key(data)["bank_reconciliation"]
        assert bank["state"] == "not_started"
        assert bank["state_label"] == "未对账"
        assert bank["all_confirmed"] is False
        assert bank["blocking"] is False
        release = data["release_conditions"]
        assert release["ready"] is True
        assert release["blockers"] == []
        assert release["bank"]["state_label"] == "未对账"
        assert release["bank"]["unreconciled"] is True

        preview_resp = client.get("/api/finance/month-close/preview",
                                  params={"period": "2026-06"}, headers=h)
        assert preview_resp.status_code == 200, preview_resp.text
        assert preview_resp.json()["can_close"] is True

        # 已有调节表未确认：仍阻断，写明原因
        db.add(BankReconciliation(
            bank_account_id=bank_id,
            account_id=get_account_id(),
            period="2026-06",
            status="draft",
        ))
        db.commit()

        data2 = _summary(client)
        bank2 = _by_key(data2)["bank_reconciliation"]
        assert bank2["state"] == "unconfirmed"
        assert bank2["state_label"] == "有调节表未确认"
        assert bank2["blocking"] is True
        release2 = data2["release_conditions"]
        assert release2["ready"] is False
        assert release2["would_block_month_end"] is True
        blocker = next(
            b for b in release2["blockers"]
            if b["condition"] == CONDITION_BANK_UNCONFIRMED)
        assert blocker["condition_label"] == "已有调节表未确认"
        assert blocker["enforced"] is True
        assert "调节表尚未确认" in blocker["message"]
        assert "月结执行被阻断" in blocker["message"]
        assert release2["enforced_blockers"] == [blocker]
        assert release2["bank"]["blocking"] is True

        preview_resp2 = client.get("/api/finance/month-close/preview",
                                   params={"period": "2026-06"}, headers=h)
        assert preview_resp2.status_code == 200, preview_resp2.text
        assert preview_resp2.json()["can_close"] is False


class TestTrialRunOnRawInterfaces:
    def test_独立核对与历史回放接口显式标注试运行(self, client, db):
        h = _h()
        pid, _ = api_create_product(client, h)
        _opening(client, inventory="100", capital="100", items=[(pid, 20, "5")])

        resp = client.get("/api/accounting/independent-reconciliation", headers=h)
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["status"] == "passed"
        assert data["trial_run"] is True
        assert data["observation_state"] == "trial_run"
        assert data["observation_label"] == "试运行"
        assert data["full_pass"] is False
        assert "试运行" in data["ai_instruction"]
        assert "不显示全量通过" in data["ai_instruction"]
        assert "本次已核范围相符" in data["ai_instruction"]

        replay_resp = client.get("/api/accounting/history-replay", headers=h)
        assert replay_resp.status_code == 200, replay_resp.text
        replay = replay_resp.json()
        assert replay["trial_run"] is True
        assert replay["observation_state"] == "trial_run"
        assert replay["observation_label"] == "试运行"
        assert replay["full_pass"] is False
        assert "试运行" in replay["ai_instruction"]
        assert "不显示全量通过" in replay["ai_instruction"]
