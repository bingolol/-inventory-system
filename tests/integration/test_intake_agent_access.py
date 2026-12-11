"""收件入口的访问边界：只接受前端与 MCP，AI 走 HTTP 一律 403。

AI 侧 HTTP 写通道已关闭后，收件上传/补全不再对 AI 开放；
AI 要用这些能力请走 MCP 的 upload_invoice_intake / save_intake_business_facts。

保留的价值：证明「AI 走 HTTP 被拒」这件事在收件这条链路上也成立，
且前端的收件行为（上传只生成草稿、不自动入账、按账本与实例隔离）不受影响。
"""

import hashlib

from helpers import add_order_action, field, get_account_id, get_entity_id, make_headers


PDF = b"%PDF-1.4\nfictitious agent evidence\n%%EOF"


def _headers(client, operator="user", account_id=None):
    account_id = account_id or get_account_id()
    identity = client.get("/api/health").json()["identity"]["instance_id"]
    return {**make_headers(operator=operator, account_id=account_id), "X-Instance-ID": identity}


def _ai_headers(client, account_id=None):
    """AI 身份头：只用于验证「被拒绝」，不再用于写入。"""
    return _headers(client, "ai", account_id)


def test_ai_http_write_is_blocked_on_intake_routes(client):
    """AI 走 HTTP 上传/补全收件一律 403，并指向 MCP。"""
    ai = _ai_headers(client)
    upload = client.post(
        "/api/intakes/upload", headers=ai,
        files={"file": ("fictional.pdf", PDF, "application/pdf")},
    )
    assert upload.status_code == 403, upload.text
    assert upload.json()["error"]["code"] == "ENDPOINT_NOT_ALLOWED_FOR_AI"
    assert "MCP" in upload.json()["error"]["ai_instruction"]


def test_frontend_upload_original_without_posting(client):
    """前端上传原件只生成草稿：不自动记账、不关联发票。"""
    response = client.post(
        "/api/intakes/upload",
        headers=_headers(client),
        files={"file": ("fictional.pdf", PDF, "application/pdf")},
    )
    assert response.status_code == 200, response.text
    intake = field(response.json())
    assert intake["status"] == "pending"
    assert intake["invoice_id"] is None


def test_frontend_links_original_to_existing_invoice_without_duplicate(client):
    human = _headers(client)
    created = client.post("/api/invoices", headers=human, json=add_order_action({
        "certification_status": 'n_a', "is_red_invoice": False,
        "invoice_no": "FICTIONAL-INVOICE-01", "direction": "out", "invoice_type": "special",
        "tax_rate": "0.01", "amount_without_tax": "100.00", "tax_amount": "1.00",
        "amount_with_tax": "101.00", "counterparty_name": "虚构客户", "issue_date": "2026-08-25",
    }))
    assert created.status_code == 200, created.text
    invoice_id = get_entity_id(created.json())
    invoices_before = client.get("/api/invoices", headers=human).json()
    moves_before = client.get("/api/finance/journal/moves", headers=human).json()
    upload = client.post("/api/intakes/upload", headers=human,
                         files={"file": ("evidence.pdf", PDF, "application/pdf")})
    assert upload.status_code == 200, upload.text
    intake = field(upload.json())
    linked = client.patch(f"/api/intakes/{intake['id']}", headers=human,
                          json={"certification_status": 'n_a', "is_red_invoice": False, "invoice_no": "FICTIONAL-INVOICE-01"})
    assert linked.status_code == 200, linked.text
    assert field(linked.json(), "status") == "linked"
    assert field(linked.json(), "invoice_id") == invoice_id
    duplicate = client.post("/api/intakes/upload", headers=human,
                            files={"file": ("copy.pdf", PDF, "application/pdf")})
    assert duplicate.status_code == 200, duplicate.text
    assert field(duplicate.json(), "id") == intake["id"]
    assert field(duplicate.json(), "duplicate") is True
    downloaded = client.get(f"/api/intakes/{intake['id']}/file", headers=human)
    assert downloaded.status_code == 200
    assert hashlib.sha256(downloaded.content).digest() == hashlib.sha256(PDF).digest()
    assert client.get("/api/invoices", headers=human).json() == invoices_before
    assert client.get("/api/finance/journal/moves", headers=human).json() == moves_before


def test_intake_access_is_isolated_by_account_and_instance(client):
    human = _headers(client)
    upload = client.post("/api/intakes/upload", headers=human,
                         files={"file": ("first.pdf", PDF, "application/pdf")})
    assert upload.status_code == 200, upload.text
    intake_id = field(upload.json(), "id")
    other = client.post("/api/accounts", headers=human,
                        json={"taxpayer_type": 'small_scale', "urban_tax_rate_tier": 'city', "name": "虚构另一账本", "code": "agent-intake-other", "type": "company"})
    assert other.status_code == 200, other.text
    other_h = _headers(client, account_id=other.json()["id"])
    assert client.get(f"/api/intakes/{intake_id}/file", headers=other_h).status_code == 404
    assert client.patch(f"/api/intakes/{intake_id}", headers=other_h,
                        json={"certification_status": 'n_a', "is_red_invoice": False, "invoice_no": "NOT-MINE"}).status_code == 404
    assert client.get(f"/api/intakes/{intake_id}", headers=human).json()["invoice_no"] is None
    same_in_other = client.post("/api/intakes/upload", headers=other_h,
                                files={"file": ("second.pdf", PDF, "application/pdf")})
    assert same_in_other.status_code == 200, same_in_other.text
    assert field(same_in_other.json(), "id") != intake_id
    assert field(same_in_other.json(), "duplicate") is False
    wrong_instance = {**human, "X-Instance-ID": "fictional-wrong-instance"}
    response = client.post("/api/intakes/upload", headers=wrong_instance,
                           files={"file": ("wrong.pdf", b"%PDF-wrong-instance", "application/pdf")})
    assert response.status_code == 409, response.text
    assert client.get("/api/intakes", headers=human).json()["total"] == 1


def test_ai_cannot_post_or_delete_intake_through_http(client):
    """AI 走 HTTP 的入账/删除路径一律 403：这些动作只能在前端或 MCP 里做。"""
    human = _headers(client)
    ai = _ai_headers(client)
    upload = client.post("/api/intakes/upload", headers=human,
                         files={"file": ("pending.pdf", PDF, "application/pdf")})
    intake_id = field(upload.json(), "id")
    for method, path in (("POST", f"/api/intakes/{intake_id}/post"),
                         ("DELETE", f"/api/intakes/{intake_id}"),
                         ("POST", f"/api/intakes/{intake_id}/business/execute")):
        response = client.request(method, path, headers=ai)
        assert response.status_code == 403, response.text
        assert response.json()["error"]["code"] == "ENDPOINT_NOT_ALLOWED_FOR_AI"
    # 草稿仍在：AI 的尝试没有产生任何副作用
    assert client.get(f"/api/intakes/{intake_id}", headers=human).json()["status"] == "pending"
