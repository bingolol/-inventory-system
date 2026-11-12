"""主数据名称全空白拒绝（供应商/客户/商品，#309 发票号码空白拒绝同款口径）。

只拒绝 strip 后为空的名称；不改存储值（带首尾空格的合法名称原样落库，
不 strip）、不加 min_length 硬切。拒绝时必须 422 且不留建档残留；
供应商/客户重名允许保持现状，SKU 唯一约束不在本票射程。
"""
import pytest
import uuid

import models
from database import SessionLocal
from factories import api_create_product, api_create_customer, api_create_supplier
from helpers import get_entity_id, get_account_id, make_headers

HEADERS = make_headers(operator="user", account_id=get_account_id())

_BLANKS = ("", "  ", "\t\n ")


def _error_of(resp):
    assert resp.status_code == 422, resp.text
    payload = resp.json()
    error = payload["error"] if "error" in payload else (payload.get("entity") or {}).get("error")
    assert error, f"错误响应结构变化：{payload}"
    return error


def _count(model):
    db = SessionLocal()
    try:
        return db.query(model).count()
    finally:
        db.close()


@pytest.mark.integration
class TestSupplierNameBlank:
    def test_create_rejects_blank(self, client):
        before = _count(models.Supplier)
        for blank in _BLANKS:
            resp = client.post("/api/suppliers", json={"confirm_duplicate_name": False, "name": blank}, headers=HEADERS)
            error = _error_of(resp)
            assert error["code"] == "VALIDATION_ERROR", error
            assert error["data"]["details"] == "名称不能为空", error
        assert _count(models.Supplier) == before

    def test_create_accepts_padded_and_stores_verbatim(self, client):
        resp = client.post("/api/suppliers", json={"confirm_duplicate_name": False, "name": "  空格供应商  "}, headers=HEADERS)
        assert resp.status_code in (200, 201), resp.text
        supplier_id = get_entity_id(resp.json())
        db = SessionLocal()
        try:
            stored = db.query(models.Supplier).filter(models.Supplier.id == supplier_id).first()
            assert stored.name == "  空格供应商  ", stored.name
        finally:
            db.close()

    def test_update_rejects_blank_and_keeps_original(self, client):
        sid, _ = api_create_supplier(client, HEADERS, name="原名供应商")
        for blank in _BLANKS:
            resp = client.put(f"/api/suppliers/{sid}", json={"name": blank}, headers=HEADERS)
            _error_of(resp)
        db = SessionLocal()
        try:
            stored = db.query(models.Supplier).filter(models.Supplier.id == sid).first()
            assert stored.name == "原名供应商", stored.name
        finally:
            db.close()


@pytest.mark.integration
class TestCustomerNameBlank:
    def test_create_rejects_blank(self, client):
        before = _count(models.Customer)
        for blank in _BLANKS:
            resp = client.post("/api/customers", json={"confirm_duplicate_name": False, "name": blank}, headers=HEADERS)
            error = _error_of(resp)
            assert error["code"] == "VALIDATION_ERROR", error
            assert error["data"]["details"] == "名称不能为空", error
        assert _count(models.Customer) == before

    def test_update_rejects_blank_and_keeps_original(self, client):
        cid, _ = api_create_customer(client, HEADERS, name="原名客户")
        for blank in _BLANKS:
            resp = client.put(f"/api/customers/{cid}", json={"name": blank}, headers=HEADERS)
            _error_of(resp)
        db = SessionLocal()
        try:
            stored = db.query(models.Customer).filter(models.Customer.id == cid).first()
            assert stored.name == "原名客户", stored.name
        finally:
            db.close()


@pytest.mark.integration
class TestPartnerConfirmContract:
    """confirm_duplicate_name 必填契约：不传 422，显式 true 成功，重名未确认 409。"""

    def test_missing_confirm_field_rejected(self, client):
        resp = client.post(
            "/api/customers",
            json={"name": f"契约客户-{uuid.uuid4().hex[:8]}"},
            headers=HEADERS,
        )
        assert resp.status_code == 422, resp.text
        error = resp.json()["error"]
        assert error["code"] == "VALIDATION_ERROR", error
        assert "confirm_duplicate_name" in error["data"]["fields"], error

    def test_confirm_true_creates(self, client):
        resp = client.post(
            "/api/customers",
            json={"name": f"契约客户-{uuid.uuid4().hex[:8]}", "confirm_duplicate_name": True},
            headers=HEADERS,
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["entity_id"]

    def test_duplicate_name_requires_confirm_then_retries(self, client):
        name = f"契约重名客户-{uuid.uuid4().hex[:8]}"
        first = client.post("/api/customers", json={"name": name, "confirm_duplicate_name": False}, headers=HEADERS)
        assert first.status_code == 200, first.text

        duplicate = client.post("/api/customers", json={"name": name, "confirm_duplicate_name": False}, headers=HEADERS)
        assert duplicate.status_code == 409, duplicate.text
        assert duplicate.json()["error"]["code"] == "PARTNER_NAME_SUSPECTED_DUPLICATE"

        retried = client.post("/api/customers", json={"name": name, "confirm_duplicate_name": True}, headers=HEADERS)
        assert retried.status_code == 200, retried.text
        assert retried.json()["entity_id"] != first.json()["entity_id"]


@pytest.mark.integration
class TestProductNameBlank:
    def _payload(self, name):
        return {
            "name": name, "sku": "SKU-NAME-BLANK", "unit": "个",
            "purchase_price": 10.00, "sale_price": 20.00,
            "min_stock": 0, "initial_stock": 0, "track_inventory": True,
            "category": "测试",
        }

    def test_create_rejects_blank(self, client):
        before = _count(models.Product)
        for blank in _BLANKS:
            resp = client.post("/api/products", json=self._payload(blank), headers=HEADERS)
            error = _error_of(resp)
            assert error["code"] == "VALIDATION_ERROR", error
            assert error["data"]["details"] == "名称不能为空", error
        assert _count(models.Product) == before

    def test_update_rejects_blank_and_keeps_original(self, client):
        pid, pjson = api_create_product(client, HEADERS, name="原名商品")
        for blank in _BLANKS:
            resp = client.put(f"/api/products/{pid}", json={"name": blank}, headers=HEADERS)
            _error_of(resp)
        db = SessionLocal()
        try:
            stored = db.query(models.Product).filter(models.Product.id == pid).first()
            assert stored.name == "原名商品", stored.name
        finally:
            db.close()
