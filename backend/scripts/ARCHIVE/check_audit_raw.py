"""直接检查 audit_logs 的 after_data 原始内容"""
import sqlite3

DB_RESTORED = r"C:\Users\Administrator\Desktop\inventory-system\backend\restored.db"

conn = sqlite3.connect(DB_RESTORED)
cursor = conn.cursor()

# 直接检查前几条记录的完整内容
print("=== 巧游电子 invoices audit_logs 完整记录 (前3条) ===")
cursor.execute("""
    SELECT id, account_id, operator, action, entity_type, entity_id,
           before_data, after_data, changed_fields, created_at
    FROM audit_logs
    WHERE entity_type='invoices' AND account_id=2
    ORDER BY entity_id
    LIMIT 3
""")
for r in cursor.fetchall():
    print(f"\n  audit_log id={r[0]}")
    print(f"  account_id={r[1]}, operator={r[2]}, action={r[3]}")
    print(f"  entity_type={r[4]}, entity_id={r[5]}")
    print(f"  before_data type={type(r[6]).__name__}, value={repr(r[6])[:200] if r[6] else r[6]}")
    print(f"  after_data type={type(r[7]).__name__}, value={repr(r[7])[:200] if r[7] else r[7]}")
    print(f"  changed_fields type={type(r[8]).__name__}, value={repr(r[8])[:200] if r[8] else r[8]}")
    print(f"  created_at={r[9]}")

# 检查 after_data 不为空的情况
print("\n\n=== 检查 after_data 非空记录 ===")
cursor.execute("""
    SELECT entity_type, COUNT(*)
    FROM audit_logs
    WHERE account_id=2 AND after_data IS NOT NULL AND after_data != '' AND length(after_data) > 2
    GROUP BY entity_type
""")
results = cursor.fetchall()
if results:
    for r in results:
        print(f"  {r[0]}: {r[1]} 条有 after_data")
else:
    print("  没有记录的 after_data 有实质内容")

# 检查 changed_fields 非空的情况
print("\n=== 检查 changed_fields 非空记录 ===")
cursor.execute("""
    SELECT entity_type, COUNT(*)
    FROM audit_logs
    WHERE account_id=2 AND changed_fields IS NOT NULL AND changed_fields != '' AND length(changed_fields) > 2
    GROUP BY entity_type
""")
results = cursor.fetchall()
if results:
    for r in results:
        print(f"  {r[0]}: {r[1]} 条有 changed_fields")
else:
    print("  没有记录的 changed_fields 有实质内容")

# 检查 before_data 非空的情况
print("\n=== 检查 before_data 非空记录 ===")
cursor.execute("""
    SELECT entity_type, COUNT(*)
    FROM audit_logs
    WHERE account_id=2 AND before_data IS NOT NULL AND before_data != '' AND length(before_data) > 2
    GROUP BY entity_type
""")
results = cursor.fetchall()
if results:
    for r in results:
        print(f"  {r[0]}: {r[1]} 条有 before_data")
else:
    print("  没有记录的 before_data 有实质内容")

# 检查 after_data 的长度分布
print("\n=== after_data 长度分布 (account_id=2) ===")
cursor.execute("""
    SELECT entity_type, length(after_data), COUNT(*)
    FROM audit_logs
    WHERE account_id=2
    GROUP BY entity_type, length(after_data)
    ORDER BY entity_type, length(after_data)
""")
for r in cursor.fetchall():
    print(f"  {r[0]}: length={r[1]}, count={r[2]}")

conn.close()
