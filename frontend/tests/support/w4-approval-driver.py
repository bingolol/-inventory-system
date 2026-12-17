"""Run only inside the owned browser fixture; never targets a developer database."""

import json
import os
import re
import sqlite3
import subprocess
import sys
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT / "backend"), str(ROOT / "tests"), str(ROOT)]


def owned_runtime():
    manifest_path = Path(os.environ["INVENTORY_E2E_MANIFEST"]).resolve()
    runtime = json.loads(manifest_path.read_text(encoding="utf-8"))
    root = Path(runtime["workspace"]).resolve()
    marker = json.loads((root / ".inventory-test-workspace.json").read_text(encoding="utf-8"))
    endpoints = [urlsplit(runtime[k]) for k in ("frontend_url", "backend_url")]
    if not (
        manifest_path.parent == root
        and marker == {"root": str(root), "run_id": runtime["run_id"]}
        and os.environ.get("INVENTORY_TEST_MODE") == "1"
        and os.environ.get("INVENTORY_TEST_RUN_ID") == runtime["run_id"]
        and Path(os.environ["INVENTORY_WORKSPACE"]).resolve() == root
        and all(x.scheme == "http" and x.hostname == "127.0.0.1"
                and x.port not in (None, 8000, 8001, 5173) for x in endpoints)
        and endpoints[0].port != endpoints[1].port
    ):
        raise RuntimeError("Refusing accounts outside the owned synthetic browser fixture")
    import workspace
    from instance_identity import build_identity

    db_path = Path(workspace.get_db_path()).resolve()
    if (
        db_path.parent != root
        or not db_path.is_file()
        or workspace.get_test_run_id() != runtime["run_id"]
        or build_identity(ROOT, root) != runtime["identity"]
    ):
        raise RuntimeError("Synthetic database/worktree identity mismatch")
    return runtime, db_path


def seed(run_id, fixture_id):
    import database
    import models
    from factories import ensure_default_account
    from sqlalchemy import func

    tag = run_id[:6] + fixture_id[:12]
    codes = [f"synthetic-w4-{tag}-{part}" for part in ("a", "b")]
    names = [f"松桥测试经营账 {tag}", f"白石测试分部账 {tag}"]
    database.set_maintenance_mode(True)
    try:
        with database.SessionLocal() as db:
            first = (db.query(func.max(models.Account.id)).scalar() or 0) + 1
            ids = [first, first + 1]
            for account, name, code in zip(ids, names, codes):
                ensure_default_account(db, account_id=account, name=name, code=code)
            customer = models.Customer(account_id=ids[0], name=f"青瓦图文店 {tag}")
            product = models.Product(
                account_id=ids[0], name="上门打印机维修", sku=f"BROWSER-W4-{tag.upper()}",
                category="服务", unit="次", track_inventory_l3=False,
            )
            banks = [
                models.BankAccount(account_id=account, bank_name=name,
                                   account_number=f"BROWSER-W4-{tag}-{account}", balance_l4=Decimal("0"))
                for account, name in zip(ids, [f"经营微信A {tag}", f"经营微信B {tag}"])
            ]
            db.add_all([customer, product, *banks])
            db.flush()
            data = {"accounts": ids, "codes": codes, "names": names,
                    "customer_id": customer.id, "customer_name": customer.name, "product_id": product.id,
                    "bank_ids": [bank.id for bank in banks], "bank_name": banks[0].bank_name,
                    "bank_number": banks[0].account_number}
            db.commit()
            return data
    finally:
        database.set_maintenance_mode(False)


def snapshot(path, fixture):
    with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as db:
        db.execute("PRAGMA query_only = 1")
        accounts = fixture["accounts"]
        return {
            "sales": db.execute(
                "SELECT id,account_id,customer_id,total_price_l1,substr(sale_date_l1,1,10)"
                " FROM sale_orders WHERE account_id IN (?,?) ORDER BY id", accounts,
            ).fetchall(),
            "receipts": db.execute(
                "SELECT id,account_id,bank_account_id,amount_l1,substr(receipt_date_l1,1,10),"
                "settled_entity_id,bank_transaction_id FROM receipts WHERE account_id IN (?,?) ORDER BY id", accounts,
            ).fetchall(),
            "bank_transactions": db.execute(
                "SELECT id,account_id,bank_account_id,amount_l1,substr(transaction_date_l1,1,10)"
                " FROM bank_transactions WHERE account_id IN (?,?) ORDER BY id", accounts,
            ).fetchall(),
            "bank_balances": db.execute(
                "SELECT account_id,balance_l4 FROM bank_accounts WHERE id IN (?,?) ORDER BY account_id",
                fixture["bank_ids"],
            ).fetchall(),
            "vouchers": db.execute(
                "SELECT g.code,m.source_type,m.source_id,m.state,count(l.id),"
                "ROUND(sum(l.debit_l2)*100),ROUND(sum(l.credit_l2)*100)"
                " FROM account_moves m JOIN ledgers g ON g.id=m.ledger_id"
                " LEFT JOIN account_move_lines l ON l.move_id=m.id"
                " WHERE g.code IN (?,?) GROUP BY m.id ORDER BY m.source_type,m.id",
                fixture["codes"],
            ).fetchall(),
        }


def call_mcp(runtime, fixture, operation):
    env = dict(os.environ, PYTHONUTF8="1",
               PYTHONPATH=os.pathsep.join(map(str, (ROOT / "backend", ROOT / "tests", ROOT))))
    proc = subprocess.Popen(
        [sys.executable, "-B", "-m", "mcp_server.server"], env=env, cwd=ROOT,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8",
    )
    seq = 0

    def rpc(method, params, *, notify=False):
        nonlocal seq
        seq += 1
        msg = {"jsonrpc": "2.0", "method": method, "params": params}
        if not notify:
            msg["id"] = seq
        proc.stdin.write(json.dumps(msg) + "\n")
        proc.stdin.flush()
        if notify:
            return None
        for line in proc.stdout:
            response = json.loads(line)
            if response.get("id") == seq:
                return response["result"]
        raise RuntimeError(f"Synthetic MCP response missing for {method}")

    def call(name, args):
        result = rpc("tools/call", {"name": name, "arguments": args})
        return {"is_error": result.get("isError", False), "body": json.loads(result["content"][0]["text"])}

    try:
        rpc("initialize", {"protocolVersion": "2024-11-05", "capabilities": {},
                           "clientInfo": {"name": "isolated-w4-browser", "version": "1"}})
        rpc("notifications/initialized", {}, notify=True)
        connection = call("get_connection_context", {})
        if connection["body"]["identity"] != runtime["identity"]:
            raise RuntimeError("Synthetic MCP instance differs from browser runtime")
        selected = call("set_current_account", {
            "account_id": fixture["accounts"][0], "instance_id": runtime["identity"]["instance_id"],
        })
        if selected["is_error"]:
            raise RuntimeError("Could not select the synthetic sales ledger")

        amount, date = operation["amount"], operation["date"]
        args = {
            "sale": {"customer_id": fixture["customer_id"], "business_date": date,
                     "items": [{"product_id": fixture["product_id"], "quantity": 1, "gross_unit_price": amount}],
                     "idempotency_key": f"browser-w4-{runtime['run_id']}-{operation['fixture_id']}-{amount}"},
            "receipt_date": date, "bank_account_id": fixture["bank_ids"][0], "amount": amount,
        }
        if operation["mode"] == "execute":
            args["confirm_token"] = operation["token"]
        return call("create_no_invoice_sale_with_receipt", args)
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def main():
    runtime, db_path = owned_runtime()
    operation = json.load(sys.stdin)
    mode = operation["mode"]
    fixture_id = operation["fixture_id"]
    if not re.fullmatch(r"[a-f0-9]{32}", fixture_id):
        raise RuntimeError("Invalid synthetic fixture identifier")
    fixture_file = db_path.parent / f"browser-w4-{fixture_id}.json"
    if mode == "seed":
        if fixture_file.exists():
            raise RuntimeError("Synthetic fixture was already created")
        fixture = seed(runtime["run_id"], fixture_id)
        fixture_file.write_text(json.dumps(fixture, ensure_ascii=False), encoding="utf-8")
        result = fixture
    else:
        fixture = json.loads(fixture_file.read_text(encoding="utf-8"))
        if mode == "read":
            result = snapshot(db_path, fixture)
        elif mode in ("request", "execute"):
            result = call_mcp(runtime, fixture, operation)
        else:
            raise RuntimeError("Unknown synthetic operation")
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
