"""固定资产发票复合接口测试 - TDD 循环

Behavior 1: 发票含税金额 = 资产原值（强一致）
Behavior 2: 发票金额三件套自动计算且平衡
Behavior 3: 事务回滚：资产创建失败 → 发票也撤销
Behavior 4: 发票号码重复 → 整体拒绝
Behavior 5: 返回值包含发票和资产完整信息
Behavior 6: 更新发票金额 → 资产原值自动同步
Behavior 7: 删除发票 → 关联资产自动删除
Behavior 8: 更新资产原值 → 发票金额自动同步
Behavior 9: 删除资产 → 关联发票清空
Behavior 10: 发票金额计算使用 AccountingEngine
"""

import pytest
from decimal import Decimal

from test_support.http_client import IsolatedTestClient as TestClient

from main import app
from database import Base
import database
import models
from helpers import get_entity_id


def _extract_data(resp_json):
    """从 AI Gateway 响应中提取 data 字段"""
    if isinstance(resp_json, dict) and "entity" in resp_json and isinstance(resp_json.get("entity"), dict):
        ent = resp_json["entity"]
        if "data" in ent:
            return ent["data"]
    if isinstance(resp_json, dict) and "data" in resp_json:
        return resp_json["data"]
    return resp_json



# 测试数据库（文件 SQLite，唯一路径）：临时库与会话工厂由 db_builder 一并返回，
# 不再在导入期另建一个 sessionmaker。
from test_support.db_builder import make_temp_file_db
test_engine, TestingSessionLocal, _db_cleanup = make_temp_file_db("invasset_")


@pytest.fixture(autouse=True)
def setup_db(monkeypatch):
    """Own a synthetic DB; application transport always uses the physical guarded engine."""
    from sqlalchemy.orm import sessionmaker
    from factories import ensure_default_account

    Base.metadata.create_all(bind=test_engine)
    database.run_schema_migrations(test_engine)
    database.verify_schema_matches_models(test_engine)
    with TestingSessionLocal() as fixture_db:
        ensure_default_account(fixture_db)

    guarded = database._make_engine(str(test_engine.url))
    session_factory = sessionmaker(bind=guarded, class_=database.SecureSession, autoflush=False)
    monkeypatch.setattr(database, '_engine', guarded)
    monkeypatch.setattr(database, 'SessionLocal', session_factory)
    # No get_db override or middleware bypass: the HTTP API must observe DML and
    # enforce the same real ledger authority as production.
    try:
        yield
    finally:
        guarded.dispose()
        Base.metadata.drop_all(bind=test_engine)


@pytest.fixture
def db(setup_db):
    """Independent read/fixture session on the same exact temporary database."""
    with TestingSessionLocal() as session:
        yield session


# ── 隔离验证测试 ──

@pytest.fixture(scope="module")
def prod_db_url():
    """隔离验证的基线：module 级 fixture 先于 function 级 setup_db 装配，此时读到的
    仍是生产 engine；写进模块常量会在导入期取值、被 setup_db 的 monkeypatch 甩开。"""
    return str(database.get_engine().url)


@pytest.mark.golden
def test_database_isolation(prod_db_url):
    """验证测试数据库与生产数据库完全隔离"""
    # 测试 engine 应该指向临时数据库
    test_url = str(test_engine.url)
    assert "invasset_" in test_url, f"测试 engine 未指向测试数据库: {test_url}"

    # 生产 engine URL 应该指向原始数据库
    assert "invasset_" not in prod_db_url, f"生产 engine 被污染: {prod_db_url}"

    # 两者应该不同
    assert test_url != prod_db_url, "测试数据库与生产数据库路径相同"


@pytest.fixture
def client(setup_db):
    """The actual API receives a genuine synthetic admin token, not a fake operator."""
    from test_support.auth import test_auth_headers
    with TestClient(app, token_provider=lambda: test_auth_headers(
            account_id=1, session_factory=TestingSessionLocal)) as c:
        c.headers.update({"X-Operator": "user"})
        yield c


# ── 辅助函数 ──

def _create_product(client):
    resp = client.post("/api/products", json={
        "min_stock": 0, "track_inventory": True, "initial_stock": 0,
        "name": "测试商品", "sku": "TEST-SKU", "category": "测试",
        "unit": "个", "purchase_price": 100, "sale_price": 200,
    }, headers={"X-Account-ID": "1"})
    assert resp.status_code == 200
    return get_entity_id(resp.json())


# ── Behavior 1: 发票含税金额 = 资产原值（Critical）──

@pytest.mark.golden
def test_invoice_amount_equals_asset_original_value(client):
    """发票含税金额必须等于固定资产原值，由代码强保证"""
    pid = _create_product(client)
    response = client.post("/api/invoices/quick", json={

        "certification_status": 'n_a',
        "is_red_invoice": False,
        "invoice_no": "FA-INV-001",
        "direction": "in",
        "invoice_type": "ordinary",
        "tax_rate": 0.13,
        "amount_with_tax": 11300,
        "tax_amount": 1300,
        "counterparty_name": "供应商A",
        "seller_name": "供应商A",
        "buyer_name": "测试公司",
        "issue_date": "2026-06-19",
        "items": [{"product_id": pid, "quantity": 1, "unit_price": 100, "tax_rate": 0.13,
                   "tax_amount": 1300, "amount_with_tax": 11300}],
        "purchase_order_action": "auto_create",
        "fixed_asset": {
            "depreciation_method": '年限平均法', "accumulated_depreciation": 0, "status": '在用', "tax_rate": 0, "payment_method": 'company',
            "asset_code": "FA-001",
            "asset_name": "测试设备",
            "salvage_rate": 0.05,
            "useful_life": 60,
            "start_date": "2026-06-19"
        }
    }, headers={"X-Account-ID": "1"})

    assert response.status_code == 200
    data = _extract_data(response.json())

    invoice_amount = Decimal(data["amount_with_tax"])
    asset_value = Decimal(data["fixed_asset"]["original_value"])
    line = data["items"][0]

    assert invoice_amount == asset_value == Decimal("11300.00"), \
        f"发票金额 {invoice_amount} != 资产原值 {asset_value}"
    assert Decimal(str(line["tax_amount"])) == Decimal("1300.00")
    assert Decimal(str(line["amount_with_tax"])) == Decimal("11300.00")


def test_fixed_asset_invoice_skips_line_total_validation(client):
    """固定资产票的占位明细不参与行合计，原值以整票金额为准（ADR-0004 例外）"""
    pid = _create_product(client)
    response = client.post("/api/invoices/quick", json={

        "certification_status": 'n_a',
        "is_red_invoice": False,
        "invoice_no": "FA-LINE-001",
        "direction": "in",
        "invoice_type": "ordinary",
        "tax_rate": 0.13,
        "amount_with_tax": 11300,
        "tax_amount": 1300,
        "counterparty_name": "供应商A",
        "seller_name": "供应商A",
        "buyer_name": "测试公司",
        "issue_date": "2026-06-19",
        "items": [{
            "product_id": pid, "quantity": 1, "unit_price": 100, "tax_rate": 0.13,
            "tax_amount": 13, "amount_with_tax": 113,
        }],
        "fixed_asset": {
            "depreciation_method": '年限平均法', "accumulated_depreciation": 0, "status": '在用', "tax_rate": 0, "payment_method": 'company',
            "asset_code": "FA-LINE-001",
            "asset_name": "测试设备",
            "salvage_rate": 0.05,
            "useful_life": 60,
            "start_date": "2026-06-19",
        },
    }, headers={"X-Account-ID": "1"})

    assert response.status_code == 200, response.text
    data = _extract_data(response.json())
    assert data["related_order_type"] == "fixed_asset"
    assert Decimal(data["fixed_asset"]["original_value"]) == Decimal("11300.00")


# ── Behavior 2: 发票金额三件套自动计算且平衡（Critical）──


# ── Behavior 3: 事务回滚 — 资产创建失败 → 发票也撤销（High）──

@pytest.mark.golden
def test_rollback_on_duplicate_invoice(client, db):
    """发票号码重复时，整个事务回滚：第一张发票保留、第二张与它的资产都不落库。

    原来只做存在性断言（`any(...)` / `not any(...)`），
    数量错了也看不出来；这里补 db 侧精确计数。
    """
    pid = _create_product(client)
    body1 = {

        "certification_status": 'n_a',
        "is_red_invoice": False,
        "invoice_no": "FA-INV-ROLLBACK",
        "direction": "in",
        "invoice_type": "ordinary",
        "tax_rate": 0.13,
        "amount_with_tax": 11300,
        "tax_amount": 1300,
        "counterparty_name": "供应商C",
        "seller_name": "供应商C",
        "buyer_name": "测试公司",
        "issue_date": "2026-06-19",
        "items": [{"product_id": pid, "quantity": 1, "unit_price": 100, "tax_rate": 0.13,
                   "tax_amount": 1300, "amount_with_tax": 11300}],
        "purchase_order_action": "auto_create",
        "fixed_asset": {
            "depreciation_method": '年限平均法', "accumulated_depreciation": 0, "status": '在用', "tax_rate": 0, "payment_method": 'company',
            "asset_code": "FA-ROLLBACK",
            "asset_name": "设备C",
            "salvage_rate": 0.05,
            "useful_life": 60,
            "start_date": "2026-06-19"
        }
    }
    response1 = client.post("/api/invoices/quick", json=body1, headers={"X-Account-ID": "1"})
    assert response1.status_code == 200, response1.text

    body2 = {

        "certification_status": 'n_a',
        "is_red_invoice": False,
        "invoice_no": "FA-INV-ROLLBACK",
        "direction": "in",
        "invoice_type": "ordinary",
        "tax_rate": 0.13,
        "amount_with_tax": 5650,
        "tax_amount": 650,
        "counterparty_name": "供应商D",
        "seller_name": "供应商D",
        "buyer_name": "测试公司",
        "issue_date": "2026-06-19",
        "items": [{"product_id": pid, "quantity": 1, "unit_price": 100, "tax_rate": 0.13,
                   "tax_amount": 650, "amount_with_tax": 5650}],
        "purchase_order_action": "auto_create",
        "fixed_asset": {
            "depreciation_method": '年限平均法', "accumulated_depreciation": 0, "status": '在用', "tax_rate": 0, "payment_method": 'company',
            "asset_code": "FA-ROLLBACK-2",
            "asset_name": "设备D",
            "salvage_rate": 0.05,
            "useful_life": 36,
            "start_date": "2026-06-19"
        }
    }
    response2 = client.post("/api/invoices/quick", json=body2, headers={"X-Account-ID": "1"})
    assert response2.status_code == 409, response2.text

    invoice_list = client.get("/api/invoices", headers={"X-Account-ID": "1"})
    assert invoice_list.status_code == 200
    invoices = invoice_list.json()["items"]
    assert any(inv["invoice_no"] == "FA-INV-ROLLBACK" for inv in invoices)

    asset_list = client.get("/api/fixed-assets", headers={"X-Account-ID": "1"})
    assert asset_list.status_code == 200
    assets = asset_list.json()["items"]
    assert not any(a["asset_code"] == "FA-ROLLBACK-2" for a in assets)

    # 精确计数：第一张发票与它的资产各恰好 1 条，第二张（409）一条都不落
    db.expire_all()
    assert db.query(models.Invoice).filter(
        models.Invoice.invoice_no == "FA-INV-ROLLBACK").count() == 1
    assert db.query(models.FixedAsset).filter(
        models.FixedAsset.asset_code == "FA-ROLLBACK").count() == 1
    assert db.query(models.FixedAsset).filter(
        models.FixedAsset.asset_code == "FA-ROLLBACK-2").count() == 0


# ── Behavior 4: 发票号码重复 → 整体拒绝（Medium）──

@pytest.mark.golden
def test_duplicate_invoice_number_returns_structured_error(client):
    """发票号码重复时返回结构化错误，包含错误码和AI指令"""
    pid = _create_product(client)
    client.post("/api/invoices/quick", json={

        "certification_status": 'n_a',
        "is_red_invoice": False,
        "invoice_no": "FA-INV-DUP",
        "direction": "in",
        "invoice_type": "ordinary",
        "tax_rate": 0.13,
        "amount_with_tax": 11300,
        "tax_amount": 1300,
        "counterparty_name": "供应商E",
        "seller_name": "供应商E",
        "buyer_name": "测试公司",
        "issue_date": "2026-06-19",
        "items": [{"product_id": pid, "quantity": 1, "unit_price": 100, "tax_rate": 0.13,
                   "tax_amount": 1300, "amount_with_tax": 11300}],
        "purchase_order_action": "auto_create",
        "fixed_asset": {
            "depreciation_method": '年限平均法', "accumulated_depreciation": 0, "status": '在用', "tax_rate": 0, "payment_method": 'company',
            "asset_code": "FA-DUP",
            "asset_name": "设备E",
            "salvage_rate": 0.05,
            "useful_life": 60,
            "start_date": "2026-06-19"
        }
    }, headers={"X-Account-ID": "1"})

    response = client.post("/api/invoices/quick", json={

        "certification_status": 'n_a',
        "is_red_invoice": False,
        "invoice_no": "FA-INV-DUP",
        "direction": "in",
        "invoice_type": "ordinary",
        "tax_rate": 0.13,
        "amount_with_tax": 5650,
        "tax_amount": 650,
        "counterparty_name": "供应商F",
        "seller_name": "供应商F",
        "buyer_name": "测试公司",
        "issue_date": "2026-06-19",
        "items": [{"product_id": pid, "quantity": 1, "unit_price": 100, "tax_rate": 0.13,
                   "tax_amount": 650, "amount_with_tax": 5650}],
        "purchase_order_action": "auto_create",
        "fixed_asset": {
            "depreciation_method": '年限平均法', "accumulated_depreciation": 0, "status": '在用', "tax_rate": 0, "payment_method": 'company',
            "asset_code": "FA-DUP-2",
            "asset_name": "设备F",
            "salvage_rate": 0.05,
            "useful_life": 36,
            "start_date": "2026-06-19"
        }
    }, headers={"X-Account-ID": "1"})

    assert response.status_code == 409
    error = response.json()["error"]
    assert error["code"] == "INVOICE_DUPLICATE_NUMBER"
    assert "FA-INV-DUP" in error["message"]
    assert "STOP_RETRYING" in error["ai_instruction"]


# ── Behavior 5: 返回值包含发票和资产完整信息（Medium）──

@pytest.mark.golden
def test_response_contains_complete_invoice_and_asset_info(client):
    """返回值包含发票和资产的完整信息，包括关联ID"""
    pid = _create_product(client)
    response = client.post("/api/invoices/quick", json={

        "certification_status": 'n_a',
        "is_red_invoice": False,
        "invoice_no": "FA-INV-COMPLETE",
        "direction": "in",
        "invoice_type": "special",
        "tax_rate": 0.09,
        "amount_with_tax": 10900,
        "tax_amount": 900,
        "counterparty_name": "供应商G",
        "seller_name": "供应商G",
        "buyer_name": "测试公司",
        "issue_date": "2026-06-19",
        "notes": "测试完整信息",
        "items": [{"product_id": pid, "quantity": 1, "unit_price": 100, "tax_rate": 0.09,
                   "tax_amount": 900, "amount_with_tax": 10900}],
        "purchase_order_action": "auto_create",
        "fixed_asset": {
            "accumulated_depreciation": 0, "status": '在用', "tax_rate": 0, "payment_method": 'company',
            "asset_code": "FA-COMPLETE",
            "asset_name": "完整设备",
            "category": "机器设备",
            "salvage_rate": 0.10,
            "useful_life": 120,
            "depreciation_method": "双倍余额递减法",
            "start_date": "2026-07-01",
            "asset_status": "在用"
        }
    }, headers={"X-Account-ID": "1"})

    assert response.status_code == 200
    data = _extract_data(response.json())

    inv = data
    assert inv["invoice_no"] == "FA-INV-COMPLETE"
    assert inv["direction"] == "in"
    assert inv["invoice_type"] == "special"
    assert inv["tax_rate"] == 0.09
    assert inv["amount_without_tax"] == 10000.0
    assert inv["tax_amount"] == 900.0
    assert inv["amount_with_tax"] == 10900.0
    assert inv["counterparty_name"] == "供应商G"
    assert inv["notes"] == "测试完整信息"
    assert inv["related_order_type"] == "fixed_asset"
    assert inv["related_order_id"] is not None

    asset = data["fixed_asset"]
    assert asset["asset_code"] == "FA-COMPLETE"
    assert asset["name"] == "完整设备"
    assert asset["original_value"] == "10900.00"
    assert asset["start_date"] == "2026-07-01"

    assert inv["related_order_id"] == asset["id"]


# ═══════════════════════════════════════════════════════════
# Behavior 6-9: 更新/删除联动
# ═══════════════════════════════════════════════════════════

# ── Behavior 7: 冲红发票 → 原发票标记为已冲红，资产保留（High）──

@pytest.mark.parametrize("mode", ["same_month", "next_month", "closed_original", "closed_red", "wrong_voucher_date"])
def test_reverse_invoice_keeps_asset(client, db, monkeypatch, mode):
    """真实完整红票可用其日期；原/新关期或故意伪日期仍整笔回滚。"""
    from datetime import date
    from models_finance import AccountMove, AccountPeriod, Ledger
    from rules.runtime_checks import check_as15

    pid = _create_product(client)
    body = {

        "certification_status": 'n_a',
        "is_red_invoice": False,
        "invoice_no": "FA-INV-DEL",
        "direction": "in",
        "invoice_type": "ordinary",
        "tax_rate": 0.13,
        "amount_with_tax": 11300,
        "tax_amount": 1300,
        "counterparty_name": "供应商I",
        "seller_name": "供应商I",
        "buyer_name": "测试公司",
        "issue_date": "2026-06-19",
        "items": [{"product_id": pid, "quantity": 1, "unit_price": 100, "tax_rate": 0.13,
                   "tax_amount": 1300, "amount_with_tax": 11300}],
        "purchase_order_action": "auto_create",
        "fixed_asset": {
            "depreciation_method": '年限平均法', "accumulated_depreciation": 0, "status": '在用', "tax_rate": 0, "payment_method": 'company',
            "asset_code": "FA-DEL",
            "asset_name": "待删除设备",
            "salvage_rate": 0.05,
            "useful_life": 60,
            "start_date": "2026-06-19"
        }
    }
    create_resp = client.post("/api/invoices/quick", json=body, headers={"X-Account-ID": "1"})
    assert create_resp.status_code == 200, create_resp.text
    cr_data = _extract_data(create_resp.json())
    invoice_id = get_entity_id(create_resp.json())
    asset_id = cr_data["fixed_asset"]["id"]

    # 用户先独立录入红字固定资产发票
    red_body = {
        "invoice_no": "FA-DEL-RED",
        "direction": "in",
        "invoice_type": "ordinary",
        "amount_without_tax": -10000,
        "tax_amount": -1300,
        "amount_with_tax": -11300,
        "tax_rate": 0.13,
        "counterparty_name": "测试供应商",
        "seller_name": "测试供应商",
        "buyer_name": "测试公司",
        "issue_date": "2026-06-20" if mode == "same_month" else "2026-07-20",
        "related_order_id": asset_id,
        "related_order_type": "fixed_asset",
        "is_red_invoice": True,
        "related_original_invoice_id": invoice_id,
        "certification_status": "n_a",
    }
    red_resp = client.post("/api/invoices", json=red_body, headers={"X-Account-ID": "1"})
    assert red_resp.status_code in (200, 201), red_resp.text
    red_invoice_id = get_entity_id(red_resp.json())
    ledger = db.query(Ledger).filter_by(account_uid=db.get(models.Account, 1).ledger_uid).one()
    orig_move = db.query(AccountMove).filter_by(ledger_id=ledger.id, source_id=asset_id,
        source_type="fixed_asset_purchase", state="posted", is_reversal=False).one()
    original_id = orig_move.id
    if mode in ("closed_original", "closed_red"):
        month = 6 if mode == "closed_original" else 7
        db.add(AccountPeriod(ledger_id=ledger.id, name=f"2026-{month:02d}", state="closed",
            date_start=date(2026, month, 1), date_end=date(2026, month, 30 if month == 6 else 31)))
        db.commit()
    elif mode == "wrong_voucher_date":
        # Preserve the real engine and intentionally supply a wrong date at
        # the actual posting seam; the source-based AS-15 guard must reject.
        import finance_integration
        real_reverse = finance_integration.reverse_journal
        def wrong_date(*args, **kwargs):
            kwargs["reversal_date"] = date(2026, 7, 21)
            return real_reverse(*args, **kwargs)
        monkeypatch.setattr(finance_integration, "reverse_journal", wrong_date)
    from crud.business_settlement import fixed_asset_purchase_payable
    assert fixed_asset_purchase_payable(db, 1, asset_id) == (Decimal("11300"), Decimal("0"))
    before = db.query(AccountMove).count()
    db.rollback()
    from commands import impact_runtime
    from commands.fixed_asset_commands import ReverseFixedAssetPurchase
    from commands.orders import ReverseInvoice
    from errors import BusinessError, ErrorCode
    observed_child = []
    actual_prepare = impact_runtime.prepare_impact_frame
    expected_dates = (date(2026, 6, 19), date.fromisoformat(red_body["issue_date"]))

    def observe_child(working_db, cmd, declaration, *, nested):
        frame = actual_prepare(working_db, cmd, declaration, nested=nested)
        if isinstance(cmd, ReverseFixedAssetPurchase):
            assert frame.parent is not None
            assert isinstance(frame.parent.dispatch_cmd, ReverseInvoice)
            assert frame.parent.plan.scope == frame.plan.scope
            assert frame.dispatch_cmd is cmd
            assert impact_runtime.resolved_plan_fact_dates(cmd, working_db) == expected_dates
            with pytest.raises(BusinessError) as borrowed_parent:
                impact_runtime.resolved_plan_fact_dates(frame.parent.dispatch_cmd, working_db)
            assert borrowed_parent.value.code is ErrorCode.RULE_VIOLATION
            assert borrowed_parent.value.data["violations"][0]["rule_id"] == "INVALID_IMPACT_PLAN"
            observed_child.append(expected_dates)
        return frame

    monkeypatch.setattr(impact_runtime, "prepare_impact_frame", observe_child)
    reverse_resp = client.post(f"/api/invoices/{invoice_id}/reverse",
                               json={"red_invoice_id": red_invoice_id, "reason": "测试冲红"},
                               headers={"X-Account-ID": "1"})
    # A closed red period is rejected by the parent before the child.
    # A closed original period must reach the child's exact two-date plan.
    assert observed_child == ([] if mode == "closed_red" else [expected_dates])
    db.expire_all()
    if mode in ("closed_original", "closed_red", "wrong_voucher_date"):
        error = reverse_resp.json()["error"]
        assert error["code"] == ("RULE_VIOLATION" if mode == "wrong_voucher_date" else "PERIOD_CLOSED"), reverse_resp.text
        assert ("AS-15" in error["message"]) == (mode == "wrong_voucher_date"), error
        assert db.query(AccountMove).count() == before
        assert db.get(models.Invoice, red_invoice_id).booked_date_l1 is None
        assert not db.get(models.Invoice, invoice_id).is_reversed
        assert db.get(models.FixedAsset, asset_id).status == "在用"
        return
    else:
        assert mode in ("same_month", "next_month")
    assert reverse_resp.status_code == 200, reverse_resp.text
    reversed_move = db.query(AccountMove).filter_by(reversed_entry_id=original_id, is_reversal=True, state="posted").one()
    assert reversed_move.date_l1 == date.fromisoformat(red_body["issue_date"])
    assert db.get(AccountMove, original_id).date_l1 == date(2026, 6, 19)
    assert db.get(models.Invoice, red_invoice_id).booked_date_l1 == reversed_move.date_l1
    assert db.get(models.Invoice, invoice_id).is_reversed
    assert db.get(models.FixedAsset, asset_id).status == "已冲红"
    assert check_as15(db, {"move_id": reversed_move.id}) == []

    # 实际原券与反向券按借贷净额抵销，已冲红购置不得再挂一笔付款。
    from models import Payment, PersonalAdvance
    assert fixed_asset_purchase_payable(db, 1, asset_id) == (Decimal("0"), Decimal("0"))
    counts = tuple(db.query(model).count() for model in (Payment, PersonalAdvance, AccountMove))
    db.rollback()
    payment = client.post("/api/payments", json={
        "payment_type": "purchase", "related_entity_type": "fixed_asset",
        "related_entity_id": asset_id, "amount": "1.00", "payment_method": "private_advance",
        "advancer_name": "测试垫付人", "payment_date": "2026-08-01",
        "description": "已冲红资产不得再付款", "withholding_tax_amount": 0,
    }, headers={"X-Account-ID": "1"})
    assert payment.status_code == 422, payment.text
    db.expire_all()
    assert tuple(db.query(model).count() for model in (Payment, PersonalAdvance, AccountMove)) == counts

    # 冲红后原发票标记为已冲红，红字发票由用户录入
    invoice_list = client.get("/api/invoices", headers={"X-Account-ID": "1"})
    assert invoice_list.status_code == 200
    assert any(i.get("id") == red_invoice_id for i in invoice_list.json()["items"])

    asset_list = client.get("/api/fixed-assets", headers={"X-Account-ID": "1"})
    assert asset_list.status_code == 200
    assets = asset_list.json()["items"]
    assert any(a["id"] == asset_id for a in assets)

    # Close both actual dates *after* this exact original succeeded. The
    # formal parent replay remains a historical readback, not a new child
    # reversal authorized to write into a closed period.
    from models_finance import AccountMoveLine
    from sqlalchemy import select
    reversal_id = reversed_move.id
    reversed_day = reversed_move.date_l1
    for month in sorted({6, reversed_day.month}):
        db.add(AccountPeriod(ledger_id=ledger.id, name=f"2026-{month:02d}", state="closed",
            date_start=date(2026, month, 1), date_end=date(2026, month, 30 if month == 6 else 31)))
    db.commit()

    def financial_facts():
        # Exact physical persisted rows, not merely a success response/count.
        tables = (models.Invoice.__table__, models.FixedAsset.__table__,
                  AccountMove.__table__, AccountMoveLine.__table__,
                  Payment.__table__, PersonalAdvance.__table__)
        return tuple(tuple(tuple(row) for row in db.execute(select(table).order_by(table.c.id)))
                     for table in tables)

    closed_facts = financial_facts()
    db.rollback()
    replay = client.post(f"/api/invoices/{invoice_id}/reverse",
        json={"red_invoice_id": red_invoice_id, "reason": "测试冲红"},
        headers={"X-Account-ID": "1"})
    assert replay.status_code == 200, replay.text
    assert "不重复冲红" in " ".join(_extract_data(replay.json())["cascade"])
    db.expire_all()
    assert financial_facts() == closed_facts
    assert db.query(AccountMove).filter_by(reversed_entry_id=original_id, is_reversal=True,
        state="posted").one().id == reversal_id
    db.rollback()
    different = client.post(f"/api/invoices/{invoice_id}/reverse",
        json={"red_invoice_id": red_invoice_id, "reason": "不同请求不能冒充原次"},
        headers={"X-Account-ID": "1"})
    assert different.status_code == 409, different.text
    assert different.json()["error"]["code"] == "DUPLICATE_ENTRY"
    db.expire_all()
    assert financial_facts() == closed_facts


# ── Behavior 8: 已入账资产与原发票均锁定──

@pytest.mark.golden
def test_update_asset_rejected_keeps_invoice_amount(client):
    """拒绝改写原值时保留原始票面和卡片"""
    pid = _create_product(client)
    body = {

        "certification_status": 'n_a',
        "is_red_invoice": False,
        "invoice_no": "FA-INV-SYNC",
        "direction": "in",
        "invoice_type": "ordinary",
        "tax_rate": 0.13,
        "amount_with_tax": 11300,
        "tax_amount": 1300,
        "counterparty_name": "供应商J",
        "seller_name": "供应商J",
        "buyer_name": "测试公司",
        "issue_date": "2026-06-19",
        "items": [{"product_id": pid, "quantity": 1, "unit_price": 100, "tax_rate": 0.13,
                   "tax_amount": 1300, "amount_with_tax": 11300}],
        "purchase_order_action": "auto_create",
        "fixed_asset": {
            "depreciation_method": '年限平均法', "accumulated_depreciation": 0, "status": '在用', "tax_rate": 0, "payment_method": 'company',
            "asset_code": "FA-SYNC",
            "asset_name": "同步设备",
            "salvage_rate": 0.05,
            "useful_life": 60,
            "start_date": "2026-06-19"
        }
    }
    create_resp = client.post("/api/invoices/quick", json=body, headers={"X-Account-ID": "1"})
    assert create_resp.status_code == 200
    cr_data = _extract_data(create_resp.json())
    asset_id = cr_data["fixed_asset"]["id"]

    update_resp = client.put(f"/api/fixed-assets/{asset_id}/with-invoice", json={
        "original_value": 22600, "tax_amount": 2600
    }, headers={"X-Account-ID": "1"})
    assert update_resp.status_code == 403, update_resp.text
    assert update_resp.json()["error"]["code"] == "READONLY_DATA"
    assets = client.get("/api/fixed-assets", headers={"X-Account-ID": "1"}).json()["items"]
    asset = next(row for row in assets if row["id"] == asset_id)
    assert float(asset["original_value"]) == 11300.0
    invoice_id = get_entity_id(create_resp.json())
    inv = client.get(f"/api/invoices/{invoice_id}", headers={"X-Account-ID": "1"}).json()
    assert float(inv["amount_with_tax"]) == 11300.0
    assert float(inv["amount_without_tax"]) == 10000.0
    assert float(inv["tax_amount"]) == 1300.0


# ── Behavior 9: 删除资产 → 关联发票清空（Low）──

def test_delete_asset_rejected_with_guidance(client):
    """R2b/D：DELETE /api/fixed-assets/{id} 是死端点，被引导性错误拒绝。

    资产退出走处置流程（POST /api/fixed-assets/{id}/dispose）；本路由平时被
    只读中间件拦下（本文件 autouse fixture 关掉了中间件），函数体只剩一条
    引导性 raise 兜底，不再提供物理删除。
    """
    pid = _create_product(client)
    body = {

        "certification_status": 'n_a',
        "is_red_invoice": False,
        "invoice_no": "FA-INV-CLEAR",
        "direction": "in",
        "invoice_type": "ordinary",
        "tax_rate": 0.13,
        "amount_with_tax": 11300,
        "tax_amount": 1300,
        "counterparty_name": "供应商K",
        "seller_name": "供应商K",
        "buyer_name": "测试公司",
        "issue_date": "2026-06-19",
        "items": [{"product_id": pid, "quantity": 1, "unit_price": 100, "tax_rate": 0.13,
                   "tax_amount": 1300, "amount_with_tax": 11300}],
        "purchase_order_action": "auto_create",
        "fixed_asset": {
            "depreciation_method": '年限平均法', "accumulated_depreciation": 0, "status": '在用', "tax_rate": 0, "payment_method": 'company',
            "asset_code": "FA-CLEAR",
            "asset_name": "待清空设备",
            "salvage_rate": 0.05,
            "useful_life": 60,
            "start_date": "2026-06-19"
        }
    }
    create_resp = client.post("/api/invoices/quick", json=body, headers={"X-Account-ID": "1"})
    assert create_resp.status_code == 200
    cr_data = _extract_data(create_resp.json())
    invoice_id = get_entity_id(create_resp.json())
    asset_id = cr_data["fixed_asset"]["id"]

    delete_resp = client.delete(f"/api/fixed-assets/{asset_id}", headers={"X-Account-ID": "1"})
    assert delete_resp.status_code == 403, delete_resp.text
    # 正式HTTP中间件先拒绝物理删除，不能为了命中旧handler停用它。
    error = delete_resp.json()["error"]
    assert error["code"] == "READONLY_DATA", error
    assert error["data"] == {"path": f"/api/fixed-assets/{asset_id}", "method": "DELETE"}, error
    assert "固定资产已锁定" in error["message"], error
    assert "/dispose" in error["message"], error

    # 资产未被删除，发票关联未被清空
    invoice_resp = client.get(f"/api/invoices", headers={"X-Account-ID": "1"})
    assert invoice_resp.status_code == 200
    invoices = invoice_resp.json()["items"]
    inv = next((i for i in invoices if i["id"] == invoice_id), None)
    assert inv is not None
    assert inv["related_order_id"] == asset_id
    assert inv["related_order_type"] == "fixed_asset"


# ═══════════════════════════════════════════════════════════
# Behavior 9b: 处置资产后保留购入发票引用
# ═══════════════════════════════════════════════════════════

def test_dispose_asset_preserves_invoice_association(client):
    """处置保留卡片与原始发票的关联。"""
    pid = _create_product(client)
    body = {
        "certification_status": 'n_a',
        "is_red_invoice": False,
        "invoice_no": "FA-INV-DISPOSE",
        "direction": "in",
        "invoice_type": "ordinary",
        "tax_rate": 0.13,
        "amount_with_tax": 11300,
        "tax_amount": 1300,
        "counterparty_name": "供应商R2C",
        "seller_name": "供应商R2C",
        "buyer_name": "测试公司",
        "issue_date": "2026-06-19",
        "items": [{"product_id": pid, "quantity": 1, "unit_price": 10000, "tax_rate": 0.13,
                   "tax_amount": 1300, "amount_with_tax": 11300}],
        "purchase_order_action": "auto_create",
        "fixed_asset": {
            "depreciation_method": '年限平均法', "accumulated_depreciation": 0, "status": '在用', "tax_rate": 0, "payment_method": 'company',
            "asset_code": "FA-DISPOSE",
            "asset_name": "处置留痕设备",
            "salvage_rate": 0.05,
            "useful_life": 60,
            "start_date": "2026-06-19"
        }
    }
    create_resp = client.post("/api/invoices/quick", json=body, headers={"X-Account-ID": "1"})
    assert create_resp.status_code == 200, create_resp.text
    cr_data = _extract_data(create_resp.json())
    invoice_id = get_entity_id(create_resp.json())
    asset_id = cr_data["fixed_asset"]["id"]

    dispose_resp = client.post(
        f"/api/fixed-assets/{asset_id}/dispose?disposal_date=2026-12-31&disposal_price=0",
        headers={"X-Account-ID": "1"})
    assert dispose_resp.status_code == 200, dispose_resp.text

    invoice_resp = client.get("/api/invoices", headers={"X-Account-ID": "1"})
    assert invoice_resp.status_code == 200
    invoices = invoice_resp.json()["items"]
    inv = next((i for i in invoices if i["id"] == invoice_id), None)
    assert inv is not None, "处置后发票应保留可查"
    assert inv["related_order_id"] == asset_id
    assert inv["related_order_type"] == "fixed_asset"


# ═══════════════════════════════════════════════════════════
# Behavior 10: 发票金额计算使用 AccountingEngine
# ═══════════════════════════════════════════════════════════

@pytest.mark.golden
@pytest.mark.parametrize("amount_with_tax, tax_amount, expected_net, expected_tax, code, name, life", [
    pytest.param(11300, 1300, "10000.00", "1300.00", "FA-ENGINE", "引擎测试设备", 60,
                 id="11300 含税"),
    pytest.param(22600, 2600, "20000.00", "2600.00", "FA-INV-002", "测试设备B", 120,
                 id="22600 含税"),
])
def test_invoice_amounts_match_external_input(
        client, amount_with_tax, tax_amount, expected_net, expected_tax, code, name, life):
    """发票不含税金额/税额/价税合计与外部输入一致，且三者自洽。

    两种金额规模走同一建票路径，只换金额与资产参数；
    合并后两个输入都做「不含税 + 税额 == 含税」的平衡校验。
    """
    pid = _create_product(client)

    response = client.post("/api/invoices/quick", json={

        "certification_status": 'n_a',
        "is_red_invoice": False,
        "invoice_no": code,
        "direction": "in",
        "invoice_type": "ordinary",
        "tax_rate": 0.13,
        "amount_with_tax": amount_with_tax,
        "tax_amount": tax_amount,
        "counterparty_name": "供应商L",
        "seller_name": "供应商L",
        "buyer_name": "测试公司",
        "issue_date": "2026-06-19",
        "items": [{"product_id": pid, "quantity": 1, "unit_price": 100, "tax_rate": 0.13,
                   "tax_amount": tax_amount, "amount_with_tax": amount_with_tax}],
        "purchase_order_action": "auto_create",
        "fixed_asset": {
            "depreciation_method": '年限平均法', "accumulated_depreciation": 0,
            "status": '在用', "tax_rate": 0, "payment_method": 'company',
            "asset_code": code,
            "asset_name": name,
            "salvage_rate": 0.05,
            "useful_life": life,
            "start_date": "2026-06-19"
        }
    }, headers={"X-Account-ID": "1"})

    assert response.status_code == 200, response.text
    inv = _extract_data(response.json())

    net = Decimal(str(inv["amount_without_tax"]))
    tax = Decimal(str(inv["tax_amount"]))
    gross = Decimal(str(inv["amount_with_tax"]))
    assert net == Decimal(expected_net), f"不含税金额错误: {net}"
    assert tax == Decimal(expected_tax), f"税额错误: {tax}"
    assert net + tax == gross, f"不含税 {net} + 税额 {tax} ≠ 含税 {gross}"


# ═══════════════════════════════════════════════════════════
# #272：固资建卡路径的标签派生与认证结论取值（红线：要么带数据、要么显式报错）
# ═══════════════════════════════════════════════════════════

def _fa_cmd_kwargs(invoice_no, invoice_type="ordinary", **overrides):
    """CreateInvoiceWithFixedAsset 命令层参数（与收件固资分支同形状：无 confirmed_business 时
    认证结论由调用方显式声明）"""
    from decimal import Decimal as _D
    kwargs = dict(
        invoice_no=invoice_no, direction="in", invoice_type=invoice_type,
        tax_rate=_D("0.13"), amount_with_tax=_D("11300"), tax_amount=_D("1300"),
        counterparty_name="测试供应商", seller_name="测试供应商", buyer_name="测试公司",
        issue_date="2026-06-19", start_date="2026-06-19",
        asset_code=f"FA-{invoice_no}", asset_name="测试设备",
        salvage_rate=_D("0.05"), useful_life=60,
        depreciation_method="年限平均法", asset_status="在用",
        items=[],
        certification_status="n_a",
    )
    kwargs.update(overrides)
    return kwargs


def _dispatch_fa(db, **kwargs):
    from commands.base import dispatch
    from commands.orders import CreateInvoiceWithFixedAsset
    from instance_identity import get_runtime_identity
    from ledger_authority import bind_ledger_authority, ledger_authority_scope
    from ledger_identity import ledger_write_scope
    from test_support.auth import test_auth_headers

    account = db.get(models.Account, 1)
    token = test_auth_headers(account_id=1, db=db)["Authorization"][7:]
    authority = bind_ledger_authority(account.id, account.ledger_uid,
        get_runtime_identity()["instance_id"], token)
    # Direct command tests have no HTTP middleware, but still use the same
    # verified authority and secure application connection; never maintenance mode.
    permission = database._request_write_perm.set(True)
    try:
        with database.SessionLocal() as app_db, ledger_authority_scope(authority), ledger_write_scope((account.id, account.ledger_uid)):
            result = dispatch(CreateInvoiceWithFixedAsset(account_id=1, operator="user", **kwargs), app_db)
            # Successful callers only read the returned invoice id; load it from
            # the independent same-database read session after real commit.
            invoice_id, asset_id = result["invoice"].id, result["asset"].id
        db.expire_all()
        return {"invoice": db.get(models.Invoice, invoice_id),
                "asset": db.get(models.FixedAsset, asset_id)}
    finally:
        database._request_write_perm.reset(permission)


def _blue_original_via_quick(client):
    """经 quick 通道建一张蓝票固资发票，返回 (product_id, invoice_id)"""
    pid = _create_product(client)
    resp = client.post("/api/invoices/quick", json={
        "invoice_no": "FA-272-BLUE",
        "certification_status": "n_a",
        "is_red_invoice": False,
        "direction": "in", "invoice_type": "ordinary",
        "amount_with_tax": 11300, "tax_amount": 1300, "tax_rate": 0.13,
        "counterparty_name": "供应商272", "seller_name": "供应商272",
        "buyer_name": "测试公司", "issue_date": "2026-06-19",
        "items": [{"product_id": pid, "quantity": 1, "unit_price": 10000, "tax_rate": 0.13,
                   "tax_amount": 1300, "amount_with_tax": 11300}],
        "fixed_asset": {
            "asset_code": "FA-272-BLUE", "asset_name": "蓝票设备",
            "salvage_rate": 0.05, "useful_life": 60,
            "depreciation_method": "年限平均法", "start_date": "2026-06-19",
        },
    }, headers={"X-Account-ID": "1"})
    assert resp.status_code == 200, resp.text
    return pid, get_entity_id(resp.json())


def test_red_positive_amount_on_fixed_asset_path_never_gets_normal(client):
    """红字发票经固资路径不得拿到 normal/not_required：票面不是红字形态即报错，
    不再落一张 normal 标签的红票（T4 报告自证的怪癖，#272 修复）"""
    from errors import BusinessError, ErrorCode
    pid, orig_id = _blue_original_via_quick(client)
    db = TestingSessionLocal()
    try:
        with pytest.raises(BusinessError) as exc:
            _dispatch_fa(db, **_fa_cmd_kwargs(
                "FA-272-REDPOS",
                is_red_invoice=True, related_original_invoice_id=orig_id))
        assert exc.value.code == ErrorCode.INVOICE_FACE_INVALID
        db.rollback()
        # 无错标记录：这张红票根本没建出来
        assert db.query(models.Invoice).filter_by(invoice_no="FA-272-REDPOS").first() is None
    finally:
        db.close()


def test_blue_fixed_asset_path_still_normal_not_required(client):
    """成对用例第二条：蓝票经同一固资路径仍拿到 normal/not_required（证明不是一刀切拒建）"""
    pid, orig_id = _blue_original_via_quick(client)
    db = TestingSessionLocal()
    try:
        inv = db.query(models.Invoice).filter_by(invoice_no="FA-272-BLUE").first()
        assert inv is not None
        assert inv.is_red_invoice is False
        assert inv.change_type_l1 == "normal"
        assert inv.review_status_l1 == "not_required"
        assert inv.certification_status_l3 == "n_a"
    finally:
        db.close()


def test_red_fixed_asset_command_requires_original_at_construction():
    """红字命令缺原票引用在构造期即拒绝，与 CreateInvoice 同一契约"""
    from errors import BusinessError, ErrorCode
    from commands.orders import CreateInvoiceWithFixedAsset
    with pytest.raises(BusinessError) as exc:
        CreateInvoiceWithFixedAsset(
            account_id=1, operator="user",
            **_fa_cmd_kwargs("FA-272-REDNOORIG", is_red_invoice=True))
    assert exc.value.code == ErrorCode.TRUTH_SOURCE_FIELD_MISSING


def test_certification_source_missing_raises_instead_of_silent_n_a(client):
    """:821 正靶：无收件确认事实且无显式认证结论 → 报错，不再静默落 n_a、不建记录"""
    from errors import BusinessError, ErrorCode
    db = TestingSessionLocal()
    try:
        kwargs = _fa_cmd_kwargs("FA-272-NOFACT")
        kwargs.pop("certification_status")
        with pytest.raises(BusinessError) as exc:
            _dispatch_fa(db, **kwargs)
        assert exc.value.code == ErrorCode.TRUTH_SOURCE_FIELD_MISSING
        db.rollback()
        assert db.query(models.Invoice).filter_by(invoice_no="FA-272-NOFACT").first() is None
    finally:
        db.close()


def test_certification_from_confirmed_facts_unchanged(client):
    """键存在且为某值 → 原值不变：收件确认事实派生的 certified/pending/n_a 三档维持既有取值"""
    confirmed_deduct = {
        "input_tax_deducted": True, "input_tax_deduction_date": "2026-06-20",
        "actual_date": "2026-06-19", "amount_with_tax": "11300", "tax_amount": "1300",
    }
    cases = [
        ("FA-272-CERT-A", "special", dict(confirmed_deduct), "certified"),
        ("FA-272-CERT-B", "special", {**confirmed_deduct, "input_tax_deducted": False,
                                      "input_tax_deduction_date": None}, "pending"),
        ("FA-272-CERT-C", "ordinary", dict(confirmed_deduct), "n_a"),
    ]
    db = TestingSessionLocal()
    try:
        for invoice_no, invoice_type, facts, expected in cases:
            kwargs = _fa_cmd_kwargs(invoice_no, invoice_type=invoice_type,
                                    confirmed_business=facts)
            kwargs.pop("certification_status")
            from errors import BusinessError
            try:
                created = _dispatch_fa(db, **kwargs)
            except BusinessError as exc:
                raise AssertionError((invoice_no, expected, exc.code, exc.data)) from exc
            db.commit()
            inv = created["invoice"]
            assert inv.certification_status_l3 == expected, (invoice_no, expected)
        # 显式声明通道（无确认事实）：值原样入库，不被改写
        inv = _dispatch_fa(db, **_fa_cmd_kwargs(
            "FA-272-CERT-D", "special", certification_status="pending"))["invoice"]
        db.commit()
        assert inv.certification_status_l3 == "pending"
    finally:
        db.close()


def _later_certification_kwargs(invoice_no):
    facts = {"input_tax_deducted": True, "input_tax_deduction_date": "2026-07-20",
             "actual_date": "2026-06-19", "amount_with_tax": "11300", "tax_amount": "1300"}
    kwargs = _fa_cmd_kwargs(invoice_no, invoice_type="special", confirmed_business=facts)
    kwargs.pop("certification_status")
    return kwargs


@pytest.mark.parametrize("closed_month", [6, 7])
def test_asset_invoice_certification_actual_later_closed_period_rejected(client, db, closed_month):
    """Both the actual purchase and independently confirmed certification date must be open."""
    from datetime import date
    from errors import BusinessError, ErrorCode
    from models_finance import AccountMove, AccountMoveLine, AccountPeriod, Ledger
    from sqlalchemy import select

    ledger = db.query(Ledger).filter_by(account_uid=db.get(models.Account, 1).ledger_uid).one()
    db.add(AccountPeriod(ledger_id=ledger.id, name=f"2026-{closed_month:02d}", state="closed",
        date_start=date(2026, closed_month, 1), date_end=date(2026, closed_month, 30 if closed_month == 6 else 31)))
    db.commit()
    tables = (models.Invoice.__table__, models.FixedAsset.__table__, AccountMove.__table__, AccountMoveLine.__table__)
    before = tuple(tuple(tuple(row) for row in db.execute(select(table).order_by(table.c.id))) for table in tables)
    db.rollback()
    kwargs = _later_certification_kwargs("FA-CERT-CLOSED-REAL-DATE")
    with pytest.raises(BusinessError) as failure:
        _dispatch_fa(db, **kwargs)
    assert failure.value.code is ErrorCode.PERIOD_CLOSED
    assert failure.value.data["period"] == f"2026-{closed_month:02d}"
    db.expire_all()
    assert tuple(tuple(tuple(row) for row in db.execute(select(table).order_by(table.c.id)))
                 for table in tables) == before


def test_asset_invoice_certification_actual_later_open_period_posts_source(client, db, monkeypatch):
    """The same confirmed later date is valid with both periods open."""
    from copy import deepcopy
    from datetime import date
    from commands.orders import CreateInvoiceWithFixedAsset
    from commands import impact_runtime
    from errors import BusinessError, ErrorCode
    from models_finance import AccountMove, Ledger

    # Observe the actual resolved, authenticated and locked frame. Keep
    # the real dispatcher/handler/gates; a same-valued different command
    # object must not borrow this invocation's authorized source dates.
    observed = []
    prepare = impact_runtime.prepare_impact_frame

    def observe(working_db, cmd, declaration, *, nested):
        frame = prepare(working_db, cmd, declaration, nested=nested)
        if isinstance(cmd, CreateInvoiceWithFixedAsset):
            independent_copy = deepcopy(cmd)
            assert independent_copy == cmd and independent_copy is not cmd
            assert frame.cmd == cmd and frame.cmd is not cmd
            assert frame.dispatch_cmd is cmd
            dates = (date(2026, 6, 19), date(2026, 7, 20))
            assert impact_runtime.resolved_plan_fact_dates(cmd, working_db) == dates
            with pytest.raises(BusinessError) as unrelated:
                impact_runtime.resolved_plan_fact_dates(independent_copy, working_db)
            assert unrelated.value.code is ErrorCode.RULE_VIOLATION
            assert unrelated.value.data["violations"][0]["rule_id"] == "INVALID_IMPACT_PLAN"
            original_certification = cmd.confirmed_business["input_tax_deduction_date"]
            try:
                cmd.confirmed_business["input_tax_deduction_date"] = "2026-07-21"
                with pytest.raises(BusinessError) as changed:
                    impact_runtime.resolved_plan_fact_dates(cmd, working_db)
                assert changed.value.code is ErrorCode.RULE_VIOLATION
                assert changed.value.data["violations"][0]["rule_id"] == "INVALID_IMPACT_PLAN"
                assert frame.cmd.confirmed_business["input_tax_deduction_date"] == original_certification
            finally:
                cmd.confirmed_business["input_tax_deduction_date"] = original_certification
            assert impact_runtime.resolved_plan_fact_dates(cmd, working_db) == dates
            observed.append(dates)
        return frame

    monkeypatch.setattr(impact_runtime, "prepare_impact_frame", observe)
    result = _dispatch_fa(db, **_later_certification_kwargs("FA-CERT-OPEN-REAL-DATE"))
    assert observed == [(date(2026, 6, 19), date(2026, 7, 20))]
    invoice, asset = result["invoice"], result["asset"]
    assert invoice.account_id == asset.account_id == 1
    assert invoice.certification_status_l3 == "certified"
    assert invoice.certification_date_l3.date() == date(2026, 7, 20)
    assert invoice.issue_date_l1.date() == asset.start_date_l1 == date(2026, 6, 19)
    assert invoice.related_order_type == "fixed_asset" and invoice.related_order_id == asset.id
    assert invoice.amount_with_tax_l1 == Decimal("11300")
    assert invoice.tax_amount_l1 == Decimal("1300")
    # Existing fixture is small-scale: recording the supplied certification
    # fact does not create a deductible input-tax posting or reduce asset cost.
    assert db.get(models.Account, 1).taxpayer_type_l3 == "small_scale"
    assert asset.original_value_l1 == Decimal("11300")
    ledger = db.query(Ledger).filter_by(account_uid=db.get(models.Account, 1).ledger_uid).one()
    move = db.query(AccountMove).filter_by(ledger_id=ledger.id, source_type="fixed_asset_purchase",
        source_id=asset.id, state="posted", is_reversal=False).one()
    assert move.date_l1 == date(2026, 6, 19)
    assert move.amount_total_l2 == Decimal("11300")
