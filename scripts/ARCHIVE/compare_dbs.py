"""检查 restored.db 和备份的数据"""
import sqlite3
import os

DBS = [
    (r"C:\Users\Administrator\Desktop\inventory-system\backend\restored.db", "restored.db"),
    (r"C:\Users\Administrator\Desktop\inventory-system\backend\inventory.db.bak.before_swap", "inventory.db.bak.before_swap"),
    (r"C:\Users\Administrator\Desktop\inventory-system\backend\backup_before_recover_20260714_185311\inventory.db", "backup/inventory.db"),
]

tables = [
    "invoices", "sale_orders", "purchase_orders", "expenses",
    "receipts", "payments", "bank_transactions",
    "personal_advances", "fixed_assets",
    "account_moves", "account_move_lines", "opening_balances",
    "stock_moves", "vat_declarations", "surcharge_declarations",
]

for db_path, name in DBS:
    if not os.path.exists(db_path):
        print(f"\n=== {name} - 不存在 ===")
        continue
    print(f"\n=== {name} (size: {os.path.getsize(db_path)/1024/1024:.2f} MB) ===")
    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()
    for t in tables:
        try:
            cursor.execute(f"SELECT COUNT(*) FROM {t}")
            cnt = cursor.fetchone()[0]
            # 巧游电子专门统计
            if t == "account_moves":
                cursor.execute(f"SELECT COUNT(*) FROM {t} WHERE ledger_id=2")
                qcnt = cursor.fetchone()[0]
                print(f"  {t:30s}: total={cnt}, 巧游={qcnt}")
            elif t in ("invoices", "sale_orders", "purchase_orders", "expenses",
                       "receipts", "payments", "bank_transactions",
                       "personal_advances", "fixed_assets", "opening_balances",
                       "stock_moves", "vat_declarations", "surcharge_declarations"):
                cursor.execute(f"SELECT COUNT(*) FROM {t} WHERE account_id=2")
                qcnt = cursor.fetchone()[0]
                print(f"  {t:30s}: total={cnt}, 巧游={qcnt}")
            else:
                print(f"  {t:30s}: total={cnt}")
        except Exception as e:
            print(f"  {t:30s}: ERROR - {e}")
    conn.close()
