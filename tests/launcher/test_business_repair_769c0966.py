"""Isolated HTTP regression. Run this file with --browser for the built UI."""
import logging

import sys, re
from pathlib import Path

logger = logging.getLogger(__name__)

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tests.launcher.test_bank_reconciliation_revision_211eb04 import (
    isolated,
    new,
    ok,
    statement,
    params,
    entry,
)


def test_bank_book_net_zero_change():
    with isolated() as c:
        for confirm_first in (False, True):
            b = new(c, "调节表确认" + ("后" if confirm_first else "前") + "等额收支")
            entry(c, b, 100, "2026-07-18")
            entry(c, b, 20, "2026-08-05")
            s = statement(c, b, 100, 120, 20, "结息")
            query = params(b, s)
            rec = ok(c, "POST", "bank/reconcile", params=query)
            path = f"bank/reconciliation/{rec['id']}"
            if confirm_first:
                ok(c, "POST", path + "/confirm")
            entry(c, b, 13, "2026-08-14")
            ok(
                c,
                "POST",
                "bank/entry",
                json=dict(
                    entry_type="bank_fee",
                    amount="13",
                    transaction_date="2026-08-15",
                    bank_account_id=b,
                ),
            )
            data = ok(c, "GET", "bank/reconciliation", params=query)
            assert data["status"] == "pending_review" and not data["can_confirm"]
            assert (
                data["reason_code"] == "bank_book_source_changed" and data["can_revise"]
            )
            assert c.post(path + "/confirm").status_code == 422
            if confirm_first:
                aid = c.headers["X-Account-ID"]
                for quarter in (1, 2, 3):
                    ok(
                        c,
                        "POST",
                        f"accounts/{aid}/qualification-facts",
                        json={
                            "caliber": "prepayment",
                            "year": 2026,
                            "quarter": quarter,
                            "employee_count": 1,
                            "asset_input_value": "10000",
                            "asset_input_unit": "元",
                            "industry_restricted": False,
                            "industry_source": "仅合成测试",
                            "small_micro_declared": True,
                            "source_file": "合成季度表",
                            "source_location": "第3页",
                            "verify_status": "qualified",
                        },
                    )
                close = c.post(
                    "finance/month-close",
                    json={"period": "2026-08", "require_confirm": True},
                )
                assert (
                    close.status_code == 422
                    and "bank_book_source_changed" in close.text
                ), close.text
            ok(c, "POST", path + "/revise", json={"reason": "核实新增两笔等额收支"})
            revised = ok(c, "GET", "bank/reconciliation", params=query)
            assert revised["id"] != rec["id"] and revised["supersedes_id"] == rec["id"]
            assert sorted((i["item_type"], i["amount"]) for i in revised["items"]) == [
                ("book_paid_not_bank", 13),
                ("book_received_not_bank", 13),
            ]
            logger.info('%s %s', "net zero protected", confirm_first)


def select(p, c, name, path):
    from playwright.sync_api import expect

    url = str(c.base_url).removesuffix("/api/")
    u, pw = c.synthetic_login
    p.goto(url, wait_until="domcontentloaded")
    p.get_by_placeholder("用户名", exact=True).fill(u)
    p.get_by_placeholder("密码", exact=True).fill(pw)
    with p.expect_response(lambda r: "/api/auth/login" in r.url) as login:
        p.locator(".login-btn").click()
    assert login.value.status == 200
    p.locator(".acct-sl").click()
    p.get_by_role("option", name=name, exact=True).click()
    expect(p.locator(".side-acct")).to_contain_text(name)
    p.goto(url + path, wait_until="domcontentloaded")


def lifecycle(browser, c):
    from playwright.sync_api import expect

    name = "合成停启盘点与退货"
    new(c, name)
    aid = int(c.headers["X-Account-ID"])

    def post(path, **data):
        return ok(c, "POST", path, json=data)

    def objid(v):
        return v.get("id") or v["entity_id"]

    p = objid(
        post(
            "products",
            name="合成库存",
            sku="CHK",
            min_stock=0,
            unit="个",
            purchase_price=60,
            sale_price=100,
            track_inventory=True,
            category="测试",
            initial_stock=0,
        )
    )
    path = "business-attempts/inventory_adjust"
    inv = dict(
        product_id=p,
        quantity=3,
        adjust_date="2026-08-02",
        reason="合成实盘",
        unit_cost=60,
        approved=False,
    )
    post(path, **inv)
    service = objid(
        post(
            "products",
            name="合成服务",
            sku="SERV",
            min_stock=0,
            unit="次",
            purchase_price=0,
            sale_price=100,
            track_inventory=False,
            category="服务",
            initial_stock=0,
        )
    )
    customer = objid(post("customers", name="合成客户", confirm_duplicate_name=True))
    sale = post(
        "business-attempts/sale",
        customer_id=customer,
        business_date="2026-08-02",
        payment_status="unpaid",
        items=[dict(product_id=service, quantity=1, gross_unit_price="100.00")],
    )
    post("business-attempts/sale/" + sale["attempt"]["attempt_id"] + "/execute")
    order = ok(c, "GET", "sales")["items"][0]
    retpath = "business-attempts/sale_return"
    ret = dict(
        order_id=order["id"],
        return_date="2026-08-03",
        reason="合成退货申请",
        items=[dict(product_id=service, quantity=1)],
    )
    post(retpath, **ret)
    supplier = objid(post("suppliers", name="合成供应商", confirm_duplicate_name=True))
    purchased = post(
        "business-attempts/purchase",
        supplier_id=supplier,
        purpose="resale",
        payment_method="company",
        payment_status="unpaid",
        business_date="2026-08-02",
        items=[dict(product_id=p, quantity=1, unit_price="60.00")],
    )
    post("business-attempts/purchase/" + purchased["attempt"]["attempt_id"] + "/execute")
    purchase = ok(c, "GET", "purchases")["items"][0]
    buy_path = "business-attempts/purchase_return"
    buy_return = dict(
        order_id=purchase["id"],
        return_date="2026-08-03",
        reason="合成采购退货",
        items=[dict(product_id=p, quantity=1)],
    )
    post(buy_path, **buy_return)
    for state in ["disabled", "active"]:
        post(
            f"accounts/{aid}/lifecycle",
            state=state,
            reason="合成账暂停后恢复",
            confirm_reenable=True,
        )
        a = next(x for x in ok(c, "GET", "accounts") if x["id"] == aid)
        c.headers.update(
            {
                "X-Account-ID": str(a["id"]),
                "X-Ledger-UID": a["ledger_uid"],
                "X-Ledger-Revision": str(a["lifecycle_revision"]),
                "X-Ledger-Grant": a["membership_generation"],
            }
        )
    p = browser.new_page(viewport={"width": 1440, "height": 980})
    p.set_default_timeout(15000)
    for i, (kind, old, data, url, button) in enumerate(
        [
            ("盘点", path, inv, "/inventory-goods?tab=inventory", "待核盘点原次"),
            ("销售退货", retpath, ret, "/sales-customers?tab=sales", "退货原次核对"),
            ("采购退货", buy_path, buy_return, "/supply-chain", "退货原次核对"),
        ]
    ):
        if not i:
            select(p, c, name, url)
        else:
            p.goto(
                str(c.base_url).removesuffix("/api/") + url,
                wait_until="domcontentloaded",
            )
        with p.expect_response(
            lambda r: r.request.method == "GET" and old in r.url
        ) as actual:
            p.get_by_role("button", name=button, exact=True).click()
        rec = actual.value.json()["attempt"]
        assert rec["state"] == "reserved" and rec["scope_state"] == "lifecycle_changed"
        assert rec["can_discard_not_recorded"] is True
        dialog = p.get_by_role("dialog").last

        other = {**data, "reason": "下一张业务"}
        r = c.post(old, json=other)
        logger.info('%s %s %s %s', kind, "新单", r.status_code, r.json().get("error", {}).get("code"))

        assert r.status_code == 409
        discard = dialog.get_by_role("button", name=re.compile("放弃.*未入账"))
        expect(discard).to_be_enabled()
        expect(dialog.get_by_role("button", name=re.compile("重试"))).to_have_count(0)
        discard.click()
        p.get_by_role("button", name="确认", exact=True).click()
        with p.expect_response(
            lambda r: r.request.method == "DELETE" and old in r.url
        ) as released:
            p.get_by_role("button", name="重新确认原次", exact=True).click()
        assert released.value.status == 200, released.value.text()
        assert ok(c, "GET", old)["attempt"] is None
        assert post(old, **other)["created"]
        logger.info('%s %s', kind, "discarded and next reserved")
    p.close()


def invoice(browser, c, purpose):
    from playwright.sync_api import expect

    name = "采购用途验收" + purpose
    new(c, name)
    ok(
        c,
        "POST",
        "products",
        json=dict(
            name="合成硒鼓",
            sku="TEST-TONER",
            min_stock=0,
            unit="个",
            purchase_price=100,
            sale_price=150,
            track_inventory=True,
            category="耗材",
            initial_stock=0,
        ),
    )
    ok(
        c,
        "POST",
        "suppliers",
        json=dict(name="合成供应商", confirm_duplicate_name=True),
    )
    p = browser.new_page(viewport={"width": 1520, "height": 1040})
    p.set_default_timeout(8000)
    select(p, c, name, "/supply-chain")
    p.get_by_role("button", name=re.compile("新建采购")).first.click()
    d = p.locator(".el-dialog:visible").last

    def choose(selector, txt):
        selector.click()
        opt = p.locator(".el-select-dropdown__item:visible").filter(has_text=txt).first
        opt.click()

    choose(
        d.locator(".el-form-item")
        .filter(has_text="供应商")
        .first.locator(".el-select")
        .first,
        "合成供应商",
    )
    day = d.locator(".el-date-editor input").first
    day.fill("2026-08-17")
    day.press("Enter")
    choose(
        d.locator(".el-form-item")
        .filter(has_text="税率")
        .first.locator(".el-select")
        .first,
        re.compile(r"^1%"),
    )
    d.get_by_placeholder("请输入发票号码").fill("26610000000000051234")
    choose(
        d.locator(".el-form-item")
        .filter(has_text="发票类型")
        .first.locator(".el-select")
        .first,
        "普通发票",
    )
    choose(d.locator(".el-table .el-select").first, "合成硒鼓")

    submit = d.get_by_role("button", name="确认采购")
    submit.click()
    expect(d.locator(".el-form-item__error").filter(has_text="用途")).to_be_visible()
    choose(
        d.locator(".el-form-item")
        .filter(has_text="采购用途")
        .first.locator(".el-select")
        .first,
        "转售" if purpose == "resale" else "维修/生产用",
    )
    with p.expect_response(
        lambda r: r.request.method == "POST" and "/api/invoices/quick" in r.url
    ) as receipt:
        submit.click()
    response = receipt.value
    assert response.status == 200, response.text()
    assert response.request.post_data_json["purpose"] == purpose
    assert len(ok(c, "GET", "purchases")["items"]) == 1
    moves = ok(c, "GET", "finance/journal/moves")["items"]
    assert len(moves) == 1 and moves[0]["state"] == "posted"
    expect(d).not_to_be_visible()
    logger.info('%s %s %s', "purchase posted", purpose, response.request.post_data_json["amount_with_tax"])
    p.close()


def expense(browser, c, refresh=False):
    from playwright.sync_api import expect

    name = "费用重试" + ("刷新" if refresh else "原窗口")
    new(c, name)
    p = browser.new_page(viewport={"width": 1440, "height": 980})
    p.set_default_timeout(15000)
    select(p, c, name, "/expense-outlay")
    add = p.get_by_role("button", name="新增费用")
    add.click()
    dialog = p.get_by_role("dialog", name="新增费用")

    def fill():
        d = dialog.locator(".el-date-editor input").first
        d.fill("2026-08-01")
        d.press("Enter")
        dialog.get_by_placeholder("如 办公用品").fill("办公用品")
        dialog.locator(".ff").filter(has_text="金额").locator("input").last.fill("58")
        dialog.locator("textarea").first.fill("清洁耗材测试")

    fill()
    save = dialog.get_by_role("button", name="保存")
    payloads = []

    def control(route):
        if route.request.method != "POST":
            route.continue_()
            return
        payloads.append(route.request.post_data_json)
        if len(payloads) == 1:
            response = route.fetch()
            assert response.status == 200
            route.abort("failed")
        else:
            route.continue_()

    p.route("**/api/expenses", control)
    with p.expect_event(
        "requestfailed",
        predicate=lambda r: r.method == "POST" and "/api/expenses" in r.url,
    ):
        save.click()

    def facts():
        rows = ok(c, "GET", "expenses")["items"]
        moves = ok(c, "GET", "finance/journal/moves")["items"]
        assert all(m["state"] == "posted" for m in moves)
        return sorted(x["id"] for x in rows), sorted(m["id"] for m in moves)

    first = facts()
    assert len(first[0]) == len(first[1]) == 1
    if refresh:
        p.reload()
        add.click()
        expect(p.get_by_text("上次费用已有回执", exact=True)).to_be_visible()
        assert facts() == first
        p.get_by_role("button", name="已核对，另记新费用").click()
        fill()
        save.click()
        p.get_by_role("button", name="确为另一笔，创建").click()
        expect(dialog).not_to_be_visible()
        assert (
            payloads[0]["request_id"]
            != payloads[1]["request_id"]
            == payloads[2]["request_id"]
        )
        assert all(len(ids) == 2 for ids in facts())
    else:
        p.wait_for_timeout(63000)
        save.click()
        expect(dialog).not_to_be_visible()
        assert len(payloads) == 2 and payloads[0] == payloads[1]
        assert facts() == first
    logger.info('%s %s', name, facts())
    p.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    if "--browser" in sys.argv:
        from playwright.sync_api import sync_playwright

        with isolated() as client, sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            try:
                invoice(browser, client, "resale")
                invoice(browser, client, "materials")
                lifecycle(browser, client)
                expense(browser, client, refresh=True)
                expense(browser, client)
            finally:
                browser.close()
    else:
        test_bank_book_net_zero_change()
