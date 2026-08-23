"""将 lost_and_found 数据映射回原始表"""
import sqlite3
import os
import re

DB_CURRENT = r"C:\Users\Administrator\Desktop\inventory-system\backend\inventory.db"
DB_RECOVERED = r"C:\Users\Administrator\Desktop\inventory-system\backend\recovered.db"

# 1. 从当前数据库获取所有表的 schema
print("=== 获取原始表 schema ===")
uri = f"file:{DB_CURRENT}?immutable=1"
conn_src = sqlite3.connect(uri, uri=True)
cursor_src = conn_src.cursor()

cursor_src.execute("SELECT name, sql FROM sqlite_master WHERE type='table' ORDER BY name")
tables_info = cursor_src.fetchall()

# 计算每个表的字段数和字段名
table_fields = {}
for tbl_name, tbl_sql in tables_info:
    if not tbl_sql or tbl_name.startswith("sqlite_"):
        continue
    cursor_src.execute(f"PRAGMA table_info({tbl_name})")
    fields = cursor_src.fetchall()
    # 字段: (cid, name, type, notnull, dflt_value, pk)
    field_names = [f[1] for f in fields]
    field_count = len(fields)
    table_fields[tbl_name] = {
        "fields": field_names,
        "count": field_count,
        "pk_fields": [f[1] for f in fields if f[5] > 0],  # pk columns
        "pk_indices": [f[0] for f in fields if f[5] > 0],
    }

conn_src.close()

# 按字段数分组
by_count = {}
for tbl, info in table_fields.items():
    cnt = info["count"]
    if cnt not in by_count:
        by_count[cnt] = []
    by_count[cnt].append(tbl)

print("\n各表字段数:")
for cnt in sorted(by_count.keys()):
    tbls = by_count[cnt]
    print(f"  {cnt} 字段: {tbls}")

# 2. 从 recovered.db 读取 lost_and_found
print("\n=== 映射 lost_and_found 数据 ===")
conn_rec = sqlite3.connect(DB_RECOVERED)
cursor_rec = conn_rec.cursor()

# lost_and_found 结构: rootpgno, pgno, nfield, id, c0, c1, ..., c18
# nfield 表示原表字段数（不含 rowid/id）
# 但实际上，看数据 nfield=19 对应 account_moves 的 19 个字段（含 id）
# id 列是 rowid

# 获取 lost_and_found 的列
cursor_rec.execute("PRAGMA table_info(lost_and_found)")
lf_cols = cursor_rec.fetchall()
lf_col_names = [c[1] for c in lf_cols]
# rootpgno, pgno, nfield, id, c0, c1, ..., c18
# c0 对应第一个字段, c1 对应第二个, ...
max_c = len(lf_cols) - 4  # 减去 rootpgno, pgno, nfield, id
print(f"lost_and_found 最大 c 字段: c{max_c-1}")

# 按 nfield 分组
cursor_rec.execute("SELECT DISTINCT nfield FROM lost_and_found ORDER BY nfield")
nfields = [r[0] for r in cursor_rec.fetchall()]
print(f"nfield 值: {nfields}")

# 对每个 nfield，找到匹配的表
# nfield 对应原表字段数（含 id 但 id 是 rowid）
# 实际上 c0-cN 对应所有字段（包括 id，但 id 在 lost_and_found.id 中重复）
# 所以 nfield = 表字段数

# 但需要注意：如果表有 INTEGER PRIMARY KEY，SQLite 会把它当作 rowid alias
# 此时 c0 对应该字段，值可能等于 id

# 映射策略：
# 1. nfield 匹配表字段数
# 2. 如果多个表匹配，用数据内容区分

# 手动建立映射关系（基于字段数和数据特征）
# account_moves: 19 字段
# account_move_lines: 14 字段（但 nfield=14 有 359 行）
# 让我检查

# 先看 nfield=19 的数据（应该是 account_moves）
print("\n=== nfield=19 样本 ===")
cursor_rec.execute("SELECT id, c0, c1, c2, c3, c4, c5 FROM lost_and_found WHERE nfield=19 LIMIT 10")
for r in cursor_rec.fetchall():
    print(f"  id={r[0]}, c0={r[1]}, c1={r[2]}, c2={r[3]}, c3={r[4]}, c4={r[5]}, c5={r[6]}")

# nfield=14 的数据
print("\n=== nfield=14 样本 ===")
cursor_rec.execute("SELECT id, c0, c1, c2, c3, c4, c5, c6, c7, c8, c9, c10, c11, c12, c13 FROM lost_and_found WHERE nfield=14 LIMIT 5")
for r in cursor_rec.fetchall():
    print(f"  {r}")

# nfield=15 的数据
print("\n=== nfield=15 样本 ===")
cursor_rec.execute("SELECT id, c0, c1, c2, c3, c4, c5 FROM lost_and_found WHERE nfield=15 LIMIT 5")
for r in cursor_rec.fetchall():
    print(f"  {r}")

# nfield=2 的数据
print("\n=== nfield=2 样本 ===")
cursor_rec.execute("SELECT id, c0, c1 FROM lost_and_found WHERE nfield=2 LIMIT 10")
for r in cursor_rec.fetchall():
    print(f"  id={r[0]}, c0={r[1]}, c1={r[2]}")

# nfield=3 的数据
print("\n=== nfield=3 样本 ===")
cursor_rec.execute("SELECT id, c0, c1, c2 FROM lost_and_found WHERE nfield=3 LIMIT 10")
for r in cursor_rec.fetchall():
    print(f"  id={r[0]}, c0={r[1]}, c1={r[2]}, c2={r[3]}")

conn_rec.close()
