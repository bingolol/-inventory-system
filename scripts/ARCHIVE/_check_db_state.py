"""快速检查当前 inventory.db 状态"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.chdir(os.path.dirname(os.path.abspath(__file__)))

from database import SessionLocal
import models
from models_finance import AccountMove, Ledger

db = SessionLocal()
try:
    print("=== Accounts ===")
    for a in db.query(models.Account).all():
        print(f"  id={a.id} name={a.name!r} code={a.code!r} type={a.type} taxpayer={a.taxpayer_type_l3}")

    print("\n=== Ledgers ===")
    for l in db.query(Ledger).all():
        mv = db.query(AccountMove).filter(AccountMove.ledger_id == l.id).count()
        print(f"  id={l.id} code={l.code!r} name={l.name!r} moves={mv}")

    print("\n=== Users ===")
    for u in db.query(models.User).all():
        print(f"  id={u.id} username={u.username!r} account_id={u.account_id}")

    print("\n=== Per-account move counts ===")
    from sqlalchemy import text
    rows = db.execute(text("""
        SELECT a.id, a.name, COUNT(m.id) AS moves
        FROM accounts a
        LEFT JOIN ledgers l ON l.code = a.code
        LEFT JOIN account_moves m ON m.ledger_id = l.id AND m.is_reversal = 0
        GROUP BY a.id, a.name
    """)).fetchall()
    for r in rows:
        print(f"  account_id={r[0]} {r[1]!r}: {r[2]} moves")

    print("\n=== Products per account ===")
    rows = db.execute(text("""
        SELECT account_id, COUNT(*) FROM products GROUP BY account_id
    """)).fetchall()
    for r in rows:
        print(f"  account_id={r[0]}: {r[1]} products")

    print("\n=== DB file ===")
    from database import DB_PATH
    print(f"  {DB_PATH}")
finally:
    db.close()
