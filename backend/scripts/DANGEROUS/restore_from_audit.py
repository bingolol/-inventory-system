"""
从 audit_logs after_data 恢复丢失的业务实体数据
"""
import sqlite3
import json
import os

DB_RESTORED = r"C:\Users\Administrator\Desktop\inventory-system\backend\restored.db"

conn = sqlite3.connect(DB_RESTORED)
cursor = conn.cursor()

# ========== 1. 获取各表的字段信息 ==========
table_fields = {}
cursor.execute("SELECT name FROM sqlite_master WHERE type='table'")
for (tbl,) in cursor.fetchall():
    if tbl.startswith("sqlite_") or tbl == "lost_and_found" or tbl == "audit_logs":
        continue
    cursor.execute(f"PRAGMA table_info({tbl})")
    fields = cursor.fetchall()
    table_fields[tbl] = [f[1] for f in fields]

# ========== 2. 从 audit_logs 提取数据 ==========
# entity_type -> table_name 映射
entity_to_table = {
    "invoices": "invoices",
    "sale_orders": "sale_orders",
    "purchase_orders": "purchase_orders",
    "expenses": "expenses",
    "receipts": "receipts",
    "fixed_assets": "fixed_assets",
    "products": "products",
}

# 获取每个表已有的 id
existing_ids = {}
for tbl in entity_to_table.values():
    if tbl in table_fields:
        cursor.execute(f"SELECT id FROM {tbl}")
        existing_ids[tbl] = set(r[0] for r in cursor.fetchall())
    else:
        existing_ids[tbl] = set()

print("=== 已有数据 ===")
for tbl, ids in existing_ids.items():
    print(f"  {tbl}: {len(ids)} 条已有")

# ========== 3. 提取并插入数据 ==========
total_inserted = 0

for entity_type, table_name in entity_to_table.items():
    if table_name not in table_fields:
        print(f"\n跳过 {entity_type}: 表 {table_name} 不存在")
        continue

    fields = table_fields[table_name]

    # 获取该实体类型的所有 audit_logs，按 entity_id 去重（取第一条 create 记录）
    cursor.execute("""
        SELECT entity_id, after_data, created_at
        FROM audit_logs
        WHERE entity_type=? AND account_id=2 AND after_data IS NOT NULL
              AND length(after_data) > 10
        ORDER BY entity_id, created_at
    """, (entity_type,))

    rows = cursor.fetchall()
    print(f"\n=== {entity_type} -> {table_name} ({len(rows)} 条 audit_logs) ===")

    # 按 entity_id 去重，取第一条
    seen_entities = {}
    for entity_id, after_data, created_at in rows:
        if entity_id not in seen_entities:
            seen_entities[entity_id] = (after_data, created_at)

    print(f"  去重后: {len(seen_entities)} 个不同实体")

    inserted = 0
    skipped = 0
    errors = 0

    for entity_id, (after_data, created_at) in seen_entities.items():
        # 解析 after_data（可能被双重 JSON 编码）
        try:
            data = after_data
            # 如果是字符串，先 json.loads
            if isinstance(data, str):
                data = json.loads(data)
            # 如果还是字符串，再 json.loads
            if isinstance(data, str):
                data = json.loads(data)

            if not isinstance(data, dict):
                print(f"    entity_id={entity_id}: 数据不是 dict: {type(data)}")
                errors += 1
                continue

            # 从 data 中获取 id
            record_id = data.get("id", entity_id)

            # 检查是否已存在
            if record_id in existing_ids.get(table_name, set()):
                skipped += 1
                continue

            # 构造 INSERT 语句
            col_names = []
            col_values = []
            for fname in fields:
                if fname in data:
                    col_names.append(fname)
                    col_values.append(data[fname])
                else:
                    col_names.append(fname)
                    col_values.append(None)

            placeholders = ",".join(["?"] * len(col_names))
            col_str = ",".join(col_names)

            cursor.execute(
                f"INSERT OR IGNORE INTO {table_name} ({col_str}) VALUES ({placeholders})",
                col_values
            )
            if cursor.rowcount > 0:
                inserted += 1
                existing_ids.setdefault(table_name, set()).add(record_id)
                total_inserted += 1
            else:
                skipped += 1

        except Exception as e:
            errors += 1
            if errors <= 2:
                print(f"    entity_id={entity_id}: 解析失败: {e}")
                print(f"    after_data (前200字符): {repr(after_data)[:200]}")

    print(f"  结果: 插入 {inserted}, 跳过 {skipped}, 错误 {errors}")

# ========== 4. 验证恢复结果 ==========
print("\n" + "=" * 60)
print("恢复后各表数据量:")
print("=" * 60)

for tbl in sorted(table_fields.keys()):
    try:
        cursor.execute(f"SELECT COUNT(*) FROM {tbl}")
        count = cursor.fetchone()[0]
        if count > 0:
            # 检查巧游电子的数据
            if "account_id" in table_fields[tbl]:
                cursor.execute(f"SELECT COUNT(*) FROM {tbl} WHERE account_id=2")
                qy_count = cursor.fetchone()[0]
                print(f"  {tbl}: 总 {count}, 巧游电子 {qy_count}")
            elif "ledger_id" in table_fields[tbl]:
                cursor.execute(f"SELECT COUNT(*) FROM {tbl} WHERE ledger_id=2")
                qy_count = cursor.fetchone()[0]
                print(f"  {tbl}: 总 {count}, 巧游电子 {qy_count}")
            else:
                print(f"  {tbl}: {count}")
    except:
        pass

conn.commit()
conn.close()

print(f"\n总插入记录: {total_inserted}")
print(f"恢复数据库: {DB_RESTORED}")
