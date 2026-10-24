"""查虚假库存凭证详情、库存现状、月结状态"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.chdir(os.path.dirname(os.path.abspath(__file__)))

from database import SessionLocal
from sqlalchemy import text

db = SessionLocal()
try:
    print("=== 4条 opening_balance/inventory_adjustment 凭证详情 ===")
    rows = db.execute(text("""
        SELECT m.id, m.name, m.date_l1, m.state, m.source_id, m.ref,
               SUM(l.debit_l2), SUM(l.credit_l2)
        FROM account_moves m
        LEFT JOIN account_move_lines l ON l.move_id = m.id
        WHERE m.ledger_id = 1 AND m.move_type = 'opening_balance'
        GROUP BY m.id ORDER BY m.id
    """)).fetchall()
    for r in rows:
        print(f"  move#{r[0]} {r[1]} date={r[2]} state={r[3]} src_id={r[4]} ref={r[5]} 借={r[6]} 贷={r[7]}")

    print("\n=== 这些凭证的行明细 ===")
    rows = db.execute(text("""
        SELECT m.id, la.code, l.debit_l2, l.credit_l2, l.name
        FROM account_moves m
        JOIN account_move_lines l ON l.move_id = m.id
        JOIN ledger_accounts la ON l.ledger_account_id = la.id
        WHERE m.ledger_id = 1 AND m.move_type = 'opening_balance'
        ORDER BY m.id, l.id
    """)).fetchall()
    for r in rows:
        print(f"  move#{r[0]} {r[1]} 借={r[2]} 贷={r[3]} {r[4]}")

    print("\n=== inventory 表现状 ===")
    try:
        rows = db.execute(text("SELECT product_id, quantity FROM inventory WHERE account_id = 1")).fetchall()
        for r in rows:
            print(f"  product_id={r[0]} qty={r[1]}")
    except Exception as e:
        print(f"  {e}")

    print("\n=== period_close 凭证（月结状态） ===")
    rows = db.execute(text("""
        SELECT m.id, m.date_l1, m.state, m.is_reversal
        FROM account_moves m
        WHERE m.ledger_id = 1 AND m.move_type IN ('period_close', 'year_close')
        ORDER BY m.date_l1
    """)).fetchall()
    for r in rows:
        print(f"  move#{r[0]} {r[1]} state={r[2]} reversal={r[3]}")

    print("\n=== 期间表 account_periods ===")
    try:
        rows = db.execute(text("SELECT * FROM account_periods")).fetchall()
        cols = db.execute(text("SELECT * FROM account_periods LIMIT 1")).keys()
        print(f"  字段: {list(cols)}")
        for r in rows:
            print(f"  {dict(zip(cols, r))}")
    except Exception as e:
        print(f"  {e}")

finally:
    db.close()
