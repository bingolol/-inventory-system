"""检查备份文件数据完整性"""
import sqlite3
import os

BACKEND = r"C:\Users\Administrator\Desktop\inventory-system\backend"

files = [
    ("当前 inventory.db", "inventory.db"),
    ("surcharge 备份 (7/12 16:57)", "inventory.db.bak.surcharge"),
    ("as03v4 备份 (7/12 12:57)", "inventory.db.bak.as03v4"),
    ("前恢复 备份 (7/14 18:21)", "inventory.db.bak.前恢复"),
    ("before_recover 备份 (7/14 18:21)", "inventory.db.bak.before_recover"),
    ("recovered 文件 (7/14 18:21)", "inventory.db.recovered"),
    ("verify_check.db (7/14 18:21)", "verify_check.db"),
]

tables_to_check = [
    "account_moves", "account_move_lines", "invoices", "invoice_lines",
    "products", "customers", "suppliers", "sale_orders", "purchase_orders",
    "expenses", "payments", "receipts", "stock_moves", "bank_transactions",
    "fixed_assets", "vat_declarations", "surcharge_declarations",
    "personal_advances", "opening_balances", "bank_accounts",
]

for label, fname in files:
    fpath = os.path.join(BACKEND, fname)
    if not os.path.exists(fpath):
        print(f"[{label}] 文件不存在: {fpath}")
        continue

    size_mb = os.path.getsize(fpath) / 1024 / 1024
    mtime = os.path.getmtime(fpath)
    import datetime
    mtime_str = datetime.datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M:%S")

    print(f"\n=== {label} ({size_mb:.2f} MB, {mtime_str}) ===")

    # 只读模式打开，避免修改文件
    try:
        # 复制到临时文件再打开，避免锁问题
        # 直接以 immutable 模式打开
        uri = f"file:{fpath}?immutable=1"
        conn = sqlite3.connect(uri, uri=True)
        cursor = conn.cursor()

        # 获取所有表名
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
        all_tables = [r[0] for r in cursor.fetchall()]
        print(f"  总表数: {len(all_tables)}")

        for tbl in tables_to_check:
            if tbl not in all_tables:
                print(f"  {tbl}: 表不存在")
                continue
            try:
                cursor.execute(f"SELECT COUNT(*) FROM {tbl}")
                count = cursor.fetchone()[0]
                print(f"  {tbl}: {count}")
            except Exception as e:
                print(f"  {tbl}: 查询失败 {e}")

        # 检查巧游电子相关数据
        try:
            cursor.execute("SELECT id, name, code, taxpayer_type_l3 FROM accounts LIMIT 5")
            accounts = cursor.fetchall()
            print(f"  accounts 表前 5:")
            for a in accounts:
                print(f"    {a}")
        except Exception as e:
            print(f"  accounts 查询失败: {e}")

        # 检查最新 move 的日期和名称
        try:
            cursor.execute("SELECT id, name, date, source_model FROM account_moves ORDER BY id DESC LIMIT 5")
            moves = cursor.fetchall()
            print(f"  最新 5 个 move:")
            for m in moves:
                print(f"    {m}")
        except Exception as e:
            print(f"  moves 查询失败: {e}")

        conn.close()
    except Exception as e:
        print(f"  打开失败: {e}")
