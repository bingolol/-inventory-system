"""助手与网页共用收件入口，隔离测试中原件不触发业务入账。"""

import hashlib

from helpers import add_order_action, get_account_id, get_entity_id, make_headers


PDF = b"%PDF-1.4\nfictitious agent evidence\n%%EOF"


def _headers(client, operator="ai", account_id=None):
    account_id = account_id or get_account_id()
    identity = client.get("/api/health").json()["identity"]["instance_id"]
    return {**make_headers(operator=operator, account_id=account_id), "X-Instance-ID": identity}


def test_agent_can_upload_original_without_posting(client):
    capabilities = client.get("/api/_ai/capabilities").json()["write_endpoints"]
    assert any(c["method"] == "POST" and c["path"] == "/api/intakes/upload" for c in capabilities)
    assert any(c["method"] == "PATCH" and c["path"] == "/api/intakes/{id}" for c in capabilities)
    response = client.post(
        "/api/intakes/upload",
        headers=_headers(client),
        files={"file": ("fictional.pdf", PDF, "application/pdf")},
    )
    assert response.status_code == 200, response.text
    intake = response.json()["entity"]
    assert intake["status"] == "pending"
    assert intake["invoice_id"] is None


def test_agent_links_original_to_existing_invoice_without_duplicate(client):
    human = _headers(client, "user")
    ai = _headers(client)
    created = client.post("/api/invoices", headers=human, json=add_order_action({
        "certification_status": 'n_a', "is_red_invoice": False,
        "invoice_no": "FICTIONAL-INVOICE-01", "direction": "out", "invoice_type": "special",
        "tax_rate": "0.01", "amount_without_tax": "100.00", "tax_amount": "1.00",
        "amount_with_tax": "101.00", "counterparty_name": "虚构客户", "issue_date": "2026-08-25",
    }))
    assert created.status_code == 200, created.text
    invoice_id = get_entity_id(created.json())
    invoices_before = client.get("/api/invoices", headers=ai).json()
    moves_before = client.get("/api/finance/journal/moves", headers=ai).json()
    upload = client.post("/api/intakes/upload", headers=ai,
                         files={"file": ("evidence.pdf", PDF, "application/pdf")})
    assert upload.status_code == 200, upload.text
    intake = upload.json()["entity"]
    linked = client.patch(f"/api/intakes/{intake['id']}", headers=ai,
                          json={"certification_status": 'n_a', "is_red_invoice": False, "invoice_no": "FICTIONAL-INVOICE-01"})
    assert linked.status_code == 200, linked.text
    assert linked.json()["entity"]["status"] == "linked"
    assert linked.json()["entity"]["invoice_id"] == invoice_id
    duplicate = client.post("/api/intakes/upload", headers=ai,
                            files={"file": ("copy.pdf", PDF, "application/pdf")})
    assert duplicate.status_code == 200, duplicate.text
    assert duplicate.json()["entity"]["id"] == intake["id"]
    assert duplicate.json()["entity"]["duplicate"] is True
    downloaded = client.get(f"/api/intakes/{intake['id']}/file", headers=ai)
    assert downloaded.status_code == 200
    assert hashlib.sha256(downloaded.content).digest() == hashlib.sha256(PDF).digest()
    assert client.get("/api/invoices", headers=ai).json() == invoices_before
    assert client.get("/api/finance/journal/moves", headers=ai).json() == moves_before


def test_agent_access_is_isolated_by_account_and_instance(client):
    ai = _headers(client)
    upload = client.post("/api/intakes/upload", headers=ai,
                         files={"file": ("first.pdf", PDF, "application/pdf")})
    assert upload.status_code == 200, upload.text
    intake_id = upload.json()["entity"]["id"]
    other = client.post("/api/accounts", headers=_headers(client, "user"),
                        json={"taxpayer_type": 'small_scale', "urban_tax_rate_tier": 'city', "name": "虚构另一账本", "code": "agent-intake-other", "type": "company"})
    assert other.status_code == 200, other.text
    other_ai = _headers(client, account_id=other.json()["id"])
    assert client.get(f"/api/intakes/{intake_id}/file", headers=other_ai).status_code == 404
    assert client.patch(f"/api/intakes/{intake_id}", headers=other_ai,
                        json={"certification_status": 'n_a', "is_red_invoice": False, "invoice_no": "NOT-MINE"}).status_code == 404
    assert client.get(f"/api/intakes/{intake_id}", headers=ai).json()["invoice_no"] is None
    same_in_other = client.post("/api/intakes/upload", headers=other_ai,
                                files={"file": ("second.pdf", PDF, "application/pdf")})
    assert same_in_other.status_code == 200, same_in_other.text
    assert same_in_other.json()["entity"]["id"] != intake_id
    assert same_in_other.json()["entity"]["duplicate"] is False
    wrong_instance = {**ai, "X-Instance-ID": "fictional-wrong-instance"}
    response = client.post("/api/intakes/upload", headers=wrong_instance,
                           files={"file": ("wrong.pdf", b"%PDF-wrong-instance", "application/pdf")})
    assert response.status_code == 409, response.text
    assert client.get("/api/intakes", headers=ai).json()["total"] == 1


def test_agent_cannot_post_or_delete_intake_through_unapproved_routes(client):
    ai = _headers(client)
    upload = client.post("/api/intakes/upload", headers=ai,
                         files={"file": ("pending.pdf", PDF, "application/pdf")})
    intake_id = upload.json()["entity"]["id"]
    for method, path in (("POST", f"/api/intakes/{intake_id}/post"),
                         ("DELETE", f"/api/intakes/{intake_id}"),
                         ("POST", f"/api/intakes/{intake_id}/business/execute")):
        response = client.request(method, path, headers=ai)
        assert response.status_code == 403, response.text
        assert response.json()["error"]["code"] == "ENDPOINT_NOT_ALLOWED_FOR_AI"
    assert client.get(f"/api/intakes/{intake_id}", headers=ai).json()["status"] == "pending"
