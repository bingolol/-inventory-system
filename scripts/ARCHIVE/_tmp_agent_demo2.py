"""扮演端侧 agent, 通过 MCP stdio 协议真正跑业务流程 (含新 tool 验证)。

模拟巧游 sim 2025-12 的核心业务, 但用 2026-07-07 的日期避免冲突。
新增 tool 验证: list_invoices / get_sale_order / list_journal_entries / 政策适用判断 resource
"""
import asyncio
import json
import subprocess
import sys
import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent
BACKEND_DIR = PROJECT_ROOT / "backend"


class MCPClient:
    def __init__(self, proc):
        self.proc = proc
        self.req_id = 0

    async def send(self, method, params=None):
        self.req_id += 1
        msg = {"jsonrpc": "2.0", "id": self.req_id, "method": method}
        if params is not None:
            msg["params"] = params
        line = json.dumps(msg) + "\n"
        self.proc.stdin.write(line.encode())
        await self.proc.stdin.drain()
        line = await self.proc.stdout.readline()
        if not line:
            err = await self.proc.stderr.read()
            raise RuntimeError(f"server 无响应, stderr: {err.decode(errors='replace')}")
        return json.loads(line.decode())

    async def notify(self, method, params=None):
        msg = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        self.proc.stdin.write((json.dumps(msg) + "\n").encode())
        await self.proc.stdin.drain()

    async def call_tool(self, name, arguments):
        resp = await self.send("tools/call", {"name": name, "arguments": arguments})
        result = resp.get("result", {})
        is_error = result.get("isError", False)
        text = result.get("content", [{}])[0].get("text", "") if result.get("content") else ""
        try:
            data = json.loads(text) if text.strip() else {}
            return is_error, data
        except json.JSONDecodeError:
            return is_error, text

    async def read_resource(self, uri):
        resp = await self.send("resources/read", {"uri": uri})
        result = resp.get("result", {})
        contents = result.get("contents", [])
        if contents:
            text = contents[0].get("text", "")
            try:
                return json.loads(text) if text.strip() else {}
            except json.JSONDecodeError:
                return text
        return None


async def main():
    env = os.environ.copy()
    env["PYTHONPATH"] = f"{PROJECT_ROOT};{BACKEND_DIR};{env.get('PYTHONPATH', '')}"

    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "mcp_server.server",
        cwd=str(PROJECT_ROOT),
        env=env,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )

    client = MCPClient(proc)
    BIZ_DATE = "2026-07-07"

    try:
        print("=" * 70)
        print("  MCP v2 验证 (新 tool: 历史查询 + 红冲 + 主数据)")
        print("=" * 70)

        await client.send("initialize", {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "agent-demo2", "version": "1.0"},
        })
        await client.notify("notifications/initialized")

        # Step 1: 选账本
        is_err, data = await client.call_tool("set_current_account", {"account_id": 1})
        acc = data["current_account"]
        print(f"[1] set_current_account: {acc['name']} (taxpayer={acc.get('taxpayer_type')})")

        # Step 2: 新 tool — add_customer (P3 细粒度)
        is_err, data = await client.call_tool("add_customer", {"name": "MCP测试客户_临时"})
        print(f"[2] add_customer: is_err={is_err}, data={data}")
        customer_id = data.get("customer", {}).get("id") if not is_err else None

        # Step 3: 新 tool — add_product (P3 细粒度)
        is_err, data = await client.call_tool("add_product", {
            "name": "MCP测试服务_临时", "track_inventory": False
        })
        print(f"[3] add_product: is_err={is_err}, data={data}")
        product_id = data.get("product", {}).get("id") if not is_err else None

        # Step 4: 销售单+发票 (P1-4 验证 sale_order_id 显式返回)
        is_err, data = await client.call_tool("create_sale_order_with_invoice", {
            "customer_name": "MCP测试客户_临时",
            "sale_date": BIZ_DATE,
            "items": [{
                "product_id": product_id,
                "quantity": 1,
                "unit_price": 1500.00,
                "tax_rate": "0.01",
            }],
            "invoice_type": "ordinary",
            "notes": "MCP v2 测试",
        })
        print(f"[4] create_sale_order_with_invoice: is_err={is_err}")
        print(f"    invoice_id={data.get('invoice_id')}, sale_order_id={data.get('sale_order_id')}")
        sale_order_id = data.get("sale_order_id")

        # Step 5: 新 tool — list_invoices (P0 历史查询)
        is_err, data = await client.call_tool("list_invoices", {
            "direction": "out", "date_from": BIZ_DATE, "date_to": BIZ_DATE
        })
        invoices = data.get("invoices", [])
        print(f"[5] list_invoices: {len(invoices)} 张销项发票")

        # Step 6: 新 tool — get_sale_order (P0 历史查询)
        is_err, data = await client.call_tool("get_sale_order", {"order_id": sale_order_id})
        order = data.get("order", {})
        print(f"[6] get_sale_order: order_no={order.get('order_no')}, items={len(data.get('items', []))}, "
              f"invoices={len(data.get('invoices', []))}, receipts={len(data.get('receipts', []))}")

        # Step 7: 收款
        is_err, data = await client.call_tool("create_receipt", {
            "sale_order_id": sale_order_id,
            "amount": 1500.00,
            "payment_date": BIZ_DATE,
            "description": "MCP v2 测试收款",
        })
        print(f"[7] create_receipt: is_err={is_err}")
        receipt_id = None
        if not is_err:
            # receipt_id 需从 result 拿
            result_obj = data.get("result", {})
            if isinstance(result_obj, dict):
                receipt_id = result_obj.get("id")

        # Step 8: 新 tool — list_journal_entries (P0 历史查询)
        is_err, data = await client.call_tool("list_journal_entries", {
            "date_from": BIZ_DATE, "date_to": BIZ_DATE
        })
        entries = data.get("entries", [])
        print(f"[8] list_journal_entries: {len(entries)} 张凭证")
        for e in entries[:3]:
            print(f"    - #{e['id']} {e['move_type']} ({e['source_model']}) lines={len(e['lines'])}")

        # Step 9: 新 tool — reverse_receipt (P0 红冲, 把收款冲红验证)
        if receipt_id:
            is_err, data = await client.call_tool("reverse_receipt", {
                "receipt_id": receipt_id, "reason": "MCP v2 测试红冲"
            })
            print(f"[9] reverse_receipt: is_err={is_err}")

        # Step 10: 新 resource — 政策适用判断 (P2-7)
        policy_data = await client.read_resource(
            "accounting://policy/vat/applicable?period=2026-07"
        )
        if isinstance(policy_data, dict):
            print(f"[10] policy/vat/applicable: taxpayer={policy_data.get('taxpayer_type')}, "
                  f"applicable_rate={policy_data.get('applicable_rate')}, "
                  f"is_vat_exempt={policy_data.get('is_vat_exempt')}")
        else:
            print(f"[10] policy/vat/applicable: {policy_data}")

        # Step 11: 新 tool — period 格式校验 (P2-5, 故意传错格式看是否拦截)
        is_err, data = await client.call_tool("declare_vat", {"period": "2026-07"})
        # 当前账本是一般纳税人, 2026-07 是合法格式, 应该不会拦截 (但申报会失败因为没月结)
        print(f"[11] declare_vat period=2026-07 (general): is_err={is_err}, 错误={data if is_err else 'OK'}")

        # Step 12: period 格式校验 — 故意传非法格式
        is_err, data = await client.call_tool("declare_vat", {"period": "2026-Q3"})
        # 一般纳税人传 Q 格式应该被拦截
        print(f"[12] declare_vat period=2026-Q3 (general 应拦截): is_err={is_err}")

        print("\n" + "=" * 70)
        print("  MCP v2 验证完成")
        print("=" * 70)
        return True

    finally:
        proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), timeout=5)
        except asyncio.TimeoutError:
            proc.kill()


if __name__ == "__main__":
    success = asyncio.run(main())
    sys.exit(0 if success else 1)
