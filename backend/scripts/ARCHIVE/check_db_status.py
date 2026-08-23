"""紧急排查：数据库状态检查"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from database import SessionLocal
import models
from models_finance import LedgerAccount, AccountMove, AccountMoveLine
from finance_integration import get_or_create_ledger_id

db = SessionLocal()
try:
    # 1. 查所有账户
    print("=== 所有账户 ===")
    accounts = db.query(models.Account).all()
    for a in accounts:
        print(f"  id={a.id}, name={a.name}, taxpayer_type={a.taxpayer_type_l3}")

    # 2. 查所有 ledger
    print("\n=== 所有 Ledger ===")
    ledgers = db.query(LedgerAccount).filter(LedgerAccount.parent_id == None).all()
    for l in ledgers:
        print(f"  id={l.id}, code={l.code}, name={l.name}")

    # 3. get_or_create_ledger_id 返回什么
    print("\n=== get_or_create_ledger_id 返回 ===")
    ledger_id = get_or_create_ledger_id(db, 2)
    print(f"  ledger_id={ledger_id}")

    # 4. 查该 ledger 下的账户数
    print("\n=== ledger_id=2 下的 LedgerAccount 数 ===")
    count = db.query(LedgerAccount).filter(LedgerAccount.ledger_id == ledger_id).count()
    print(f"  count={count}")

    # 5. 查所有 AccountMove 总数
    print("\n=== AccountMove 总数 ===")
    total_moves = db.query(AccountMove).count()
    print(f"  total_moves={total_moves}")

    # 6. 查所有 AccountMoveLine 总数
    print("\n=== AccountMoveLine 总数 ===")
    total_lines = db.query(AccountMoveLine).count()
    print(f"  total_lines={total_lines}")

    # 7. 查所有 ledger 的 move 数
    print("\n=== 各 ledger 的 move 数 ===")
    from sqlalchemy import func
    results = db.query(AccountMove.ledger_id, func.count(AccountMove.id)).group_by(AccountMove.ledger_id).all()
    for lid, cnt in results:
        print(f"  ledger_id={lid}: {cnt} moves")

    # 8. 查 Invoice 总数
    print("\n=== Invoice 总数 ===")
    from models import Invoice
    total_invoices = db.query(Invoice).count()
    print(f"  total_invoices={total_invoices}")

    # 9. 数据库文件大小
    print("\n=== 数据库文件 ===")
    db_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "inventory.db")
    if os.path.exists(db_path):
        size = os.path.getsize(db_path)
        print(f"  {db_path}: {size} bytes ({size/1024/1024:.2f} MB)")
    else:
        print(f"  {db_path} 不存在")

    # 10. 数据库连接信息
    print("\n=== 数据库连接 ===")
    from database import engine
    print(f"  engine.url: {engine.url}")

finally:
    db.close()
