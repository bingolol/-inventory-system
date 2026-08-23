"""检查所有可能的备份文件"""
import os, sqlite3

backend_dir = os.path.dirname(os.path.abspath(__file__))

# 所有可能的备份文件
backup_files = [
    "inventory.db.bak.before_recover",
    "inventory.db.bak.surcharge",
    "inventory.db.bak.as03v4",
    "inventory.db.recovered",
]

for fname in backup_files:
    path = os.path.join(backend_dir, fname)
    if not os.path.exists(path):
        print(f"\n{fname}: 不存在")
        continue

    size = os.path.getsize(path)
    import time
    mtime = os.path.getmtime(path)
    print(f"\n{fname}: {size} bytes ({size/1024/1024:.2f} MB), 修改时间: {time.ctime(mtime)}")

    try:
        conn = sqlite3.connect(path)
        cursor = conn.cursor()
        cursor.execute("SELECT ledger_id, COUNT(*) FROM account_moves GROUP BY ledger_id")
        rows = cursor.fetchall()
        for row in rows:
            print(f"  ledger_id={row[0]}: {row[1]} moves")

        cursor.execute("SELECT MAX(id) FROM account_moves WHERE ledger_id=2")
        max_id = cursor.fetchone()[0]
        print(f"  ledger_id=2 max_id: {max_id}")

        # 检查 6 月数据
        cursor.execute("SELECT COUNT(*) FROM account_moves WHERE ledger_id=2 AND date_l1 >= '2026-06-01'")
        june_count = cursor.fetchone()[0]
        print(f"  ledger_id=2 6月数据: {june_count} moves")

        conn.close()
    except Exception as e:
        print(f"  查询失败: {e}")

# 也检查 WAL 文件内容
wal_path = os.path.join(backend_dir, "inventory.db-wal")
if os.path.exists(wal_path):
    size = os.path.getsize(wal_path)
    import time
    mtime = os.path.getmtime(wal_path)
    print(f"\ninventory.db-wal: {size} bytes ({size/1024/1024:.2f} MB), 修改时间: {time.ctime(mtime)}")
else:
    print("\ninventory.db-wal: 不存在")
