"""检查 audit_logs 恢复的业务数据，并评估完整性"""
import sqlite3
import json

DB_RESTORED = r"C:\Users\Administrator\Desktop\inventory-system\backend\restored.db"

conn = sqlite3.connect(DB_RESTORED)
cursor = conn.cursor()

# 1. 检查 audit_logs 结构
print("=== audit_logs 表结构 ===")
cursor.execute("PRAGMA table_info(audit_logs)")
cols = cursor.fetchall()
for c in cols:
    print(f"  {c}")

# 2. 检查 audit_logs 中的 entity_type 分布
print("\n=== audit_logs entity_type 分布 ===")
cursor.execute("SELECT entity_type, COUNT(*) FROM audit_logs GROUP BY entity_type ORDER BY COUNT(*) DESC")
for r in cursor.fetchall():
    print(f"  {r[0]}: {r[1]}")

# 3. 检查 account_id=2 (巧游电子) 的 audit_logs
print("\n=== 巧游电子 (account_id=2) audit_logs ===")
cursor.execute("SELECT entity_type, COUNT(*) FROM audit_logs WHERE account_id=2 GROUP BY entity_type ORDER BY COUNT(*) DESC")
for r in cursor.fetchall():
    print(f"  {r[0]}: {r[1]}")

# 4. 检查 account_moves 相关的 audit_logs（可能包含丢失的凭证数据）
print("\n=== account_moves audit_logs 样本 ===")
cursor.execute("""
    SELECT id, entity_type, entity_id, action, changed_fields, created_at
    FROM audit_logs
    WHERE entity_type='account_move' AND account_id=2
    ORDER BY entity_id
    LIMIT 20
""")
for r in cursor.fetchall():
    print(f"  id={r[0]}, entity_id={r[2]}, action={r[3]}, time={r[5]}")
    if r[4]:
        try:
            fields = json.loads(r[4]) if isinstance(r[4], str) else r[4]
            if isinstance(fields, dict):
                # 只打印关键字段
                keys = list(fields.keys())[:5]
                print(f"    fields: {keys}")
        except:
            print(f"    changed_fields: {str(r[4])[:100]}")

# 5. 检查 before_data 和 after_data
print("\n=== account_move audit_logs after_data 样本 ===")
cursor.execute("""
    SELECT entity_id, action, after_data
    FROM audit_logs
    WHERE entity_type='account_move' AND account_id=2 AND after_data IS NOT NULL
    ORDER BY entity_id
    LIMIT 5
""")
for r in cursor.fetchall():
    print(f"  entity_id={r[0]}, action={r[1]}")
    try:
        data = json.loads(r[2]) if isinstance(r[2], str) else r[2]
        if isinstance(data, dict):
            print(f"    name={data.get('name')}, move_type={data.get('move_type')}, date={data.get('date_l1')}")
    except:
        print(f"    after_data: {str(r[2])[:200]}")

# 6. 统计巧游电子的 audit_logs 中有多少个不同的 account_move
print("\n=== 巧游电子 account_move audit_logs 统计 ===")
cursor.execute("""
    SELECT COUNT(DISTINCT entity_id)
    FROM audit_logs
    WHERE entity_type='account_move' AND account_id=2
""")
count = cursor.fetchone()[0]
print(f"  不同 account_move 数量: {count}")

cursor.execute("""
    SELECT MIN(entity_id), MAX(entity_id)
    FROM audit_logs
    WHERE entity_type='account_move' AND account_id=2
""")
result = cursor.fetchone()
print(f"  entity_id 范围: {result[0]} - {result[1]}")

# 7. 检查其他关键实体的 audit_logs
print("\n=== 其他实体的 audit_logs 统计 (account_id=2) ===")
for et in ["invoice", "sale_order", "purchase_order", "expense", "receipt", "payment",
           "bank_transaction", "personal_advance", "stock_move", "fixed_asset"]:
    cursor.execute(f"""
        SELECT COUNT(DISTINCT entity_id)
        FROM audit_logs
        WHERE entity_type=? AND account_id=2
    """, (et,))
    count = cursor.fetchone()[0]
    if count > 0:
        print(f"  {et}: {count} 个不同实体")

# 8. 检查 after_data 中是否包含完整的 move 数据
print("\n=== 从 audit_logs after_data 提取 account_move 数据 ===")
cursor.execute("""
    SELECT entity_id, after_data
    FROM audit_logs
    WHERE entity_type='account_move' AND account_id=2 AND after_data IS NOT NULL
    ORDER BY entity_id
""")
moves_from_audit = []
for r in cursor.fetchall():
    try:
        data = json.loads(r[1]) if isinstance(r[1], str) else r[1]
        if isinstance(data, dict) and "name" in data:
            moves_from_audit.append({
                "id": r[0],
                "name": data.get("name"),
                "move_type": data.get("move_type"),
                "date_l1": data.get("date_l1"),
                "source_model": data.get("source_model"),
                "amount_total_l2": data.get("amount_total_l2"),
            })
    except:
        pass

print(f"  从 audit_logs 提取的 account_move 数量: {len(moves_from_audit)}")
if moves_from_audit:
    print(f"  前 10 个:")
    for m in moves_from_audit[:10]:
        print(f"    {m}")
    print(f"  后 5 个:")
    for m in moves_from_audit[-5:]:
        print(f"    {m}")

conn.close()
