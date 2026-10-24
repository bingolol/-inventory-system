"""用 restored.db 测试 BS 报表"""
import sys
import os

# 设置数据库路径为 restored.db
os.environ['INVENTORY_WORKSPACE'] = r"C:\Users\Administrator\Desktop\inventory-system\backend"

# 临时重命名数据库文件
import shutil
db_dir = r"C:\Users\Administrator\Desktop\inventory-system\backend"
main_db = os.path.join(db_dir, "inventory.db")
restored_db = os.path.join(db_dir, "restored.db")
backup_db = os.path.join(db_dir, "inventory.db.bak.before_swap")

# 备份当前主库
if not os.path.exists(backup_db):
    shutil.copy2(main_db, backup_db)
    print(f"已备份主库到 {backup_db}")

# 用 restored.db 替换主库
# 先删除主库的 WAL/SHM
for ext in ["-wal", "-shm"]:
    f = main_db + ext
    if os.path.exists(f):
        os.remove(f)
        print(f"删除 {ext}")

# 复制 restored.db 为 inventory.db
shutil.copy2(restored_db, main_db)
print(f"已用 restored.db 替换主库")

# 添加 backend 到 path
sys.path.insert(0, db_dir)

# 导入系统模块
from database import SessionLocal, set_maintenance_mode
from crud.finance.balance_sheet import generate_balance_sheet
from crud.finance.income_statement import generate_income_statement

db = SessionLocal()
try:
    account_id = 2  # 巧游电子
    date = "2026-06-30"

    print(f"\n=== 生成 BS 报表 (account_id={account_id}, date={date}) ===\n")

    bs = generate_balance_sheet(db, account_id, date)

    # 打印关键字段
    key_fields = [
        "balanced", "diff", "ending_cash", "ending_bank", "accounts_receivable",
        "other_receivable", "prepayments", "inventory_value", "prepaid_tax",
        "fixed_assets_original", "accumulated_depreciation", "fixed_assets_net",
        "total_current_assets", "total_non_current_assets", "total_assets",
        "accounts_payable", "salaries_payable", "tax_payable", "other_payable",
        "total_current_liabilities", "total_liabilities",
        "paid_in_capital", "retained_earnings", "period_profit", "total_equity",
        "vat_payable_l1", "surcharge_liability", "income_tax_liability",
    ]

    for field in key_fields:
        val = bs.get(field)
        if val is not None:
            print(f"  {field}: {val}")

    print(f"\n=== 平衡检查 ===")
    print(f"  balanced: {bs.get('balanced')}")
    print(f"  diff: {bs.get('diff')}")
    print(f"  total_assets: {bs.get('total_assets')}")
    print(f"  total_liabilities: {bs.get('total_liabilities')}")
    print(f"  total_equity: {bs.get('total_equity')}")
    print(f"  L+E: {bs.get('total_liabilities', 0) + bs.get('total_equity', 0)}")

finally:
    db.close()

# 恢复原来的主库
shutil.copy2(backup_db, main_db)
# 删除 WAL/SHM
for ext in ["-wal", "-shm"]:
    f = main_db + ext
    if os.path.exists(f):
        os.remove(f)
print(f"\n已恢复原主库")
