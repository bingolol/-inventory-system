"""Actual stdio and HTTP; synthetic unpaid physical returns only, no funds."""
import asyncio
from datetime import date
from decimal import Decimal as D

import pytest

import models
from finance_integration import get_existing_ledger_id
from helpers import get_account_id, make_headers
from models_finance import AccountMove, AccountMoveLine, AccountPartialReconcile, LedgerAccount
from tests.integration.audit_transport_context import fresh
from tests.integration.test_atomic_no_invoice_receipt import _approve


@pytest.mark.parametrize("kind", ["sale", "purchase"])
def test_unpaid_partial_physical_returns(client, db, fresh_tables, tmp_path, kind, monkeypatch):
    original_account = get_account_id()
    new = client.post("/api/accounts", headers=make_headers("user", account_id=original_account), json={
        "name": f"虚构实物退货验收-{kind}", "code": f"SYN-UNPAID-RETURN-{kind}", "type": "company",
        "taxpayer_type": "general", "urban_tax_rate_tier": "city",
    })
    assert new.status_code == 200, new.text
    aid = new.json()["id"]
    h = make_headers("user", account_id=aid)
    money = (models.BankAccount, models.BankTransaction, models.Receipt, models.Payment,
             models.CashFlowTransaction, models.ExpensePaymentAllocation)
    docs = (models.SaleOrder, models.SaleItem, models.PurchaseOrder, models.PurchaseItem,
            models.SaleReturn, models.SaleReturnItem, models.PurchaseReturn,
            models.ReturnAllocation, models.Inventory, models.StockMove, models.Invoice,
            AccountMove, AccountMoveLine, models.LedgerAccountBalance, AccountPartialReconcile)

    def snapshot(tables):
        db.expire_all()
        return tuple(tuple(db.execute(t.__table__.select().order_by(t.id)).all()) for t in tables)

    def stock(product):
        db.expire_all()
        inv = db.query(models.Inventory).filter_by(account_id=aid, product_id=product).one()
        return inv.quantity_l4, inv.total_value_l4

    def amount_map(source, sid, day):
        lid = get_existing_ledger_id(db, aid)
        move = db.query(AccountMove).filter_by(ledger_id=lid, source_type=source, source_id=sid, state="posted").one()
        assert move.date_l1 == date.fromisoformat(day)
        rows = {db.get(LedgerAccount,line.ledger_account_id).code: (line.debit_l2,line.credit_l2)
                for line in move.line_ids}
        assert len(rows) == len(move.line_ids) and sum(r[0] for r in rows.values()) == sum(r[1] for r in rows.values())
        return move, rows

    async def task():
        async with fresh(db, tmp_path) as call:
            context = await call("get_connection_context")
            instance = context["identity"]["instance_id"]
            uid = next(book["ledger_uid"] for book in context["accounts"] if book["id"] == aid)
            assert (await call("set_current_account", dict(account_id=aid, instance_id=instance, ledger_uid=uid)))["current_account_id"] == aid

            async def good(tool, **args):
                res = await call(tool, args)
                assert res.get("ok") and res.get("status") != "pending_confirmation", (tool, res)
                return res

            money_before = snapshot(money)
            sid = (await good("add_supplier", name=f"虚构供货商{kind}"))["supplier"]["id"]
            pid = (await good("add_product", name=f"虚构耗材{kind}", sku=f"SYN-HW-{kind}", category="商品",
                              unit="盒",track_inventory=True))["product"]["id"]
            buy = (await good("create_no_invoice_purchase",supplier_id=sid,business_date="2026-09-10",
                payment_method="company",payment_status="unpaid",purpose="resale",
                items=[dict(product_id=pid,quantity=10,unit_price="100")],idempotency_key="isolated-stock"))["result"]["data"]
            oid = buy["purchase_id"]
            assert stock(pid) == (10, D(1000))
            original_move, bought = amount_map("purchase_order",oid,"2026-09-10")
            assert bought == {"1405": (1000,0), "2202": (0,1000)}
            partner, qty, order_price, net_amount, control = sid, 4, 1000, 600, "2202"
            item_type, balance_key = "supplier", "accounts_payable"
            expected_return = {"2202": (400,0), "1405": (0,400)}
            before_stock, after_stock = (10,1000), (6,600)
            if kind == "sale":
                partner = (await good("add_customer",name="虚构有应收客户"))["customer"]["id"]
                placed = (await good("create_no_invoice_sale", customer_id=partner,business_date="2026-09-11",
                    payment_status="unpaid",tax_rate="0.13",idempotency_key="isolated-sale",
                    items=[dict(product_id=pid,quantity=4,gross_unit_price="113")]))["result"]["data"]
                oid = placed["sale_id"]
                assert stock(pid) == (6, D(600))
                original_move, sold = amount_map("sale_order",oid,"2026-09-11")
                assert sold == {"1122": (452,0),"6001": (0,400),"222101": (0,52),"6401": (400,0),"1405": (0,400)}
                qty, order_price, net_amount, control = 2, 452, 226, "1122"
                item_type, balance_key = "customer","accounts_receivable"
                expected_return = {"6001": (200,0), "222101": (26,0), "1122": (0,226),
                                   "1405": (200,0), "6401": (0,200)}
                before_stock, after_stock = (6,600), (8,800)

            tool = f"return_{kind}_order"
            details = f"get_{kind}_order"
            before = snapshot(docs + money)
            assert snapshot(money) == money_before and stock(pid) == before_stock
            expected_on_return = order_price - net_amount
            facts=dict(order_id=oid,return_date="2026-09-12",reason="虚构同批实物部分退回，未收亦未付款",
                       items=[dict(product_id=pid,quantity=qty)])

            def pending_tokens():
                response = client.get("/api/confirm/pending",headers=h)
                assert response.status_code == 200,response.text
                return {row["confirm_token"] for row in response.json()["pending"]}

            # Old clients without a fixed original intent must not make an approval
            # card or a return. Purchase source-fact preview also needs that identity.
            no_cards = pending_tokens()
            rejected = await call(tool,dict(facts))
            assert rejected["ok"] is False and rejected["error"]["code"]=="VALIDATION_ERROR",rejected
            assert rejected["error"]["data"]["field"]=="idempotency_key",rejected
            assert rejected["error"]["ai_instruction"].startswith("STOP_RETRYING.")
            assert "confirm_token" not in rejected and snapshot(docs+money)==before
            assert pending_tokens()==no_cards
            if kind=="purchase":
                rejected_preview=await call(tool,dict(facts,dry_run=True))
                assert rejected_preview["ok"] is False and rejected_preview["error"]["code"]=="VALIDATION_ERROR",rejected_preview
                assert rejected_preview["error"]["data"]["field"]=="idempotency_key",rejected_preview
                assert "confirm_token" not in rejected_preview and pending_tokens()==no_cards
                assert snapshot(docs+money)==before
            # Same actual business intent through preview, approval and any retries.
            facts["idempotency_key"]=f"synthetic-unpaid-original-return-{kind}"
            preview = await good(tool,**facts,dry_run=True)
            assert preview["dry_run"] and snapshot(docs+money)==before
            pending = await call(tool,facts)
            assert pending["status"]=="pending_confirmation" and snapshot(docs+money)==before,pending
            token = pending["confirm_token"]
            assert pending_tokens()==no_cards|{token}
            preapproval = await call(tool,dict(facts,confirm_token=token))
            assert preapproval["status"]=="pending_confirmation" and preapproval["confirm_token"]==token
            assert snapshot(docs+money)==before
            _approve(client,h,token)
            assert snapshot(docs+money)==before
            result = await good(tool,**facts,confirm_token=token)
            assert result["order"]["id"]==oid and result["order"]["status"]=="completed"
            assert snapshot(money)==money_before and stock(pid)==after_stock

            original = db.get(models.SaleOrder if kind=="sale" else models.PurchaseOrder,oid)
            assert original.account_id==aid and original.total_price_l1==D(order_price)
            assert original.payment_status=="unpaid"
            allocation = db.query(models.ReturnAllocation).filter_by(
                account_id=aid,order_type=f"{kind}_order",order_id=oid,product_id=pid).one()
            assert allocation.quantity==D(qty) and allocation.current_cost==D(qty*100)
            ret_id=allocation.return_id
            posted, lines=amount_map(f"{kind}_return",ret_id,"2026-09-12")
            assert lines==expected_return and "1001" not in lines and "1002" not in lines
            control_line=next(line for line in posted.line_ids if db.get(LedgerAccount,line.ledger_account_id).code==control)
            assert control_line.partner_type==item_type and control_line.partner_id==partner
            original_line=next(line for line in original_move.line_ids if db.get(LedgerAccount,line.ledger_account_id).code==control)
            expected_pair=(original_line.id,control_line.id) if kind=="sale" else (control_line.id,original_line.id)
            edge=db.query(AccountPartialReconcile).filter_by(ledger_id=posted.ledger_id).one()
            assert (edge.debit_move_id,edge.credit_move_id)==expected_pair
            assert edge.amount_l2==D(expected_on_return)
            assert abs(original_line.amount_residual_l2)==D(net_amount) and control_line.amount_residual_l2==0
            if kind=="sale":
                saved=db.get(models.SaleReturn,ret_id)
                assert saved.original_order_id==oid and saved.total_with_tax_l1==D(expected_on_return)
            stmt = (await good("get_balance_sheet",date="2026-09-12",reconcile=False))["balance_sheet"]
            after_due=D(str(stmt[balance_key]["value"]))
            assert after_due==D(net_amount)
            portal=await good(details,order_id=oid)
            assert D(str(portal["order"]["total_price"]))==D(order_price)
            after = snapshot(docs+money)
            # 已消费的令牌不授权第二笔；同一稳定键/事实只能读回精确原次。
            assert result["idempotent_replay"] is False
            cards_after= pending_tokens()
            assert token not in cards_after
            again=await call(tool,dict(facts,confirm_token=token))
            assert again["ok"] is True and again["idempotent_replay"] is True,again
            assert again["return_receipt"]==result["return_receipt"]
            assert again["return_receipt"]["return_id"]==ret_id
            assert "confirm_token" not in again and snapshot(docs+money)==after
            assert pending_tokens()==cards_after
            changed=await call(tool,dict(facts,reason="不同实际退货事实",confirm_token=token))
            assert changed["ok"] is False and changed["error"]["code"]=="DUPLICATE_ENTRY",changed
            assert "confirm_token" not in changed and pending_tokens()==cards_after
            assert snapshot(docs+money)==after
            for start, stop, opening, current, closing, adjustment in (
                ("2026-09-10", "2026-09-11", 0, order_price, order_price, None),
                ("2026-09-10", "2026-09-12", 0, net_amount, net_amount, expected_on_return),
                ("2026-09-12", "2026-09-12", order_price, -expected_on_return, net_amount, expected_on_return),
                ("2026-09-13", "2026-09-13", net_amount, 0, net_amount, 0),
            ):
                query=dict(party_type=item_type,start_date=start,end_date=stop)
                ent=client.get("/api/reconciliations/detail",headers=h,params=dict(query,partner_id=partner))
                lst=client.get("/api/reconciliations",headers=h,params=query)
                assert ent.status_code==lst.status_code==200
                detail=ent.json()
                listing=lst.json()
                [row]=listing["items"]
                summary=listing["summary"]
                columns=("opening_balance","current_amount","paid_amount","closing_balance")
                expected=(opening,current,0,closing)
                summaries=("total_opening","total_current","total_paid","total_closing")
                assert tuple(D(str(detail[key])) for key in columns)==expected, detail
                assert tuple(D(str(row[key])) for key in columns)==expected, row
                assert tuple(D(str(summary[key])) for key in summaries)==expected, summary
                credits=[(i["date"],D(str(i["amount"]))) for i in detail["items"] if i["payment_status"]=="noncash_return"]
                assert credits==([("2026-09-12",-expected_on_return)] if adjustment else [])
                if adjustment is None:
                    assert "balance_status" not in detail and "noncash_return_reduction" not in detail
                else:
                    assert detail["balance_status"]==row["balance_status"]==summary["balance_status"]=="verified_unpaid_returns"
                    assert D(str(detail["noncash_return_reduction"]))==D(str(row["noncash_return_reduction"]))==adjustment
                    assert D(str(summary["total_noncash_return_reduction"]))==adjustment
                assert snapshot(docs+money)==after
            # Probe API behavior when either fact source cannot certify this known history.
            # This only substitutes a read predicate/answer after both successful business assertions.
            import crud.reconciliations as recs
            for evidence, returns in (("has_order_settlement", True), ("linked_unpaid_return_amounts", None)):
                with monkeypatch.context() as mock:
                    mock.setattr(recs, evidence, lambda *args, **kwargs: returns)
                    query=dict(party_type=item_type,start_date="2026-09-10",end_date="2026-09-12")
                    one=client.get("/api/reconciliations/detail",headers=h,params=dict(query,partner_id=partner))
                    many=client.get("/api/reconciliations",headers=h,params=query)
                    assert one.status_code==many.status_code==200
                    detail=one.json()
                    [row]=many.json()["items"]
                    summary=many.json()["summary"]
                    assert detail["balance_status"]==row["balance_status"]==summary["balance_status"]=="needs_review"
                    for key in ("opening_balance","current_amount","paid_amount","closing_balance","noncash_return_reduction"):
                        assert detail[key] is None and row[key] is None
                    for key in ("total_opening","total_current","total_paid","total_closing","total_noncash_return_reduction"):
                        assert summary[key] is None
                    assert not [i for i in detail["items"] if i["payment_status"]=="noncash_return"]
                    assert snapshot(docs+money)==after
            assert before!=after and snapshot(docs+money)==after
            assert portal["unpaid_return_balance"] == {
                "status": "verified_unpaid_return",
                "noncash_return_reduction": float(expected_on_return), "remaining_due": float(net_amount),
            }
            if kind=="sale":
                assert portal["receipt_summary"]=={"net_received":0.0,"remaining_receivable":float(net_amount)}

            # A confirmed company-bank settlement belongs to October, not the earlier
            # September return statement. This creates no cash payment or refund.
            bank = models.BankAccount(account_id=aid, bank_name="虚构公司结算账户",
                                      account_number="SYN-RETURNS-ONLY", balance_l4=D("1000.00"))
            db.add(bank)
            db.commit()
            bank_id = bank.id
            day = "2026-10-01"
            common = dict(amount=str(net_amount), bank_account_id=bank_id, idempotency_key="synthetic-later-bank")
            if kind == "sale":
                source, model = "receipt", models.Receipt
                settled = await good("create_receipt", **common, sale_order_id=oid,
                                     receipt_method="company", receipt_date=day)
                expected_lines = {"1002": (net_amount, 0), control: (0, net_amount)}
            else:
                source, model = "payment", models.Payment
                settled = await good("create_payment", **common, payment_type="purchase",
                                     related_entity_type="purchase_order", related_entity_id=oid,
                                     payment_method="company", payment_date=day, withholding_tax_amount="0")
                expected_lines = {control: (net_amount, 0), "1002": (0, net_amount)}
            db.expire_all()
            settlement = db.query(model).filter_by(account_id=aid).one()
            assert settled["result"]["entity_id"] == settlement.id
            assert settlement.amount_l1 == net_amount and settlement.bank_account_id == bank_id
            _, settlement_lines = amount_map(source, settlement.id, day)
            assert settlement_lines == expected_lines
            historical = dict(party_type=item_type, start_date="2026-09-10", end_date="2026-09-30")
            after_settlement = snapshot(docs + money)
            listing = (await good("list_partner_balances", **historical))["partner_balances"]
            [row] = listing["items"]
            one = client.get("/api/reconciliations/detail", headers=h,
                             params=dict(historical, partner_id=partner))
            assert one.status_code == 200, one.text
            detail, summary = one.json(), listing["summary"]
            assert detail["balance_status"] == row["balance_status"] == summary["balance_status"] == "verified_unpaid_returns"
            for result in (detail, row):
                assert tuple(D(str(result[key])) for key in columns) == (0, net_amount, 0, net_amount), result
                assert D(str(result["noncash_return_reduction"])) == expected_on_return
            assert tuple(D(str(summary[key])) for key in summaries) == (0, net_amount, 0, net_amount)
            assert snapshot(docs + money) == after_settlement

            # Including October 1 is genuinely mixed return + actual settlement.
            # It still fails closed rather than publishing the pure-return amount.
            mixed = client.get("/api/reconciliations/detail", headers=h,
                               params=dict(historical, end_date=day, partner_id=partner))
            assert mixed.status_code == 200, mixed.text
            assert mixed.json()["balance_status"] == "needs_review"
            assert all(mixed.json()[key] is None for key in columns)
            assert snapshot(docs + money) == after_settlement
    asyncio.run(task())
