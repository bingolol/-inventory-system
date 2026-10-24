"""尝试通过删除 WAL 恢复数据"""
import os, shutil, sqlite3

backend_dir = os.path.dirname(os.path.abspath(__file__))
db_path = os.path.join(backend_dir, "inventory.db")
wal_path = os.path.join(backend_dir, "inventory.db-wal")
shm_path = os.path.join(backend_dir, "inventory.db-shm")

# 创建恢复用副本
recover_dir = os.path.join(backend_dir, "recover_attempt")
os.makedirs(recover_dir, exist_ok=True)

# 复制主数据库文件（不复制 WAL 和 SHM）
shutil.copy2(db_path, os.path.join(recover_dir, "inventory.db"))

print("=== 尝试恢复：只读主数据库文件（不含 WAL）===")
print(f"主数据库文件大小: {os.path.getsize(os.path.join(recover_dir, 'inventory.db'))} bytes")

conn = sqlite3.connect(os.path.join(recover_dir, "inventory.db"))
cursor = conn.cursor()

# 各表数据量
tables = ['accounts', 'account_moves', 'account_move_lines', 'invoices',
          'sale_orders', 'purchase_orders', 'expenses', 'fixed_assets',
          'vat_declarations', 'surcharge_declarations', 'receipts', 'payments',
          'stock_moves', 'products']
for table in tables:
    try:
        cursor.execute(f"SELECT COUNT(*) FROM {table}")
        count = cursor.fetchone()[0]
        print(f"  {table}: {count}")
    except Exception as e:
        print(f"  {table}: 失败 ({str(e)[:50]})")

# 检查 account_moves
print("\n=== account_moves 详情 ===")
cursor.execute("SELECT id, name, ledger_id, date_l1 FROM account_moves ORDER BY id LIMIT 20")
for row in cursor.fetchall():
    print(f"  id={row[0]}, name={row[1]}, ledger_id={row[2]}, date={row[3]}")

# 检查 ledger_id 分布
print("\n=== account_moves ledger_id 分布 ===")
cursor.execute("SELECT ledger_id, COUNT(*) FROM account_moves GROUP BY ledger_id")
for row in cursor.fetchall():
    print(f"  ledger_id={row[0]}: {row[1]} moves")

conn.close()

# 清理
shutil.rmtree(recover_dir)
print("\n恢复尝试目录已清理")
