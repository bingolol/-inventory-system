"""通过 ledger_accounts 联查科目余额"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.chdir(os.path.dirname(os.path.abspath(__file__)))

from database import SessionLocal
from sqlalchemy import text

db = SessionLocal()
try:
    print("=== ledger_accounts 字段 ===")
    cols = db.execute(text("SELECT * FROM ledger_accounts LIMIT 1")).keys()
    print(f"  {list(cols)}")

    print("\n=== 关键科目余额（ledger 1，全部期间） ===")
    rows = db.execute(text("""
        SELECT la.code, la.name, SUM(l.debit_l2), SUM(l.credit_l2), COUNT(*)
        FROM account_move_lines l
        JOIN account_moves m ON l.move_id = m.id
        JOIN ledger_accounts la ON l.ledger_account_id = la.id
        WHERE m.ledger_id = 1 AND (
            la.code LIKE '1405%' OR la.code LIKE '6401%' OR la.code LIKE '6601%'
            OR la.code LIKE '6602%' OR la.code LIKE '5401%'
        )
        GROUP BY la.code, la.name ORDER BY la.code
    """)).fetchall()
    for r in rows:
        print(f"  {r[0]} {r[1]}: 借={r[2]} 贷={r[3]} 行数={r[4]}")

    print("\n=== 测试商品相关凭证 ===")
    rows = db.execute(text("""
        SELECT m.id, m.name, m.date_l1, m.move_type, m.state, m.source_model
        FROM account_moves m
        WHERE m.ledger_id = 1 AND (
            m.ref LIKE '%测试%' OR m.name LIKE '%测试%'
        )
        ORDER BY m.id
    """)).fetchall()
    for r in rows:
        print(f"  move#{r[0]} {r[1]} {r[2]} {r[3]} state={r[4]} src={r[5]}")

    print("\n=== 凭证类型分布 ===")
    rows = db.execute(text("""
        SELECT m.move_type, m.source_model, COUNT(*)
        FROM account_moves m WHERE m.ledger_id = 1
        GROUP BY m.move_type, m.source_model ORDER BY 3 DESC
    """)).fetchall()
    for r in rows:
        print(f"  {r[0]} / {r[1]}: {r[2]}")

finally:
    db.close()
