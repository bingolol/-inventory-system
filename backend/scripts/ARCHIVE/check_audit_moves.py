"""检查 audit_logs 中是否保存了 account_moves 和 account_move_lines 的原始数据"""
import sqlite3
import json

DB = r"C:\Users\Administrator\Desktop\inventory-system\backend\restored.db"

conn = sqlite3.connect(DB)
cursor = conn.cursor()

# 1. audit_logs 表结构
print("=== audit_logs 表结构 ===")
cursor.execute("PRAGMA table_info(audit_logs)")
cols = cursor.fetchall()
for c in cols:
    print(f"  {c}")

# 2. audit_logs 中 entity_type 分布
print("\n=== audit_logs entity_type 分布 ===")
cursor.execute("""
    SELECT entity_type, action, COUNT(*)
    FROM audit_logs
    GROUP BY entity_type, action
    ORDER BY COUNT(*) DESC
""")
for r in cursor.fetchall():
    print(f"  {r}")

# 3. 检查是否有 account_moves 相关的 audit_logs
print("\n=== account_moves 相关 audit_logs ===")
cursor.execute("""
    SELECT entity_type, action, COUNT(*)
    FROM audit_logs
    WHERE entity_type IN ('account_moves', 'account_move', 'journal_entry', 'journal_entries', 'move', 'moves')
       OR entity_type LIKE '%move%' OR entity_type LIKE '%journal%' OR entity_type LIKE '%voucher%'
    GROUP BY entity_type, action
""")
for r in cursor.fetchall():
    print(f"  {r}")

# 4. 检查巧游电子 (account_id=2) 的 audit_logs entity_type 分布
print("\n=== 巧游电子 (account_id=2) audit_logs entity_type 分布 ===")
cursor.execute("""
    SELECT entity_type, action, COUNT(*)
    FROM audit_logs
    WHERE account_id=2
    GROUP BY entity_type, action
    ORDER BY COUNT(*) DESC
""")
for r in cursor.fetchall():
    print(f"  {r}")

# 5. 取一条 account_moves 相关的 audit_log 看看 after_data 是否包含完整凭证数据
print("\n=== 取一条 audit_log 看 after_data 结构 (巧游电子) ===")
cursor.execute("""
    SELECT id, entity_type, entity_id, action, after_data
    FROM audit_logs
    WHERE account_id=2 AND entity_type IN ('invoices', 'sale_orders', 'expenses', 'receipts')
    ORDER BY id
    LIMIT 5
""")
for r in cursor.fetchall():
    print(f"  id={r[0]}, entity={r[1]}:{r[2]}, action={r[3]}")
    if r[4]:
        try:
            data = r[4]
            if isinstance(data, str):
                data = json.loads(data)
            if isinstance(data, str):
                data = json.loads(data)
            print(f"    after_data keys: {list(data.keys()) if isinstance(data, dict) else type(data)}")
        except Exception as e:
            print(f"    parse error: {e}, raw[:200]={str(r[4])[:200]}")
    else:
        print(f"    after_data: None")

conn.close()
