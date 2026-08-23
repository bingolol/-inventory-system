"""确认数据库中的数据，并检查 account code"""
import os, sys
BACKEND = r"C:\Users\Administrator\Desktop\inventory-system\backend"
sys.path.insert(0, BACKEND)
os.chdir(BACKEND)

from database import SessionLocal, DB_PATH
from models import Account, Invoice
from models_finance import AccountMove

print(f"数据库路径: {DB_PATH}")
print(f"文件大小: {os.path.getsize(DB_PATH)} bytes")
print(f"修改时间: {os.path.getmtime(DB_PATH)}")

db = SessionLocal()
try:
    acc = db.query(Account).filter(Account.id == 2).first()
    print(f"\n账户信息:")
    print(f"  id={acc.id}, name={acc.name}, code={acc.code}, taxpayer_type={acc.taxpayer_type_l3}")

    inv_count = db.query(Invoice).filter(Invoice.account_id == 2).count()
    move_count = db.query(AccountMove).filter(AccountMove.ledger_id == 2).count()
    print(f"\n数据计数:")
    print(f"  发票数: {inv_count}")
    print(f"  凭证数: {move_count}")
finally:
    db.close()
