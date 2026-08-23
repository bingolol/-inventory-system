"""快速检查 inventory.db 当前状态"""
import sqlite3
import os

DB = r"C:\Users\Administrator\Desktop\inventory-system\backend\inventory.db"

print(f"数据库文件大小: {os.path.getsize(DB)/1024/1024:.2f} MB")
print(f"修改时间: {os.path.getmtime(DB)}")

conn = sqlite3.connect(DB)
cursor = conn.cursor()

# 各表数据量
tables = [
    "accounts", "invoices", "sale_orders", "purchase_orders", "expenses",
    "receipts", "payments", "bank_transactions", "bank_entries",
    "personal_advances", "fixed_assets", "vat_declarations",
    "surcharge_declarations", "income_tax_declarations",
    "account_moves", "account_move_lines", "opening_balances",
    "stock_moves", "products", "customers", "suppliers",
    "bank_accounts", "audit_logs"
]
print("\n=== 各表数据量 ===")
for t in tables:
    try:
        cursor.execute(f"SELECT COUNT(*) FROM {t}")
        cnt = cursor.fetchone()[0]
        print(f"  {t:30s}: {cnt}")
    except Exception as e:
        print(f"  {t:30s}: ERROR - {e}")

# 巧游电子 account_id
print("\n=== accounts 表 ===")
try:
    cursor.execute("SELECT id, name, taxpayer_type_l3 FROM accounts")
    for r in cursor.fetchall():
        print(f"  {r}")
except Exception as e:
    print(f"  ERROR - {e}")

# account_moves 中巧游电子的数据
print("\n=== account_moves (ledger_id=2 巧游电子) ===")
try:
    cursor.execute("SELECT COUNT(*) FROM account_moves WHERE ledger_id=2")
    print(f"  count: {cursor.fetchone()[0]}")
    cursor.execute("SELECT id, name, move_type, date_l1, source_model, source_id FROM account_moves WHERE ledger_id=2 ORDER BY id LIMIT 10")
    for r in cursor.fetchall():
        print(f"  {r}")
except Exception as e:
    print(f"  ERROR - {e}")

conn.close()
