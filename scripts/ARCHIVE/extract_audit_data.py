"""从 audit_logs after_data 提取巧游电子的业务数据"""
import sqlite3
import json

DB_RESTORED = r"C:\Users\Administrator\Desktop\inventory-system\backend\restored.db"

conn = sqlite3.connect(DB_RESTORED)
cursor = conn.cursor()

# 1. 检查 invoices audit_logs 的 after_data
print("=== 巧游电子 invoices audit_logs 样本 ===")
cursor.execute("""
    SELECT entity_id, action, after_data
    FROM audit_logs
    WHERE entity_type='invoices' AND account_id=2 AND after_data IS NOT NULL
    ORDER BY entity_id
    LIMIT 5
""")
for r in cursor.fetchall():
    print(f"  entity_id={r[0]}, action={r[1]}")
    try:
        data = json.loads(r[2]) if isinstance(r[2], str) else r[2]
        if isinstance(data, dict):
            # 打印所有 key
            print(f"    keys: {list(data.keys())}")
            # 打印关键字段
            for k in ["id", "invoice_number", "direction", "invoice_type", "tax_rate",
                       "amount_without_tax", "tax_amount", "amount_with_tax",
                       "seller_name", "buyer_name", "issue_date", "account_id"]:
                if k in data:
                    print(f"    {k}: {data[k]}")
    except Exception as e:
        print(f"    解析失败: {e}")
    print()

# 2. 检查不同的 entity_id 数量
print("=== 巧游电子各实体不同 entity_id 数量 ===")
for et in ["invoices", "sale_orders", "purchase_orders", "expenses", "receipts", "fixed_assets", "products"]:
    cursor.execute("""
        SELECT COUNT(DISTINCT entity_id), MIN(entity_id), MAX(entity_id)
        FROM audit_logs
        WHERE entity_type=? AND account_id=2
    """, (et,))
    r = cursor.fetchone()
    print(f"  {et}: {r[0]} 个 (id 范围: {r[1]} - {r[2]})")

# 3. 检查 action 分布
print("\n=== 巧游电子 invoices action 分布 ===")
cursor.execute("""
    SELECT action, COUNT(*)
    FROM audit_logs
    WHERE entity_type='invoices' AND account_id=2
    GROUP BY action
""")
for r in cursor.fetchall():
    print(f"  {r[0]}: {r[1]}")

# 4. 检查 sale_orders audit_logs
print("\n=== 巧游电子 sale_orders audit_logs ===")
cursor.execute("""
    SELECT entity_id, action, after_data
    FROM audit_logs
    WHERE entity_type='sale_orders' AND account_id=2 AND after_data IS NOT NULL
    ORDER BY entity_id
""")
for r in cursor.fetchall():
    print(f"  entity_id={r[0]}, action={r[1]}")
    try:
        data = json.loads(r[2]) if isinstance(r[2], str) else r[2]
        if isinstance(data, dict):
            for k in ["id", "order_no", "customer_id", "order_type", "total_price_l1",
                       "tax_amount_l1", "sale_date_l1", "payment_status", "status", "account_id"]:
                if k in data:
                    print(f"    {k}: {data[k]}")
    except:
        pass
    print()

# 5. 检查 expenses audit_logs
print("\n=== 巧游电子 expenses audit_logs ===")
cursor.execute("""
    SELECT entity_id, action, after_data
    FROM audit_logs
    WHERE entity_type='expenses' AND account_id=2 AND after_data IS NOT NULL
    ORDER BY entity_id
""")
for r in cursor.fetchall():
    print(f"  entity_id={r[0]}, action={r[1]}")
    try:
        data = json.loads(r[2]) if isinstance(r[2], str) else r[2]
        if isinstance(data, dict):
            for k in ["id", "account_id", "category", "functional_category", "amount_l1",
                       "expense_date_l1", "payment_method", "payment_status", "description"]:
                if k in data:
                    print(f"    {k}: {data[k]}")
    except:
        pass
    print()

# 6. 检查 receipts audit_logs
print("\n=== 巧游电子 receipts audit_logs ===")
cursor.execute("""
    SELECT entity_id, action, after_data
    FROM audit_logs
    WHERE entity_type='receipts' AND account_id=2 AND after_data IS NOT NULL
    ORDER BY entity_id
""")
for r in cursor.fetchall():
    print(f"  entity_id={r[0]}, action={r[1]}")
    try:
        data = json.loads(r[2]) if isinstance(r[2], str) else r[2]
        if isinstance(data, dict):
            print(f"    keys: {list(data.keys())}")
            for k in ["id", "account_id", "receipt_no", "amount_l1", "receipt_date_l1",
                       "receipt_type", "related_entity_type", "related_entity_id"]:
                if k in data:
                    print(f"    {k}: {data[k]}")
    except:
        pass
    print()

# 7. 检查 purchase_orders audit_logs 样本
print("\n=== 巧游电子 purchase_orders audit_logs 样本 (前5) ===")
cursor.execute("""
    SELECT entity_id, action, after_data
    FROM audit_logs
    WHERE entity_type='purchase_orders' AND account_id=2 AND after_data IS NOT NULL
    ORDER BY entity_id
    LIMIT 5
""")
for r in cursor.fetchall():
    print(f"  entity_id={r[0]}, action={r[1]}")
    try:
        data = json.loads(r[2]) if isinstance(r[2], str) else r[2]
        if isinstance(data, dict):
            for k in ["id", "account_id", "order_no", "supplier_id", "order_type",
                       "total_price_l1", "tax_amount_l1", "payment_method",
                       "purchase_date_l1", "status"]:
                if k in data:
                    print(f"    {k}: {data[k]}")
    except:
        pass
    print()

conn.close()
