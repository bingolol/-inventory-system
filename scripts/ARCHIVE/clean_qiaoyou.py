"""清理巧游电子(account_id=2)的所有业务数据，重置为干净状态
保留 accounts 表中的巧游电子记录，但清空所有业务数据
"""
import sqlite3
import os
import sys

# 添加 backend 到 path
BACKEND = r"C:\Users\Administrator\Desktop\inventory-system\backend"
sys.path.insert(0, BACKEND)

DB = os.path.join(BACKEND, "inventory.db")

print(f"清理数据库: {DB}")
print(f"文件大小: {os.path.getsize(DB)/1024/1024:.2f} MB")

conn = sqlite3.connect(DB)
cursor = conn.cursor()

# 关闭外键约束检查（清理时）
cursor.execute("PRAGMA foreign_keys = OFF")

# 需要清理的表（按依赖顺序倒序）
# 注意：保留 accounts 表的巧游电子记录本身
tables_to_clean = [
    # 凭证相关
    "account_move_lines",
    "account_moves",
    # 业务实体
    "stock_moves",
    "invoices",
    "sale_order_items",
    "sale_orders",
    "purchase_order_items",
    "purchase_orders",
    "expenses",
    "receipts",
    "payments",
    "bank_transactions",
    "personal_advances",
    "fixed_assets",
    # 申报记录
    "vat_declarations",
    "surcharge_declarations",
    # 期初余额
    "opening_balances",
    # 审计日志（巧游电子的）
    "audit_logs",
]

print("\n=== 清理前数据量 ===")
for t in tables_to_clean:
    try:
        # account_moves 用 ledger_id, 其他用 account_id
        if t == "account_moves":
            cursor.execute(f"SELECT COUNT(*) FROM {t} WHERE ledger_id=2")
        elif t == "account_move_lines":
            cursor.execute(f"SELECT COUNT(*) FROM {t} WHERE move_id IN (SELECT id FROM account_moves WHERE ledger_id=2)")
        elif t == "audit_logs":
            cursor.execute(f"SELECT COUNT(*) FROM {t} WHERE account_id=2")
        else:
            cursor.execute(f"SELECT COUNT(*) FROM {t} WHERE account_id=2")
        cnt = cursor.fetchone()[0]
        print(f"  {t:30s}: {cnt}")
    except Exception as e:
        print(f"  {t:30s}: ERROR - {e}")

# 清理数据
print("\n=== 开始清理 ===")
for t in tables_to_clean:
    try:
        if t == "account_moves":
            cursor.execute(f"DELETE FROM {t} WHERE ledger_id=2")
        elif t == "account_move_lines":
            cursor.execute(f"DELETE FROM {t} WHERE move_id IN (SELECT id FROM account_moves WHERE ledger_id=2)")
        elif t == "audit_logs":
            cursor.execute(f"DELETE FROM {t} WHERE account_id=2")
        else:
            cursor.execute(f"DELETE FROM {t} WHERE account_id=2")
        deleted = cursor.rowcount
        if deleted > 0:
            print(f"  清理 {t}: {deleted} 条")
    except Exception as e:
        print(f"  清理 {t} ERROR: {e}")
        # 回滚并继续
        conn.rollback()

# 清理巧游电子的商品、客户、供应商（这些没有 account_id 外键，需要通过其他方式）
# 检查 customers/suppliers/products 是否有 account_id 字段
for t in ["customers", "suppliers", "products"]:
    try:
        cursor.execute(f"PRAGMA table_info({t})")
        cols = [c[1] for c in cursor.fetchall()]
        if "account_id" in cols:
            cursor.execute(f"DELETE FROM {t} WHERE account_id=2")
            deleted = cursor.rowcount
            if deleted > 0:
                print(f"  清理 {t}: {deleted} 条")
        else:
            print(f"  跳过 {t}: 无 account_id 字段")
    except Exception as e:
        print(f"  清理 {t} ERROR: {e}")

# 清理 bank_accounts（巧游电子的）
try:
    cursor.execute("DELETE FROM bank_accounts WHERE account_id=2")
    deleted = cursor.rowcount
    if deleted > 0:
        print(f"  清理 bank_accounts: {deleted} 条")
except Exception as e:
    print(f"  清理 bank_accounts ERROR: {e}")

# 重置巧游电子账户的 taxpayer_type_l3 为 small_scale（因为从头录入，从小规模开始）
print("\n=== 重置账户 taxpayer_type_l3 = small_scale ===")
cursor.execute("UPDATE accounts SET taxpayer_type_l3='small_scale' WHERE id=2")
print(f"  更新 accounts: {cursor.rowcount} 条")

# 重新开启外键约束
cursor.execute("PRAGMA foreign_keys = ON")

conn.commit()

# 验证清理结果
print("\n=== 清理后数据量 ===")
for t in tables_to_clean:
    try:
        if t == "account_moves":
            cursor.execute(f"SELECT COUNT(*) FROM {t} WHERE ledger_id=2")
        elif t == "account_move_lines":
            cursor.execute(f"SELECT COUNT(*) FROM {t}")
        elif t == "audit_logs":
            cursor.execute(f"SELECT COUNT(*) FROM {t} WHERE account_id=2")
        else:
            cursor.execute(f"SELECT COUNT(*) FROM {t} WHERE account_id=2")
        cnt = cursor.fetchone()[0]
        print(f"  {t:30s}: {cnt}")
    except Exception as e:
        print(f"  {t:30s}: ERROR - {e}")

# 检查 accounts 表
print("\n=== accounts 表 ===")
cursor.execute("SELECT id, name, taxpayer_type_l3 FROM accounts WHERE id=2")
print(f"  {cursor.fetchone()}")

conn.close()

# 执行 VACUUM 回收空间
print("\n=== 执行 VACUUM ===")
conn = sqlite3.connect(DB)
conn.execute("VACUUM")
conn.close()
print(f"VACUUM 完成，文件大小: {os.path.getsize(DB)/1024/1024:.2f} MB")
