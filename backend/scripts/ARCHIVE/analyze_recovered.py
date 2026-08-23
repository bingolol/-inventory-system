"""分析恢复的 SQL 文件，统计各表的 INSERT 数量"""
import re
from collections import defaultdict

SQL_FILE = r"C:\Users\Administrator\Desktop\inventory-system\backend\recovered.sql"

# 统计每个表的 INSERT 数量
insert_counts = defaultdict(int)
# 统计巧游电子相关数据
qiaoyou_moves = []
qiaoyou_invoices = []
sale_order_names = set()
purchase_order_names = set()
gen_move_names = set()
tax_move_names = set()

# 关键表
key_tables = {
    "account_moves", "account_move_lines", "invoices", "sale_orders",
    "purchase_orders", "expenses", "payments", "receipts", "stock_moves",
    "fixed_assets", "personal_advances", "vat_declarations",
    "surcharge_declarations", "bank_transactions", "products", "customers",
    "suppliers", "bank_accounts", "opening_balances", "accounts",
    "ledgers", "ledger_accounts", "ledger_account_balances",
}

with open(SQL_FILE, "r", encoding="utf-8", errors="replace") as f:
    for line in f:
        # 匹配 INSERT INTO 表名
        m = re.match(r"INSERT INTO\s+(\w+)\s+", line, re.IGNORECASE)
        if m:
            tbl = m.group(1).strip('"')
            insert_counts[tbl] += 1

            # 检查巧游电子的 move 名称
            if tbl == "account_moves":
                # 查找 move name (如 SALE-2026-0001, PURCHASE-2026-0001, GEN-2026-0001, TAX-2026-0001)
                name_match = re.search(r"'((?:SALE|PURCHASE|GEN|TAX|EXP|REC|PAY|BNK)-\d{4}-\d+)'", line)
                if name_match:
                    name = name_match.group(1)
                    if name.startswith("SALE"):
                        sale_order_names.add(name)
                    elif name.startswith("PURCHASE"):
                        purchase_order_names.add(name)
                    elif name.startswith("GEN"):
                        gen_move_names.add(name)
                    elif name.startswith("TAX"):
                        tax_move_names.add(name)

print("=== 恢复的各表 INSERT 数量 ===\n")
for tbl in sorted(key_tables):
    count = insert_counts.get(tbl, 0)
    print(f"  {tbl}: {count}")

print(f"\n其他表:")
for tbl, count in sorted(insert_counts.items()):
    if tbl not in key_tables:
        print(f"  {tbl}: {count}")

print(f"\n=== 巧游电子 move 名称统计 ===")
print(f"  SALE moves: {len(sale_order_names)}")
print(f"  PURCHASE moves: {len(purchase_order_names)}")
print(f"  GEN moves: {len(gen_move_names)}")
print(f"  TAX moves: {len(tax_move_names)}")
print(f"  总计: {len(sale_order_names) + len(purchase_order_names) + len(gen_move_names) + len(tax_move_names)}")

# 列出部分 move 名称
print(f"\nSALE moves (前10个):")
for name in sorted(sale_order_names)[:10]:
    print(f"  {name}")

print(f"\nGEN moves (前10个):")
for name in sorted(gen_move_names)[:10]:
    print(f"  {name}")

print(f"\nTAX moves:")
for name in sorted(tax_move_names):
    print(f"  {name}")

print(f"\nPURCHASE moves (前10个):")
for name in sorted(purchase_order_names)[:10]:
    print(f"  {name}")
