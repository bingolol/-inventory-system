"""第一步：复制主库文件（不含WAL）到恢复文件"""
import os, shutil

backend_dir = os.path.dirname(os.path.abspath(__file__))
src = os.path.join(backend_dir, "inventory.db")
dst = os.path.join(backend_dir, "inventory.db.recovered")

# 只复制主库文件，不含 WAL/SHM
shutil.copy2(src, dst)
print(f"已复制主库到: {dst}")
print(f"大小: {os.path.getsize(dst)} bytes")

# 验证恢复文件的数据
import sqlite3
conn = sqlite3.connect(dst)
cursor = conn.cursor()
cursor.execute("SELECT ledger_id, COUNT(*) FROM account_moves GROUP BY ledger_id")
for row in cursor.fetchall():
    print(f"  ledger_id={row[0]}: {row[1]} moves")
cursor.execute("SELECT MAX(id) FROM account_moves WHERE ledger_id=2")
max_id = cursor.fetchone()[0]
print(f"  ledger_id=2 max move id: {max_id}")
conn.close()
print("\n恢复文件验证完成，可以执行第二步")
