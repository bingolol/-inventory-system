"""检查备份文件是否包含巧游电子的完整数据"""
import sys, os, sqlite3, shutil

backend_dir = os.path.dirname(os.path.abspath(__file__))
bak_path = os.path.join(backend_dir, "inventory.db.bak.surcharge")
tmp_path = os.path.join(backend_dir, "inventory.db.bak.check")

# 复制备份到临时文件检查
shutil.copy2(bak_path, tmp_path)

conn = sqlite3.connect(tmp_path)
cursor = conn.cursor()

print("=== 备份文件 inventory.db.bak.surcharge (7-12 16:57) ===\n")

# 各表数据量
tables = ['accounts', 'ledger_accounts', 'account_moves', 'account_move_lines',
          'invoices', 'sale_orders', 'purchase_orders', 'expenses',
          'fixed_assets', 'vat_declarations', 'surcharge_declarations',
          'receipts', 'payments', 'stock_moves', 'products']
for table in tables:
    try:
        cursor.execute(f"SELECT COUNT(*) FROM {table}")
        count = cursor.fetchone()[0]
        print(f"  {table}: {count}")
    except Exception as e:
        print(f"  {table}: 失败 ({str(e)[:50]})")

# 检查 account_moves 是否有巧游电子的数据
print("\n=== 备份中 account_moves 的 ledger_id 分布 ===")
cursor.execute("SELECT ledger_id, COUNT(*) FROM account_moves GROUP BY ledger_id")
for lid, cnt in cursor.fetchall():
    print(f"  ledger_id={lid}: {cnt} moves")

# 检查最大的 move id
print("\n=== 备份中 account_moves 最大 id ===")
cursor.execute("SELECT MAX(id), MIN(id), COUNT(*) FROM account_moves")
result = cursor.fetchone()
print(f"  max_id={result[0]}, min_id={result[1]}, total={result[2]}")

# 检查 vat_declarations
print("\n=== 备份中 vat_declarations ===")
cursor.execute("SELECT id, period, vat_payable_l1 FROM vat_declarations ORDER BY id")
for row in cursor.fetchall():
    print(f"  id={row[0]}, period={row[1]}, vat_payable_l1={row[2]}")

# 检查 surcharge_declarations
print("\n=== 备份中 surcharge_declarations ===")
cursor.execute("SELECT id, period, total, status FROM surcharge_declarations ORDER BY id")
for row in cursor.fetchall():
    print(f"  id={row[0]}, period={row[1]}, total={row[2]}, status={row[3]}")

# 检查 invoices
print("\n=== 备份中 invoices ===")
cursor.execute("SELECT id, account_id, invoice_no, direction, tax_amount_l1 FROM invoices ORDER BY id")
for row in cursor.fetchall():
    print(f"  id={row[0]}, account_id={row[1]}, no={row[2]}, dir={row[3]}, tax={row[4]}")

conn.close()
os.remove(tmp_path)
print("\n临时文件已删除")
