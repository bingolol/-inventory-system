"""最小测试: 直接调用 get_sale_order 和 list_invoices 验证"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "backend"))

from mcp_server import account_context, tool_dispatcher
from mcp_server.tools import get_sale_order, list_invoices

account_context.set_current_account_id(1)

# 测试 list_invoices
print("=== list_invoices ===")
result = list_invoices({"direction": "out", "date_from": "2026-06-25", "date_to": "2026-06-25"})
print(f"invoices count: {len(result.get('invoices', []))}")
for inv in result.get("invoices", [])[:3]:
    print(f"  id={inv['id']}, no={inv['invoice_no']}, date={inv['issue_date']}")

# 测试 get_sale_order (用已有的 id=1)
print("\n=== get_sale_order(id=1) ===")
result = get_sale_order({"order_id": 1})
print(f"keys: {list(result.keys())}")
print(f"order: {result.get('order')}")
print(f"items: {result.get('items')}")
print(f"invoices: {result.get('invoices')}")
