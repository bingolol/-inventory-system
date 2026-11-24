"""#332 红冲带固定资产发票时资产卡片去向的真覆盖

现状语义（以实现为准，逐条注明依据）：
- POST /api/invoices/{id}/reverse → ReverseInvoice（backend/commands/orders/
  _invoice.py:1312）→ resolve_reversal 按 related_order_type 分发
  （backend/commands/orders/_cascade.py:64-78）；
- related_order_type="fixed_asset" 走 _cascade_fixed_asset
  （_cascade.py:396-420）：
  1. 资产卡片保留、不删除，original_value 不变；
  2. reverse_fixed_asset_purchase_journal 冲红采购凭证——先试
     fixed_asset_purchase 再试 fixed_asset 两种来源（finance_integration.py:251-265），
     命中即借贷互换生成 is_reversal=True 的红字凭证，原凭证保留
     （finance_integration.py:182-250）；
  3. 资产状态标记为「已冲红」（_cascade.py:413；合法取值见
     models.py FixedAsset.status 注释「在用/停用/报废/已冲红」）；
  4. 资产卡片不存在时跳过并记「资产卡片 #id 不存在，跳过」
     （_cascade.py:417-418）；
  5. 红票覆盖原票时原票 is_reversed=True（_invoice.py:1315-1320）。

既有 tests/integration/test_invoice_with_fixed_asset.py::test_reverse_invoice_keeps_asset
只断言资产「还在列表里」；本文件钉住上述 1-5 的具体语义。

注意：固定资产不允许物理删除（backend/routers/fixed_assets.py:137-144），
退出走处置流程，不在本文件射程。
"""
import pytest
from decimal import Decimal

from test_support.http_client import IsolatedTestClient as TestClient

from main import app
from database import get_db, Base
import database
import models
from models_finance import AccountMove
from helpers import get_entity_id

from test_support.db_builder import make_temp_file_db
test_engine, TestingSessionLocal, _db_cleanup = make_temp_file_db("invrev_")


def _extract_data(resp_json):
    if isinstance(resp_json, dict) and "entity" in resp_json and isinstance(resp_json.get("entity"), dict):
        ent = resp_json["entity"]
        if "data" in ent:
            return ent["data"]
    if isinstance(resp_json, dict) and "data" in resp_json:
        return resp_json["data"]
    return resp_json


@pytest.fixture(autouse=True)
def setup_db(monkeypatch):
    monkeypatch.setattr(database, '_engine', test_engine)
    monkeypatch.setattr(database, 'SessionLocal', TestingSessionLocal)
    Base.metadata.create_all(bind=test_engine)

    from factories import ensure_default_account
    _db = TestingSessionLocal()
    try:
        ensure_default_account(_db)
    finally:
        _db.close()

    def override_get_db():
        db = TestingSessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    yield
    Base.metadata.drop_all(bind=test_engine)
    app.dependency_overrides.clear()


@pytest.fixture(autouse=True)
def disable_readonly_middleware(monkeypatch):
    from middleware.readonly_middleware import ReadonlyMiddleware
    original_call = ReadonlyMiddleware.__call__

    async def fake_call(self, scope, receive, send):
        if scope.get("type") != "http":
            return await original_call(self, scope, receive, send)
        return await self.app(scope, receive, send)

    monkeypatch.setattr(ReadonlyMiddleware, '__call__', fake_call)


@pytest.fixture
def client():
    with TestClient(app) as c:
        c.headers.update({"X-Operator": "user"})
        yield c


def _create_product(client):
    resp = client.post("/api/products", json={
        "min_stock": 0, "track_inventory": True, "initial_stock": 0,
        "name": "测试商品", "sku": "TEST-SKU-REV", "category": "测试",
        "unit": "个", "purchase_price": 100, "sale_price": 200,
    }, headers={"X-Account-ID": "1"})
    assert resp.status_code == 200, resp.text
    return get_entity_id(resp.json())


def _create_asset_invoice(client, pid, invoice_no="FA-INV-REV-001"):
    """quick 入口创建带固定资产的进项票（CreateInvoiceWithFixedAsset），
    采购凭证以 fixed_asset_purchase 为 source_type 落账（_invoice.py:1189）。"""
    body = {
        "certification_status": "n_a",
        "is_red_invoice": False,
        "invoice_no": invoice_no,
        "direction": "in",
        "invoice_type": "ordinary",
        "tax_rate": 0.13,
        "amount_with_tax": 11300,
        "tax_amount": 1300,
        "counterparty_name": "供应商R",
        "seller_name": "供应商R",
        "buyer_name": "测试公司",
        "issue_date": "2026-06-19",
        "items": [{"product_id": pid, "quantity": 1, "unit_price": 100, "tax_rate": 0.13,
                   "tax_amount": 1300, "amount_with_tax": 11300}],
        "purchase_order_action": "auto_create",
        "fixed_asset": {
            "depreciation_method": "年限平均法", "accumulated_depreciation": 0,
            "status": "在用", "tax_rate": 0, "payment_method": "company",
            "asset_code": "FA-REV-001",
            "asset_name": "红冲去向测试设备",
            "salvage_rate": 0.05,
            "useful_life": 60,
            "start_date": "2026-06-19",
        },
    }
    resp = client.post("/api/invoices/quick", json=body, headers={"X-Account-ID": "1"})
    assert resp.status_code == 200, resp.text
    data = _extract_data(resp.json())
    return get_entity_id(resp.json()), data["fixed_asset"]["id"]


def _create_red_invoice(client, orig_invoice_id, asset_id, invoice_no="FA-INV-REV-RED"):
    """独立录入红字固定资产发票（形态照抄既有
    test_invoice_with_fixed_asset.py::test_reverse_invoice_keeps_asset）。"""
    body = {
        "invoice_no": invoice_no,
        "direction": "in",
        "invoice_type": "ordinary",
        "amount_without_tax": -10000,
        "tax_amount": -1300,
        "amount_with_tax": -11300,
        "tax_rate": 0.13,
        "counterparty_name": "测试供应商",
        "seller_name": "测试供应商",
        "buyer_name": "测试公司",
        "issue_date": "2026-06-20",
        "related_order_id": asset_id,
        "related_order_type": "fixed_asset",
        "is_red_invoice": True,
        "related_original_invoice_id": orig_invoice_id,
        "certification_status": "n_a",
    }
    resp = client.post("/api/invoices", json=body, headers={"X-Account-ID": "1"})
    assert resp.status_code in (200, 201), resp.text
    return get_entity_id(resp.json())


def _moves(db, asset_id):
    return db.query(AccountMove).filter(
        AccountMove.source_id == asset_id,
        AccountMove.source_type.in_(["fixed_asset_purchase", "fixed_asset"]),
    ).all()


def test_reverse_fixed_asset_invoice_marks_asset_reversed_keeps_card(client):
    """红冲带资产的进项票：卡片保留 + 状态「已冲红」 + 凭证冲红 + 原票标记。

    钉的是 _cascade.py:396-420 与 _invoice.py:1315-1320 的现状语义。
    """
    pid = _create_product(client)
    invoice_id, asset_id = _create_asset_invoice(client, pid)
    red_invoice_id = _create_red_invoice(client, invoice_id, asset_id)

    resp = client.post(f"/api/invoices/{invoice_id}/reverse",
                       json={"red_invoice_id": red_invoice_id, "reason": "测试冲红"},
                       headers={"X-Account-ID": "1"})
    assert resp.status_code == 200, resp.text
    data = _extract_data(resp.json())
    # 5. 级联消息：冲红固定资产凭证 + 资产卡片标记已冲红（_cascade.py:414）
    cascade = data["cascade"]
    assert any("标记已冲红" in msg for msg in cascade), cascade
    assert any(str(asset_id) in msg for msg in cascade), cascade

    db = TestingSessionLocal()
    try:
        db.expire_all()
        # 1. 资产卡片保留、原值不变（_cascade_fixed_asset 只改 status）
        asset = db.query(models.FixedAsset).filter(models.FixedAsset.id == asset_id).one()
        assert asset.original_value_l1 == Decimal("11300.00"), (
            f"级联不改资产原值（enable_vat_deduction=False，ordinary 票原值=含税额），实际 {asset.original_value_l1}")
        # 3. 状态标记「已冲红」（_cascade.py:413；models.py status 注释四种取值）
        assert asset.status == "已冲红"

        # 2. 凭证冲红：正向凭证保留，另生成 is_reversal=True 红字凭证
        #   （finance_integration.py:182-250；创建时 source_type=fixed_asset_purchase，
        #    _invoice.py:1189）
        moves = _moves(db, asset_id)
        positive = [m for m in moves if not m.is_reversal]
        reversal = [m for m in moves if m.is_reversal]
        assert len(positive) >= 1, "正向采购凭证必须保留（冲红是新增红字，不是删除）"
        assert len(reversal) >= 1, "必须生成 is_reversal=True 的红字凭证"
        assert any(m.source_type == "fixed_asset_purchase" for m in reversal), (
            f"红字凭证来源应为 fixed_asset_purchase，实际 {[m.source_type for m in reversal]}")

        # 5. 原票标记已冲红（_invoice.py:1315-1320 red_covers_original）
        orig = db.query(models.Invoice).filter(models.Invoice.id == invoice_id).one()
        assert orig.is_reversed is True
        red = db.query(models.Invoice).filter(models.Invoice.id == red_invoice_id).one()
        assert red.is_red_invoice is True
    finally:
        db.close()


def test_reverse_fixed_asset_invoice_missing_asset_card_skips(client):
    """资产卡片不存在：级联跳过不炸、记「资产卡片 #id 不存在，跳过」
    （_cascade.py:417-418）。该分支针对的是票在资产没了的数据不一致
    （API 层建票会校验 link 目标存在，_invoice.py:292 validate_link_target），
    所以原票/红票直插 DB 构造。

    钉的语义：跳过是显式记录，不是静默；资产表无对应行可验证。
    """
    db = TestingSessionLocal()
    missing_asset_id = 99999
    try:
        orig = models.Invoice(
            account_id=1, invoice_no="FA-INV-GHOST", invoice_code="",
            direction="in", invoice_type="ordinary",
            tax_rate_l1=Decimal("0.13"),
            amount_without_tax_l1=Decimal("10000.00"),
            tax_amount_l1=Decimal("1300.00"),
            amount_with_tax_l1=Decimal("11300.00"),
            counterparty_name="供应商G", seller_name="供应商G", buyer_name="测试公司",
            issue_date_l1=__import__("datetime").date(2026, 6, 19),
            related_order_type="fixed_asset", related_order_id=missing_asset_id,
            is_red_invoice=False, related_original_invoice_id=None,
            certification_status_l3="n_a",
            change_type_l1="normal",
            review_status_l1="not_required",
        )
        db.add(orig)
        db.commit()
        red = models.Invoice(
            account_id=1, invoice_no="FA-INV-GHOST-RED", invoice_code="",
            direction="in", invoice_type="ordinary",
            tax_rate_l1=Decimal("0.13"),
            amount_without_tax_l1=Decimal("-10000.00"),
            tax_amount_l1=Decimal("-1300.00"),
            amount_with_tax_l1=Decimal("-11300.00"),
            counterparty_name="供应商G", seller_name="供应商G", buyer_name="测试公司",
            issue_date_l1=__import__("datetime").date(2026, 6, 20),
            related_order_type="fixed_asset", related_order_id=missing_asset_id,
            is_red_invoice=True, related_original_invoice_id=orig.id,
            certification_status_l3="n_a",
            change_type_l1="correction",
            review_status_l1="not_required",
        )
        db.add(red)
        db.commit()
        orig_id, red_id = orig.id, red.id
    finally:
        db.close()

    resp = client.post(f"/api/invoices/{orig_id}/reverse",
                       json={"red_invoice_id": red_id, "reason": "资产已不存在的红冲"},
                       headers={"X-Account-ID": "1"})
    assert resp.status_code == 200, resp.text
    data = _extract_data(resp.json())
    cascade = data["cascade"]
    assert any(f"资产卡片 #{missing_asset_id} 不存在，跳过" in msg for msg in cascade), cascade

    db = TestingSessionLocal()
    try:
        # 资产表确实没有该行；也无凭证生成（无资产可冲）
        assert db.query(models.FixedAsset).filter(
            models.FixedAsset.id == missing_asset_id).one_or_none() is None
        assert _moves(db, missing_asset_id) == []
        # 原票仍按红票覆盖标记（_invoice.py:1315-1320，与资产级联无关）
        orig = db.query(models.Invoice).filter(models.Invoice.id == orig_id).one()
        assert orig.is_reversed is True
    finally:
        db.close()
