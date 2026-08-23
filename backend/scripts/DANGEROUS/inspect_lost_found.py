"""检查 lost_and_found 表结构并导入恢复数据到新数据库"""
import sqlite3
import os

SQL_FILE = r"C:\Users\Administrator\Desktop\inventory-system\backend\recovered.sql"
DB_RECOVERED = r"C:\Users\Administrator\Desktop\inventory-system\backend\recovered.db"

# 先删除旧的 recovered.db
if os.path.exists(DB_RECOVERED):
    os.remove(DB_RECOVERED)
# 删除 WAL/SHM
for ext in ["-wal", "-shm"]:
    f = DB_RECOVERED + ext
    if os.path.exists(f):
        os.remove(f)

print("导入 recovered.sql 到 recovered.db...")
conn = sqlite3.connect(DB_RECOVERED)
cursor = conn.cursor()

# 读取 SQL 文件并执行
with open(SQL_FILE, "r", encoding="utf-8", errors="replace") as f:
    sql_content = f.read()

# 执行整个 SQL 脚本
try:
    conn.executescript(sql_content)
    conn.commit()
    print("导入完成")
except Exception as e:
    print(f"导入出错: {e}")
    # 尝试逐条执行
    print("尝试逐条执行...")
    success = 0
    fail = 0
    for line in sql_content.split("\n"):
        line = line.strip()
        if line and not line.startswith("--") and not line.startswith("PRAGMA") and line != "BEGIN;" and line != "COMMIT;":
            try:
                cursor.execute(line)
                success += 1
            except:
                fail += 1
    conn.commit()
    print(f"成功 {success}, 失败 {fail}")

# 检查 lost_and_found 表结构
print("\n=== lost_and_found 表结构 ===")
cursor.execute("SELECT sql FROM sqlite_master WHERE name='lost_and_found'")
result = cursor.fetchone()
if result:
    print(result[0])

# 检查 lost_and_found 数据量
cursor.execute("SELECT COUNT(*) FROM lost_and_found")
count = cursor.fetchone()[0]
print(f"\nlost_and_found 行数: {count}")

# 检查 lost_and_found 表的字段数
cursor.execute("PRAGMA table_info(lost_and_found)")
cols = cursor.fetchall()
print(f"字段数: {len(cols)}")
for c in cols:
    print(f"  {c}")

# 检查 lost_and_found 数据样本
print("\n=== lost_and_found 数据样本 (前 5 行) ===")
cursor.execute("SELECT * FROM lost_and_found LIMIT 5")
for row in cursor.fetchall():
    print(f"  {row}")

# 按 nfield 分组统计
print("\n=== 按 nfield 分组 ===")
cursor.execute("SELECT nfield, COUNT(*) FROM lost_and_found GROUP BY nfield ORDER BY nfield")
for row in cursor.fetchall():
    print(f"  nfield={row[0]}: {row[1]} 行")

# 按 rootpgno 分组统计
print("\n=== 按 rootpgno 分组 (前 20) ===")
cursor.execute("SELECT rootpgno, COUNT(*) FROM lost_and_found GROUP BY rootpgno ORDER BY COUNT(*) DESC LIMIT 20")
for row in cursor.fetchall():
    print(f"  rootpgno={row[0]}: {row[1]} 行")

conn.close()
print(f"\n恢复数据库: {DB_RECOVERED}")
