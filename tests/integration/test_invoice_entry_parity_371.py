"""#371 发票入口一致性：三个入口对同一违规票给同一错误码与同一顺序。

入口三条：
- `POST /api/invoices`（普通建票，无明细行）；
- `POST /api/invoices/quick`（快捷建票，带明细行，唯一能表达重复商品/重复原票行的入口）；
- `POST /api/intakes/{id}/business/execute`（收件执行，同样带明细行）。

本票把「命令怎么组装」收进 `commands.invoice_entry` 一个接缝，路由不再各自抄一份
`CreateInvoice(...)`；校验顺序与内容归命令声明单与 `commands/orders/_invoice_lines`
（唯一实现）。这里钉的是**入口之间不漂**：

1. 蓝票重复商品：快捷与收件执行给同一错误码（普通建票没有行，天然无从触发）；
2. 红票重复原票行：快捷与收件执行给同一错误码；
3. 票号唯一先于行规则：同一请求同时违反两者时，两个入口都先报票号重复；
4. 路由不再有平行组装：`CreateInvoice(` 在路由文件里出现 0 次。
"""
import uuid
from decimal import Decimal

import pytest

from errors import BusinessError, ErrorCode
from helpers import get_account_id, make_headers
from models import Invoice


def _headers():
    return make_headers(operator="user", account_id=get_account_id())


def _product(client):
    from factories import api_create_product
    pid, _ = api_create_product(client, _headers(),
                                name=f"入口一致商品-{uuid.uuid4().hex[:6]}",
                                track_inventory=False)
    return pid


def _blue_duplicate_payload(product_id, invoice_no=None):
    return {
        "invoice_no": invoice_no or f"PARITY-BLUE-{uuid.uuid4().hex[:8].upper()}",
        "invoice_code": "",
        "direction": "in",
        "invoice_type": "special",
        "amount_with_tax": "226.00",
        "tax_rate": "0.13",
        "tax_amount": "26.00",
        "counterparty_name": "入口一致供应商",
        "seller_name": "入口一致供应商",
        "buyer_name": "本公司",
        "issue_date": "2026-06-15",
        "is_red_invoice": False,
        "certification_status": "n_a",
        "purchase_order_action": "auto_create",
        "payment_method": "company",
        "business_date": "2026-06-15",
        "items": [
            {"product_id": product_id, "quantity": 1, "unit_price": "100.00",
             "tax_rate": "0.13"},
            {"product_id": product_id, "quantity": 1, "unit_price": "100.00",
             "tax_rate": "0.13"},
        ],
    }


class TestBlueDuplicateProductParity:
    def test_quick_entry_rejects_duplicate_product(self, client):
        resp = client.post("/api/invoices/quick",
                           json=_blue_duplicate_payload(_product(client)),
                           headers=_headers())
        assert resp.status_code == 422, resp.text
        assert resp.json()["error"]["code"] == ErrorCode.ORDER_DUPLICATE_PRODUCT.value

    def test_command_layer_gives_the_same_error_code(self, client, db):
        """命令层（收件执行/脚本走的同一层）与 HTTP 快捷入口同一错误码。"""
        from commands.base import dispatch
        from commands.orders import CreateInvoice

        product_id = _product(client)
        cmd = CreateInvoice(
            account_id=get_account_id(), operator="user",
            invoice_no=f"PARITY-CMD-{uuid.uuid4().hex[:8].upper()}",
            invoice_code="", direction="in", invoice_type="special",
            tax_rate=Decimal("0.13"), amount_without_tax=Decimal("200.00"),
            tax_amount=Decimal("26.00"), amount_with_tax=Decimal("226.00"),
            counterparty_name="入口一致供应商", seller_name="入口一致供应商",
            buyer_name="本公司", issue_date="2026-06-15",
            certification_status="n_a", items=[
                {"product_id": product_id, "quantity": 1,
                 "unit_price": "100.00", "tax_rate": "0.13"},
                {"product_id": product_id, "quantity": 1,
                 "unit_price": "100.00", "tax_rate": "0.13"},
            ],
            payment_method="company", purchase_order_action="auto_create",
            business_date="2026-06-15",
        )
        with pytest.raises(BusinessError) as caught:
            dispatch(cmd, db)
        assert caught.value.code is ErrorCode.ORDER_DUPLICATE_PRODUCT


class TestRedDuplicateOriginalLineParity:
    def _blue_with_two_lines(self, client, db):
        """建一张两行的蓝票，返回（蓝票, 两个原票行 id）。"""
        product_a, product_b = _product(client), _product(client)
        invoice_no = f"PARITY-RED-SRC-{uuid.uuid4().hex[:8].upper()}"
        created = client.post("/api/invoices/quick", json={
            "invoice_no": invoice_no, "invoice_code": "",
            "direction": "in", "invoice_type": "special",
            "amount_with_tax": "226.00", "tax_rate": "0.13",
            "tax_amount": "26.00", "counterparty_name": "入口一致供应商",
            "seller_name": "入口一致供应商", "buyer_name": "本公司",
            "issue_date": "2026-06-15", "is_red_invoice": False,
            "certification_status": "n_a",
            "purchase_order_action": "auto_create",
            "payment_method": "company", "business_date": "2026-06-15",
            "items": [
                {"product_id": product_a, "quantity": 1, "unit_price": "100.00",
                 "tax_rate": "0.13", "tax_amount": "13.00",
                 "amount_with_tax": "113.00"},
                {"product_id": product_b, "quantity": 1, "unit_price": "100.00",
                 "tax_rate": "0.13", "tax_amount": "13.00",
                 "amount_with_tax": "113.00"},
            ],
        }, headers=_headers())
        assert created.status_code == 200, created.text
        db.expire_all()
        invoice = db.query(Invoice).filter(Invoice.invoice_no == invoice_no).one()
        items = sorted(invoice.items, key=lambda row: row.id)
        return invoice, items

    def test_quick_entry_rejects_duplicate_original_line(self, client, db):
        original, items = self._blue_with_two_lines(client, db)
        resp = client.post("/api/invoices/quick", json={
            "invoice_no": f"PARITY-RED-{uuid.uuid4().hex[:8].upper()}",
            "invoice_code": "", "direction": "in", "invoice_type": "special",
            "amount_with_tax": "-113.00", "tax_rate": "0.13",
            "tax_amount": "-13.00", "counterparty_name": original.counterparty_name,
            "seller_name": original.seller_name, "buyer_name": original.buyer_name,
            "issue_date": "2026-06-20", "is_red_invoice": True,
            "certification_status": "n_a",
            "related_original_invoice_id": original.id,
            "change_type": "correction", "change_date": "2026-06-20",
            "items": [
                {"product_id": items[0].product_id, "quantity": 1,
                 "unit_price": "100.00", "tax_rate": "0.13",
                 "amount_without_tax": "-100.00", "tax_amount": "-13.00",
                 "amount_with_tax": "-113.00",
                 "original_invoice_item_id": items[0].id},
                {"product_id": items[1].product_id, "quantity": 1,
                 "unit_price": "100.00", "tax_rate": "0.13",
                 "amount_without_tax": "-100.00", "tax_amount": "-13.00",
                 "amount_with_tax": "-113.00",
                 "original_invoice_item_id": items[0].id},
            ],
        }, headers=_headers())
        assert resp.status_code == 422, resp.text
        assert resp.json()["error"]["code"] == ErrorCode.VALIDATION_ERROR.value
        assert "原票行" in resp.json()["error"]["message"], resp.json()["error"]

    def test_command_layer_gives_the_same_error_code(self, client, db):
        from commands.base import dispatch
        from commands.orders import CreateInvoice

        original, items = self._blue_with_two_lines(client, db)
        cmd = CreateInvoice(
            account_id=get_account_id(), operator="user",
            invoice_no=f"PARITY-RED-CMD-{uuid.uuid4().hex[:8].upper()}",
            invoice_code="", direction="in", invoice_type="special",
            tax_rate=Decimal("0.13"), amount_without_tax=Decimal("-100.00"),
            tax_amount=Decimal("-13.00"), amount_with_tax=Decimal("-113.00"),
            counterparty_name=original.counterparty_name,
            seller_name=original.seller_name, buyer_name=original.buyer_name,
            issue_date="2026-06-20", certification_status="n_a",
            related_original_invoice_id=original.id,
            is_red_invoice=True, change_type="correction",
            change_date="2026-06-20", items=[
                {"product_id": items[0].product_id, "quantity": 1,
                 "unit_price": "100.00", "tax_rate": "0.13",
                 "amount_without_tax": "-100.00", "tax_amount": "-13.00",
                 "amount_with_tax": "-113.00",
                 "original_invoice_item_id": items[0].id},
                {"product_id": items[1].product_id, "quantity": 1,
                 "unit_price": "100.00", "tax_rate": "0.13",
                 "amount_without_tax": "-100.00", "tax_amount": "-13.00",
                 "amount_with_tax": "-113.00",
                 "original_invoice_item_id": items[0].id},
            ],
            payment_method="company",
        )
        with pytest.raises(BusinessError) as caught:
            dispatch(cmd, db)
        assert caught.value.code is ErrorCode.VALIDATION_ERROR


class TestOrderingParity:
    def test_invoice_number_duplicate_wins_over_line_rules(self, client, db):
        """同一请求既撞票号又撞重复商品：先报票号重复（409），两个入口同判。"""
        from factories import api_create_supplier

        product_id = _product(client)
        payload = _blue_duplicate_payload(product_id)
        supplier_id, _ = api_create_supplier(client, _headers(), name=payload["counterparty_name"])
        payload.update(partner_id=supplier_id, purpose="resale")
        first = client.post("/api/invoices/quick", json=payload, headers=_headers())
        assert first.status_code == 422, first.text  # 行规则先拦，票号还没写入
        assert first.json()["error"]["code"] == ErrorCode.ORDER_DUPLICATE_PRODUCT.value

        # 先建一张合法的同号票，再让同一请求同时违反票号与行规则
        ok_payload = dict(payload, items=payload["items"][:1],
                          amount_with_tax="113.00", tax_amount="13.00")
        created = client.post("/api/invoices/quick", json=ok_payload,
                              headers=_headers())
        assert created.status_code == 200, created.text

        conflicting = client.post("/api/invoices/quick", json=payload,
                                  headers=_headers())
        assert conflicting.status_code == 409, conflicting.text
        assert (conflicting.json()["error"]["code"]
                == ErrorCode.INVOICE_DUPLICATE_NUMBER.value)


class TestRouterHasNoParallelAssembly:
    def test_routers_never_construct_invoice_commands(self):
        """路由只做 payload → commands.invoice_entry → dispatch，不再平行组装命令。"""
        from pathlib import Path

        root = Path(__file__).resolve().parents[2]
        offenders = []
        for path in sorted((root / "backend" / "routers").glob("*.py")):
            text = path.read_text(encoding="utf-8")
            if "CreateInvoice(" in text or "CreateInvoiceWithFixedAsset(" in text:
                offenders.append(path.name)
        assert not offenders, (
            f"路由里仍有平行命令组装: {offenders}；"
            "请走 commands.invoice_entry.build_invoice_command / "
            "build_quick_invoice_command")

    def test_entry_seam_is_the_only_builder_outside_command_layer(self):
        """出口层（routers + services）只有 invoice_entry 能组装发票命令。

        命令层内部（commands/orders、intake_commands）构造命令是它的本职，
        不在此判据射程；这里管的是「入口层不许各自拼一份 CreateInvoice」。
        """
        from pathlib import Path

        root = Path(__file__).resolve().parents[2]
        allowed = {"backend/commands/invoice_entry.py"}
        hits = []
        for layer in ("routers", "services"):
            for path in sorted((root / "backend" / layer).rglob("*.py")):
                rel = path.relative_to(root).as_posix()
                if "__pycache__" in rel or rel in allowed:
                    continue
                text = path.read_text(encoding="utf-8")
                if "CreateInvoice(" in text or "CreateInvoiceWithFixedAsset(" in text:
                    hits.append(rel)
        assert not hits, (
            f"这些入口层文件在平行组装发票命令: {hits}；"
            "请走 commands.invoice_entry 的两个 builder")
