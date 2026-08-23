"""验证主数据库文件中是否有 6-17 的业务数据"""
import os, shutil, sqlite3

backend_dir = os.path.dirname(os.path.abspath(__file__))
db_path = os.path.join(backend_dir, "inventory.db")

# 复制到临时位置检查
tmp_path = os.path.join(backend_dir, "verify_check.db")
shutil.copy2(db_path, tmp_path)

conn = sqlite3.connect(tmp_path)
cursor = conn.cursor()

# 检查 6 月的业务数据
print("=== 6 月的 AccountMove ===")
cursor.execute("SELECT id, name, ledger_id, date_l1, source_model, source_id FROM account_moves WHERE date_l1 >= '2026-06-01' AND ledger_id=2 ORDER BY date_l1")
for row in cursor.fetchall():
    print(f"  id={row[0]}, name={row[1]}, date={row[3]}, source={row[4]}/{row[5]}")

# 检查销售订单
print("\n=== SaleOrders ===")
cursor.execute("SELECT id, order_date, total_amount FROM sale_orders ORDER BY id")
for row in cursor.fetchall():
    print(f"  id={row[0]}, date={row[1]}, total={row[2]}")

# 检查发票
print("\n=== Invoices (account_id=2) ===")
cursor.execute("SELECT id, invoice_no, direction, tax_amount_l1, issue_date_l1 FROM invoices WHERE account_id=2 ORDER BY id")
for row in cursor.fetchall():
    print(f"  id={row[0]}, no={row[1]}, dir={row[2]}, tax={row[3]}, date={row[4]}")

# 检查费用
print("\n=== Expenses ===")
cursor.execute("SELECT id, expense_date, amount, category FROM expenses ORDER BY id")
for row in cursor.fetchall():
    print(f"  id={row[0]}, date={row[1]}, amount={row[2]}, category={row[3]}")

# 检查固定资产
print("\n=== FixedAssets ===")
cursor.execute("SELECT id, name, cost, purchase_date FROM fixed_assets ORDER BY id")
for row in cursor.fetchall():
    print(f"  id={row[0]}, name={row[1]}, cost={row[2]}, date={row[3]}")

# 检查 VAT 申报
print("\n=== VAT Declarations ===")
cursor.execute("SELECT id, period, vat_payable_l1 FROM vat_declarations ORDER BY id")
for row in cursor.fetchall():
    print(f"  id={row[0]}, period={row[1]}, vat_payable_l1={row[2]}")

# 检查最大的 move id
print("\n=== 最大的 AccountMove id ===")
cursor.execute("SELECT MAX(id), COUNT(*) FROM account_moves WHERE ledger_id=2")
row = cursor.fetchone()
print(f"  max_id={row[0]}, total={row[1]}")

# 检查 6 月附加税申报
print("\n=== Surcharge Declarations ===")
cursor.execute("SELECT id, period, urban_construction_tax_l1, total, status FROM surcharge_declarations ORDER BY id")
for row in cursor.fetchall():
    print(f"  id={row[0]}, period={row[1]}, urban={row[2]}, total={row[3]}, status={row[4]}")

conn.close()
os.remove(tmp_path)
print("\n临时文件已删除")
