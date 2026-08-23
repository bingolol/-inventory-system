"""精确映射 lost_and_found 到原始表，并重建数据库"""
import sqlite3
import os
import shutil
from decimal import Decimal

DB_CURRENT = r"C:\Users\Administrator\Desktop\inventory-system\backend\inventory.db"
DB_RECOVERED = r"C:\Users\Administrator\Desktop\inventory-system\backend\recovered.db"
DB_RESTORED = r"C:\Users\Administrator\Desktop\inventory-system\backend\restored.db"

# 1. 获取所有表的字段信息
uri = f"file:{DB_CURRENT}?immutable=1"
conn_src = sqlite3.connect(uri, uri=True)
cursor_src = conn_src.cursor()

cursor_src.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
all_tables = [r[0] for r in cursor_src.fetchall()]

table_schemas = {}
for tbl in all_tables:
    if tbl.startswith("sqlite_") or tbl == "lost_and_found":
        continue
    cursor_src.execute(f"PRAGMA table_info({tbl})")
    fields = cursor_src.fetchall()
    table_schemas[tbl] = {
        "fields": [(f[1], f[2]) for f in fields],  # (name, type)
        "count": len(fields),
    }

# 2. 读取 lost_and_found 数据
conn_rec = sqlite3.connect(DB_RECOVERED)
cursor_rec = conn_rec.cursor()

# 获取 lost_and_found 所有列名
cursor_rec.execute("PRAGMA table_info(lost_and_found)")
lf_cols = [c[1] for c in cursor_rec.fetchall()]  # rootpgno, pgno, nfield, id, c0...c18

# 读取所有 lost_and_found 数据
cursor_rec.execute("SELECT * FROM lost_and_found")
all_rows = cursor_rec.fetchall()

# 按字段数分组
by_nfield = {}
for row in all_rows:
    nf = row[2]  # nfield
    if nf not in by_nfield:
        by_nfield[nf] = []
    by_nfield[nf].append(row)

print("=== lost_and_found 按 nfield 分组 ===")
for nf in sorted(by_nfield.keys()):
    print(f"  nfield={nf}: {len(by_nfield[nf])} 行")

# 3. 精确映射

# 候选表按字段数
candidates = {
    19: ["account_moves", "opening_balances"],
    15: ["personal_advances", "purchase_orders", "sale_orders"],
    14: ["account_move_lines", "bank_transactions", "expenses", "fixed_assets", "reconciliation_items"],
    13: ["bank_reconciliations", "cash_flow_transactions", "payments", "products", "surcharge_declarations", "vat_declarations"],
    25: ["invoices"],
    12: ["intangible_assets", "purchase_returns", "receipts", "sale_returns"],
    11: ["ledger_accounts", "personal_advance_repayments", "stock_moves"],
    9: ["accounts", "bank_statements", "sale_items"],
    8: ["bank_statement_lines", "customers", "fixed_asset_depreciations", "intangible_asset_amortizations", "operation_logs", "pending_confirms", "purchase_items", "suppliers"],
    7: ["account_partial_reconciles", "bank_accounts", "inventory", "invoice_items", "ledger_account_balances", "sale_return_items", "user_tokens", "users"],
}

# 打印候选表的字段
print("\n=== 候选表字段 ===")
for nf, tbls in sorted(candidates.items()):
    if nf in by_nfield:
        print(f"\nnfield={nf} ({len(by_nfield[nf])} 行):")
        for tbl in tbls:
            if tbl in table_schemas:
                fields = table_schemas[tbl]["fields"]
                print(f"  {tbl}: {[f[0] for f in fields]}")

# 4. 映射规则（基于字段特征）

# nfield=19: account_moves vs opening_balances
# account_moves: id, ledger_id, journal_id, name, move_type, date_l1, state, ref, source_model, source_id, ...
#   c3=name (如 'BNK-2026-0009'), c4=move_type
# opening_balances: 字段需要检查

# nfield=15: personal_advances vs purchase_orders vs sale_orders
# personal_advances: id, account_id, advance_no, person_name, amount, date_l1, debit_account_code, description, ...
#   c2=account_id, c3=advance_no (如 'PA-2026-0001'), c4=person_name
# sale_orders: id, account_id, order_number, customer_id, sale_type, total_price_l1, ...
#   c2=account_id, c3=order_number (如 'XS2026—6-17-00:00-01')

# nfield=14: 多个表
# account_move_lines: id, move_id, account_code, debit, credit, ...
#   c1=move_id, c2=account_code (数字), c3=debit, c4=credit
# bank_transactions: id, account_id, bank_account_id, transaction_type, amount, balance_after, ...
# expenses: id, account_id, expense_no, expense_type, amount, ...
# fixed_assets: id, account_id, asset_no, name, ...

# 让我打印各候选表的完整字段信息
print("\n=== 详细字段信息 ===")
for nf in [19, 15, 14]:
    if nf in by_nfield:
        print(f"\n--- nfield={nf} ---")
        for tbl in candidates.get(nf, []):
            if tbl in table_schemas:
                print(f"  {tbl}:")
                for i, (fname, ftype) in enumerate(table_schemas[tbl]["fields"]):
                    print(f"    c{i} = {fname} ({ftype})")

# 5. 检查当前数据库已有的数据（用于校准）
print("\n=== 当前数据库已有数据（校准用）===")
for tbl in ["personal_advances", "vat_declarations", "surcharge_declarations", "bank_transactions",
            "products", "customers", "suppliers", "bank_accounts", "opening_balances",
            "accounts", "fixed_assets"]:
    cursor_src.execute(f"SELECT COUNT(*) FROM {tbl}")
    count = cursor_src.fetchone()[0]
    if count > 0:
        print(f"  {tbl}: {count} 行 (已存在)")

conn_src.close()
conn_rec.close()
