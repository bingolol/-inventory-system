"""检查当前数据库残留数据和寻找 sqlite3 工具"""
import sqlite3
import os
import sys

DB = r"C:\Users\Administrator\Desktop\inventory-system\backend\inventory.db"

# 用 immutable 模式打开，避免锁
uri = f"file:{DB}?immutable=1"
conn = sqlite3.connect(uri, uri=True)
cursor = conn.cursor()

print("=== 当前数据库残留数据 ===\n")

# accounts
cursor.execute("SELECT id, name, code, taxpayer_type_l3 FROM accounts")
print("accounts:")
for r in cursor.fetchall():
    print(f"  {r}")

# account_moves
cursor.execute("PRAGMA table_info(account_moves)")
cols = [c[1] for c in cursor.fetchall()]
print(f"\naccount_moves 字段: {cols}")

cursor.execute("SELECT * FROM account_moves ORDER BY id")
print("account_moves 数据:")
for r in cursor.fetchall():
    print(f"  {r}")

# account_move_lines
cursor.execute("SELECT * FROM account_move_lines ORDER BY id")
print("\naccount_move_lines 数据:")
for r in cursor.fetchall():
    print(f"  {r}")

# invoices
cursor.execute("SELECT * FROM invoices")
print("\ninvoices 数据:")
for r in cursor.fetchall():
    print(f"  {r}")

# personal_advances
cursor.execute("SELECT * FROM personal_advances ORDER BY id")
print("\npersonal_advances 数据 (前5个):")
for r in cursor.fetchall()[:5]:
    print(f"  {r}")

# vat_declarations
cursor.execute("SELECT * FROM vat_declarations ORDER BY id")
print("\nvat_declarations 数据:")
for r in cursor.fetchall():
    print(f"  {r}")

# surcharge_declarations
cursor.execute("SELECT * FROM surcharge_declarations ORDER BY id")
print("\nsurcharge_declarations 数据:")
for r in cursor.fetchall():
    print(f"  {r}")

# bank_transactions
cursor.execute("SELECT * FROM bank_transactions ORDER BY id")
print("\nbank_transactions 数据 (前5个):")
for r in cursor.fetchall()[:5]:
    print(f"  {r}")

conn.close()

# 寻找 sqlite3 工具
print("\n=== 寻找 sqlite3.exe ===")
import subprocess
result = subprocess.run(["where", "sqlite3"], capture_output=True, text=True, shell=True)
print(f"where sqlite3: {result.stdout.strip() or '未找到'}")
print(f"stderr: {result.stderr.strip()}")

# Python sqlite3 模块版本
print(f"\nPython sqlite3.version: {sqlite3.version}")
print(f"Python sqlite3.sqlite_version: {sqlite3.sqlite_version}")

# 检查 Python 安装目录
import glob
python_dir = os.path.dirname(sys.executable)
print(f"\nPython 目录: {python_dir}")
for pattern in ["sqlite3.exe", "*sqlite*"]:
    found = glob.glob(os.path.join(python_dir, pattern))
    found += glob.glob(os.path.join(python_dir, "Scripts", pattern))
    found += glob.glob(os.path.join(python_dir, "DLLs", pattern))
    if found:
        print(f"  {pattern}: {found}")
