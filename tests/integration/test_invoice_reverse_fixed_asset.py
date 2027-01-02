"""Real HTTP fixed-asset invoice reversal: exact original, retained card and voucher mirror."""
from decimal import Decimal
from datetime import date
from collections import Counter

import pytest

import models
from factories import api_create_product, api_create_supplier
from helpers import get_entity_id, make_headers
from models_finance import AccountMove, AccountMoveLine
from test_support.reconciliation_fixtures import business_snapshot
from tests.integration.test_purchase_invoice_linked_advance_result import _physical, _snapshot

H = make_headers(account_id=1)
pytestmark = pytest.mark.integration


def _extract_data(resp_json):
    if isinstance(resp_json, dict) and "entity" in resp_json and isinstance(resp_json["entity"], dict):
        if "data" in resp_json["entity"]:
            return resp_json["entity"]["data"]
    if isinstance(resp_json, dict) and "data" in resp_json:
        return resp_json["data"]
    return resp_json


def _create_product(client):
    identity, _ = api_create_product(client, H, name="合成固定资产商品")
    return identity


def _create_asset_invoice(client, pid, invoice_no="FA-INV-REV-001"):
    """正式联合创建进项原票与资产；真实同账供应商，价税行与票面一致。"""
    supplier_name = f"合成供应商-{invoice_no}"
    supplier_id, _ = api_create_supplier(client, H, name=supplier_name)
    body = {
        "certification_status": "n_a",
        "is_red_invoice": False,
        "invoice_no": invoice_no,
        "direction": "in",
        "invoice_type": "ordinary",
        "tax_rate": "0.13",
        "amount_with_tax": "11300.00",
        "tax_amount": "1300.00",
        "counterparty_name": supplier_name,
        "seller_name": supplier_name,
        "buyer_name": "测试公司",
        "partner_id": supplier_id,
        "issue_date": "2026-06-19",
        "items": [{"product_id": pid, "quantity": 1, "unit_price": "10000.00", "tax_rate": "0.13",
                   "tax_amount": "1300.00", "amount_with_tax": "11300.00"}],
        "fixed_asset": {
            "depreciation_method": "年限平均法", "accumulated_depreciation": 0,
            "asset_status": "在用", "category": "电子设备",
            "asset_code": f"FA-{invoice_no}",
            "asset_name": "红冲去向测试设备",
            "salvage_rate": "0.05",
            "useful_life": 60,
            "start_date": "2026-06-19",
        },
    }
    resp = client.post("/api/invoices/quick", json=body, headers=H)
    assert resp.status_code == 200, resp.text
    data = _extract_data(resp.json())
    return get_entity_id(resp.json()), data["fixed_asset"]["id"]


def _create_red_invoice(client, orig_invoice_id, asset_id, invoice_no="FA-INV-REV-RED"):
    """实际红票登记，明确整单开票错误，不另建资产、不推断退款。"""
    found = client.get(f"/api/invoices/{orig_invoice_id}", headers=H)
    assert found.status_code == 200, found.text
    blue = _extract_data(found.json())
    assert blue["related_order_type"] == "fixed_asset" and blue["related_order_id"] == asset_id
    body = {
        "invoice_no": invoice_no,
        "direction": "in",
        "invoice_type": "ordinary",
        "amount_without_tax": "-10000.00",
        "tax_amount": "-1300.00",
        "amount_with_tax": "-11300.00",
        "tax_rate": "0.13",
        "counterparty_name": blue["counterparty_name"],
        # Synthetic invoice parties were explicitly set when creating the blue invoice;
        # the read DTO does not expose separate seller_name / buyer_name fields.
        "seller_name": blue["counterparty_name"],
        "buyer_name": "测试公司",
        "issue_date": "2026-06-20",
        "related_order_id": asset_id,
        "related_order_type": "fixed_asset",
        "is_red_invoice": True,
        "related_original_invoice_id": orig_invoice_id,
        "change_type": "correction",
        "certification_status": "n_a",
        "items": [],
    }
    resp = client.post("/api/invoices", json=body, headers=H)
    assert resp.status_code in (200, 201), resp.text
    return get_entity_id(resp.json())


def _moves(db, asset_id):
    return db.query(AccountMove).filter(
        AccountMove.source_id == asset_id,
        AccountMove.source_type.in_(["fixed_asset_purchase", "fixed_asset"]),
    ).all()


def _line_amounts(db, move_id):
    return Counter((line.ledger_account_id, line.debit_l2, line.credit_l2)
                   for line in db.query(AccountMoveLine).filter_by(move_id=move_id))


def _business_rows(db):
    """完整物理业务行，不把真实失败/认证审计日志当业务写入。"""
    return tuple((name, rows) for name, rows in _snapshot(db)
                 if name not in {"operation_logs", "auth_audit_logs", "user_tokens"})


def test_reverse_fixed_asset_invoice_marks_asset_reversed_keeps_card(client, db, fresh_tables):
    """红冲带资产的进项票：原卡与原券保留，状态与实际红票日同步。"""
    pid = _create_product(client)
    invoice_id, asset_id = _create_asset_invoice(client, pid)
    red_invoice_id = _create_red_invoice(client, invoice_id, asset_id)
    before = business_snapshot(db)
    original, = _moves(db, asset_id)
    original_id = original.id
    original_lines = _line_amounts(db, original_id)
    assert original.state == "posted" and not original.is_reversal
    assert original.date_l1 == date(2026, 6, 19)

    resp = client.post(f"/api/invoices/{invoice_id}/reverse",
                       json={"red_invoice_id": red_invoice_id, "reason": "测试冲红"}, headers=H)
    assert resp.status_code == 200, resp.text
    cascade = _extract_data(resp.json())["cascade"]
    assert any(f"实际原购入资产#{asset_id}按红票实际日期冲红" in msg for msg in cascade), cascade

    db.expire_all()
    asset = db.query(models.FixedAsset).filter_by(account_id=1, id=asset_id).one()
    assert asset.original_value_l1 == Decimal("11300.00")
    assert asset.status == "已冲红"
    moves = _moves(db, asset_id)
    positive = [m for m in moves if not m.is_reversal]
    reversal = [m for m in moves if m.is_reversal]
    assert len(positive) == len(reversal) == 1
    assert positive[0].id == original_id and positive[0].state == "posted"
    assert _line_amounts(db, original_id) == original_lines
    red_move = reversal[0]
    assert red_move.source_type == "fixed_asset_purchase"
    assert red_move.reversed_entry_id == original_id and red_move.ledger_id == original.ledger_id
    assert red_move.date_l1 == date(2026, 6, 20) and red_move.state == "posted"
    assert _line_amounts(db, red_move.id) == Counter({
        (account, credit, debit): count for (account, debit, credit), count in original_lines.items()
    })
    orig = db.get(models.Invoice, invoice_id)
    red = db.get(models.Invoice, red_invoice_id)
    assert orig.is_reversed and red.is_red_invoice and red.booked_date_l1 == red_move.date_l1
    assert orig.related_order_id == red.related_order_id == asset_id
    assert orig.amount_with_tax_l1 == Decimal("11300.00") and red.amount_with_tax_l1 == Decimal("-11300.00")
    after = business_snapshot(db)
    assert after["stock"] == before["stock"] and after["bank"] == before["bank"]
    assert after["bank_txs"] == before["bank_txs"] and after["payments"] == before["payments"]
    assert after["net"] == {}


def test_reverse_fixed_asset_invoice_missing_asset_card_skips(client, db, fresh_tables):
    """旧原件确有原票原券但缺资产卡：正式拒绝，不能跳过缺证后标记原票已冲。"""
    pid = _create_product(client)
    orig_id, asset_id = _create_asset_invoice(client, pid)
    red_id = _create_red_invoice(client, orig_id, asset_id)
    asset = db.get(models.FixedAsset, asset_id)
    original, = _moves(db, asset_id)
    assert asset.status == "在用" and original.state == "posted" and not original.is_reversal
    original_id = original.id
    original_engine = db.get_bind()
    original_rows = _physical(original_engine)
    db.load_history((asset, None))
    assert db.get_bind() is not original_engine
    assert _physical(original_engine) == original_rows
    assert db.get(models.FixedAsset, asset_id) is None
    assert db.get(models.Invoice, orig_id).related_order_id == asset_id
    before = _business_rows(db)

    resp = client.post(f"/api/invoices/{orig_id}/reverse",
                       json={"red_invoice_id": red_id, "reason": "资产已不存在的红冲"}, headers=H)
    assert resp.status_code == 422, resp.text
    error = resp.json()["error"]
    assert error["code"] == "VALIDATION_ERROR"
    assert "原票关联业务不属于当前账套" in error["data"]["details"]
    assert _business_rows(db) == before
    assert db.get(models.FixedAsset, asset_id) is None
    orig = db.get(models.Invoice, orig_id)
    red = db.get(models.Invoice, red_id)
    assert not orig.is_reversed and red.booked_date_l1 is None
    survivor, = _moves(db, asset_id)
    assert survivor.id == original_id and survivor.state == "posted" and not survivor.is_reversal
    assert _physical(original_engine) == original_rows


def test_reverse_fixed_asset_invoice_missing_original_voucher_leaves_every_fact(client, db, fresh_tables):
    """原卡仍存在但原券真实来源丢失：须专用凭证链拒绝，原事实不变。"""
    pid = _create_product(client)
    orig_id, asset_id = _create_asset_invoice(client, pid)
    red_id = _create_red_invoice(client, orig_id, asset_id)
    original, = _moves(db, asset_id)
    original_id = original.id
    original_engine = db.get_bind()
    original_rows = _physical(original_engine)
    db.load_history((original, {"source_id": None}))
    assert db.get_bind() is not original_engine
    assert _physical(original_engine) == original_rows
    missing_source = db.get(AccountMove, original_id)
    assert missing_source.state == "posted" and missing_source.source_id is None
    assert db.get(models.FixedAsset, asset_id).status == "在用"
    assert _moves(db, asset_id) == []
    before = _business_rows(db)
    response = client.post(f"/api/invoices/{orig_id}/reverse",
                           headers=H, json={"red_invoice_id": red_id, "reason": "旧原券来源缺失"})
    assert response.status_code == 422, response.text
    error = response.json()["error"]
    assert error["code"] == "JOURNAL_REVERSAL_INVALID"
    assert error["data"]["details"] == "原固定资产购置凭证不唯一或日期不明"
    assert _business_rows(db) == before
    assert db.get(models.FixedAsset, asset_id).status == "在用"
    assert db.get(models.FixedAsset, asset_id).original_value_l1 == Decimal("11300.00")
    assert not db.get(models.Invoice, orig_id).is_reversed
    assert db.get(models.Invoice, red_id).booked_date_l1 is None
    assert db.get(AccountMove, original_id).source_id is None
    assert not db.query(AccountMove).filter_by(reversed_entry_id=original_id).count()
    assert _physical(original_engine) == original_rows
