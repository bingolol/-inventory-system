"""建账身份基线：bootstrap 建账的身份生效日必须落在定稿基线 2025-12-01（#310 D1）。

身份记录生效日若取账本创建当天，任何早于建账日的历史业务都会被判 before_baseline，
新账本连一张历史发票都录不进去。bootstrap 与 AccountCreate 默认值共用
INITIAL_IDENTITY_BASELINE_DATE，这里钉住 bootstrap 这条入口。
"""
import uuid
from datetime import date

import pytest

import database
import models
from database import Base, get_db, init_db
from main import app
from test_support.db_builder import make_temp_file_db
from test_support.http_client import IsolatedTestClient as TestClient
from tests.helpers import get_entity_id

_fixture_engine, _, _db_cleanup = make_temp_file_db("boot310_")
_engine = database._make_engine(str(_fixture_engine.url))
_SessionLocal = database.sessionmaker(bind=_engine, class_=database.SecureSession, autoflush=False)


@pytest.fixture(autouse=True)
def setup_db(monkeypatch):
    """每个用例一块空库：bootstrap 只在账本数量为零时才真正建账。"""
    monkeypatch.setattr(database, '_engine', _engine)
    monkeypatch.setattr(database, 'SessionLocal', _SessionLocal)
    Base.metadata.create_all(bind=_fixture_engine)
    init_db()

    def _get_db():
        db = _SessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _get_db
    yield
    Base.metadata.drop_all(bind=_fixture_engine)
    app.dependency_overrides.clear()


@pytest.fixture
def client():
    with TestClient(app) as c:
        c.headers.update({"X-Operator": "user"})
        yield c


def _bootstrap(client) -> int:
    response = client.post("/api/bootstrap/init", json={
        "taxpayer_type": "small_scale", "urban_tax_rate_tier": "city"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "ok", body
    return body["account_id"]


def _purchase_payload(product_id: int, business_date: str) -> dict:
    return {
        "invoice_no": f"BOOT-{uuid.uuid4().hex[:10]}",
        "direction": "in",
        "invoice_type": "special",
        "amount_with_tax": "113.00",
        "tax_rate": "0.13",
        "tax_amount": "13.00",
        "counterparty_name": "虚构供应商",
        "seller_name": "虚构供应商",
        "buyer_name": "本公司",
        "issue_date": business_date,
        "business_date": business_date,
        "is_red_invoice": False,
        "purchase_order_action": "auto_create",
        "payment_method": "company",
        "purpose": "resale",
        "items": [
            {"product_id": product_id, "quantity": 1, "unit_price": "100.00", "tax_rate": "0.13"}
        ],
    }


@pytest.mark.integration
def test_bootstrap_identity_record_uses_fixed_baseline(client):
    """建账身份记录生效日 = 2025-12-01（不是建账当天）"""
    account_id = _bootstrap(client)

    db = _SessionLocal()
    try:
        rows = db.query(models.TaxpayerTypeHistory).filter(
            models.TaxpayerTypeHistory.account_id == account_id).all()
    finally:
        db.close()

    assert len(rows) == 1, [(row.taxpayer_type_l3, row.effective_date) for row in rows]
    row = rows[0]
    assert row.effective_date == date(2025, 12, 1)
    assert row.effective_period == "2025-12"
    assert row.confirmation_status == "confirmed"
    assert row.is_initial is True


@pytest.mark.integration
def test_purchase_before_account_creation_date_resolves_identity(client):
    """建账后录一张 2026-01-05 的采购票：身份按基线解析通过，不再报 before_baseline"""
    account_id = _bootstrap(client)
    headers = {"X-Account-ID": str(account_id)}

    product = client.post("/api/products", json={
        "name": f"基线商品-{uuid.uuid4().hex[:6]}",
        "sku": f"SKU-BASE-{uuid.uuid4().hex[:6]}",
        "unit": "个",
        "purchase_price": 10.00,
        "sale_price": 20.00,
        "min_stock": 0,
        "initial_stock": 0,
        "track_inventory": True,
        "category": "测试",
    }, headers=headers)
    assert product.status_code in (200, 201), product.text
    product_id = get_entity_id(product.json())

    supplier = client.post("/api/suppliers", headers=headers, json={
        "name": "虚构供应商", "confirm_duplicate_name": True,
    })
    assert supplier.status_code in (200, 201), supplier.text
    payload = _purchase_payload(product_id, "2026-01-05")
    payload["partner_id"] = get_entity_id(supplier.json())
    response = client.post("/api/invoices/quick",
                           json=payload,
                           headers=headers)
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["related_order_type"] == "purchase_order"
    assert data["related_order_id"] is not None

    db = _SessionLocal()
    try:
        order = db.query(models.PurchaseOrder).filter(
            models.PurchaseOrder.id == data["related_order_id"]).first()
    finally:
        db.close()
    assert order is not None
