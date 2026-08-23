"""紧急排查：数据库被清空的原因"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from database import SessionLocal
import models
from models_finance import LedgerAccount, AccountMove, AccountMoveLine
from models import Invoice
from finance_integration import get_or_create_ledger_id

db = SessionLocal()
try:
    # 1. 查 4 个 move 的详情
    print("=== 所有 AccountMove 详情 ===")
    moves = db.query(AccountMove).all()
    for m in moves:
        print(f"  id={m.id}, name={m.name}, ledger_id={m.ledger_id}, "
              f"date={m.date_l1}, source={m.source_model}/{m.source_id}, "
              f"is_reversal={m.is_reversal}")

    # 2. 查 2 个 Invoice 的详情
    print("\n=== 所有 Invoice 详情 ===")
    invoices = db.query(Invoice).all()
    for inv in invoices:
        cols = {c.name: getattr(inv, c.name) for c in inv.__table__.columns}
        print(f"  {cols}")

    # 3. 查数据库文件修改时间
    print("\n=== 数据库文件信息 ===")
    db_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "inventory.db")
    if os.path.exists(db_path):
        import time
        mtime = os.path.getmtime(db_path)
        size = os.path.getsize(db_path)
        print(f"  路径: {db_path}")
        print(f"  大小: {size} bytes ({size/1024/1024:.2f} MB)")
        print(f"  最后修改: {time.ctime(mtime)}")

    # 4. 查所有表的数据量
    print("\n=== 各表数据量 ===")
    from sqlalchemy import text
    tables = ['accounts', 'ledger_accounts', 'account_moves', 'account_move_lines',
              'invoices', 'sale_orders', 'purchase_orders', 'expenses',
              'fixed_assets', 'vat_declarations', 'surcharge_declarations',
              'receipts', 'payments', 'bank_entries', 'stock_moves', 'products',
              'partners']
    for table in tables:
        try:
            result = db.execute(text(f"SELECT COUNT(*) FROM {table}")).scalar()
            print(f"  {table}: {result}")
        except Exception as e:
            print(f"  {table}: 查询失败 ({str(e)[:50]})")

    # 5. 查备份文件
    print("\n=== 备份文件 ===")
    bak_files = [f for f in os.listdir(os.path.dirname(os.path.abspath(__file__))) if f.endswith('.bak') or '.bak.' in f]
    for f in bak_files:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), f)
        import time
        mtime = os.path.getmtime(path)
        size = os.path.getsize(path)
        print(f"  {f}: {size} bytes ({size/1024/1024:.2f} MB), 最后修改: {time.ctime(mtime)}")

finally:
    db.close()
