"""
完整的数据库恢复脚本：
1. 复制当前数据库为 restored.db
2. 从 lost_and_found 智能映射到原始表
3. 插入数据（去重）
"""
import sqlite3
import os
import shutil
from collections import defaultdict

DB_CURRENT = r"C:\Users\Administrator\Desktop\inventory-system\backend\inventory.db"
DB_RECOVERED = r"C:\Users\Administrator\Desktop\inventory-system\backend\recovered.db"
DB_RESTORED = r"C:\Users\Administrator\Desktop\inventory-system\backend\restored.db"

# ========== 1. 复制当前数据库为 restored.db ==========
print("=" * 60)
print("步骤 1: 复制当前数据库为 restored.db")
print("=" * 60)

if os.path.exists(DB_RESTORED):
    os.remove(DB_RESTORED)
for ext in ["-wal", "-shm"]:
    f = DB_RESTORED + ext
    if os.path.exists(f):
        os.remove(f)

shutil.copy2(DB_CURRENT, DB_RESTORED)
print(f"已复制 {DB_CURRENT} → {DB_RESTORED}")

# ========== 2. 读取 lost_and_found 数据 ==========
print("\n" + "=" * 60)
print("步骤 2: 读取 lost_and_found 数据并智能分类")
print("=" * 60)

conn_rec = sqlite3.connect(DB_RECOVERED)
cursor_rec = conn_rec.cursor()

cursor_rec.execute("SELECT * FROM lost_and_found")
all_rows = cursor_rec.fetchall()

# 分类结果: {table_name: [rows]}
classified = defaultdict(list)

for row in all_rows:
    # row 结构: (rootpgno, pgno, nfield, id, c0, c1, ..., c18)
    rootpgno, pgno, nfield, rowid = row[0], row[1], row[2], row[3]
    c_values = list(row[4:])  # c0, c1, ..., c18

    # 根据 nfield 和数据内容分类
    if nfield == 19:
        # account_moves vs opening_balances
        # account_moves: c3=name (VARCHAR), c4=move_type (VARCHAR)
        # opening_balances: c3=cash_balance_l1 (NUMERIC)
        c3 = c_values[3]
        if isinstance(c3, str):
            # account_moves
            table = "account_moves"
        else:
            # opening_balances (c3 是数字)
            table = "opening_balances"
        classified[table].append((rowid, c_values))

    elif nfield == 15:
        # personal_advances vs purchase_orders vs sale_orders
        # personal_advances: c2=advance_no (VARCHAR), c3=advancer_name (VARCHAR)
        # sale_orders/purchase_orders: c2=order_no (VARCHAR), c3=customer_id/supplier_id (INTEGER)
        c2 = c_values[2]
        c3 = c_values[3]
        if isinstance(c3, str):
            # personal_advances (c3 是人名)
            table = "personal_advances"
        elif isinstance(c3, int):
            # sale_orders 或 purchase_orders
            # sale_orders: c4=order_type (如 'retail'), c5=total_price
            # purchase_orders: c4=order_type, c5=total_price
            # 看 c2 的前缀: sale_orders 通常以 XS 开头, purchase_orders 以 CG 开头
            if isinstance(c2, str) and c2.startswith("XS"):
                table = "sale_orders"
            elif isinstance(c2, str) and c2.startswith("CG"):
                table = "purchase_orders"
            else:
                # 无法区分，默认 sale_orders
                table = "sale_orders"
        else:
            table = "unknown_15"
        classified[table].append((rowid, c_values))

    elif nfield == 14:
        # account_move_lines, bank_transactions, expenses, fixed_assets, reconciliation_items
        c1 = c_values[1]  # move_id 或 account_id
        c2 = c_values[2]  # ledger_account_id 或 bank_account_id 或 category 或 asset_code 或 item_type
        c3 = c_values[3]  # debit 或 transaction_type 或 functional_category 或 name 或 source_ids

        if isinstance(c3, str):
            # c3 是字符串
            if c3 in ("inflow", "outflow"):
                # bank_transactions
                table = "bank_transactions"
            elif isinstance(c2, str):
                # c2 也是字符串
                if c2.startswith("FA-") or c2.startswith("固定资产"):
                    # fixed_assets
                    table = "fixed_assets"
                elif c3.startswith("[") or c3.startswith("{"):
                    # reconciliation_items (JSON)
                    table = "reconciliation_items"
                else:
                    # expenses (c2=category, c3=functional_category)
                    table = "expenses"
            else:
                # c2 是数字但 c3 是字符串 - 可能是 expenses
                table = "expenses"
        else:
            # c3 是数字 → account_move_lines (c3=debit)
            table = "account_move_lines"
        classified[table].append((rowid, c_values))

    elif nfield == 2:
        # 不对应任何表，可能是索引数据，跳过
        pass
    elif nfield == 3:
        # 不对应任何表，可能是索引数据，跳过
        pass
    else:
        classified[f"unknown_{nfield}"].append((rowid, c_values))

print("\n分类结果:")
for table, rows in sorted(classified.items()):
    print(f"  {table}: {len(rows)} 行")

# ========== 3. 获取表的字段信息 ==========
print("\n" + "=" * 60)
print("步骤 3: 获取表字段信息")
print("=" * 60)

uri = f"file:{DB_CURRENT}?immutable=1"
conn_src = sqlite3.connect(uri, uri=True)
cursor_src = conn_src.cursor()

table_fields = {}
cursor_src.execute("SELECT name FROM sqlite_master WHERE type='table'")
for (tbl,) in cursor_src.fetchall():
    if tbl.startswith("sqlite_") or tbl == "lost_and_found":
        continue
    cursor_src.execute(f"PRAGMA table_info({tbl})")
    fields = cursor_src.fetchall()
    table_fields[tbl] = [f[1] for f in fields]  # 字段名列表

conn_src.close()

# ========== 4. 插入数据到 restored.db ==========
print("\n" + "=" * 60)
print("步骤 4: 插入恢复的数据到 restored.db")
print("=" * 60)

conn_res = sqlite3.connect(DB_RESTORED)
conn_res.execute("PRAGMA journal_mode=WAL")
cursor_res = conn_res.cursor()

# 获取每个表已有的最大 id（用于去重）
existing_max_ids = {}
for table in classified.keys():
    if table not in table_fields:
        continue
    try:
        cursor_res.execute(f"SELECT MAX(id) FROM {table}")
        max_id = cursor_res.fetchone()[0]
        existing_max_ids[table] = max_id or 0
    except:
        existing_max_ids[table] = 0

print("\n已有最大 id:")
for tbl, mid in existing_max_ids.items():
    print(f"  {tbl}: max_id={mid}")

# 获取每个表已有的 id 集合（用于精确去重）
existing_ids = {}
for table in classified.keys():
    if table not in table_fields:
        continue
    try:
        cursor_res.execute(f"SELECT id FROM {table}")
        existing_ids[table] = set(r[0] for r in cursor_res.fetchall())
    except:
        existing_ids[table] = set()

# 插入数据
insert_stats = {}
for table, rows in classified.items():
    if table not in table_fields:
        print(f"\n跳过未知表: {table} ({len(rows)} 行)")
        continue

    fields = table_fields[table]
    # c0 对应 fields[0] (id), c1 对应 fields[1], ...
    # 但 id 在 lost_and_found.id 中，c0 通常是 None（因为 id 是 rowid alias）

    inserted = 0
    skipped = 0
    errors = 0

    for rowid, c_values in rows:
        # 用 lost_and_found.id 作为 id
        # c_values[0] 通常是 None（id 是 rowid alias）
        # c_values[1:] 对应 fields[1:]

        # 检查是否已存在
        if rowid in existing_ids.get(table, set()):
            skipped += 1
            continue

        # 构造 INSERT 语句
        # id 用 lost_and_found.id，其余字段用 c_values[1:]
        col_names = ["id"] + fields[1:]
        col_values = [rowid] + c_values[1:len(fields)]

        # 确保值的数量与字段数一致
        if len(col_values) != len(col_names):
            # 补齐或截断
            if len(col_values) < len(col_names):
                col_values += [None] * (len(col_names) - len(col_values))
            else:
                col_values = col_values[:len(col_names)]

        placeholders = ",".join(["?"] * len(col_names))
        col_str = ",".join(col_names)

        try:
            cursor_res.execute(
                f"INSERT OR IGNORE INTO {table} ({col_str}) VALUES ({placeholders})",
                col_values
            )
            if cursor_res.rowcount > 0:
                inserted += 1
                existing_ids.setdefault(table, set()).add(rowid)
            else:
                skipped += 1
        except Exception as e:
            errors += 1
            if errors <= 3:
                print(f"  {table} id={rowid} 插入失败: {e}")
                print(f"    值: {col_values[:5]}...")

    insert_stats[table] = {"inserted": inserted, "skipped": skipped, "errors": errors}
    print(f"\n{table}: 插入 {inserted}, 跳过 {skipped}, 错误 {errors}")

conn_res.commit()

# ========== 5. 验证恢复结果 ==========
print("\n" + "=" * 60)
print("步骤 5: 验证恢复结果")
print("=" * 60)

print("\nrestored.db 各表数据量:")
for table in sorted(table_fields.keys()):
    try:
        cursor_res.execute(f"SELECT COUNT(*) FROM {table}")
        count = cursor_res.fetchone()[0]
        if count > 0:
            print(f"  {table}: {count}")
    except:
        pass

# 检查巧游电子 (account_id=2) 的关键数据
print("\n巧游电子 (account_id=2 / ledger_id=2) 数据:")

# account_moves
try:
    cursor_res.execute("SELECT COUNT(*) FROM account_moves WHERE ledger_id=2")
    count = cursor_res.fetchone()[0]
    print(f"  account_moves (ledger_id=2): {count}")
except Exception as e:
    print(f"  account_moves 查询失败: {e}")

# 检查 account_moves 的 id 范围
try:
    cursor_res.execute("SELECT MIN(id), MAX(id) FROM account_moves WHERE ledger_id=2")
    result = cursor_res.fetchone()
    print(f"  account_moves id 范围: {result[0]} - {result[1]}")
except:
    pass

# 检查最新 10 个 move
print("\n最新 10 个巧游电子 move:")
try:
    cursor_res.execute("""
        SELECT id, name, move_type, date_l1, source_model, amount_total_l2
        FROM account_moves WHERE ledger_id=2
        ORDER BY id DESC LIMIT 10
    """)
    for r in cursor_res.fetchall():
        print(f"  {r}")
except Exception as e:
    print(f"  查询失败: {e}")

# account_move_lines
try:
    cursor_res.execute("""
        SELECT COUNT(*) FROM account_move_lines aml
        JOIN account_moves am ON aml.move_id = am.id
        WHERE am.ledger_id = 2
    """)
    count = cursor_res.fetchone()[0]
    print(f"\n  account_move_lines (巧游电子): {count}")
except Exception as e:
    print(f"  account_move_lines 查询失败: {e}")

# sale_orders
try:
    cursor_res.execute("SELECT COUNT(*) FROM sale_orders WHERE account_id=2")
    count = cursor_res.fetchone()[0]
    print(f"  sale_orders (account_id=2): {count}")
except:
    pass

conn_res.close()
conn_rec.close()

print(f"\n恢复数据库: {DB_RESTORED}")
print("\n恢复完成！")
