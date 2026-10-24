"""检查进项发票与采购录入情况"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.chdir(os.path.dirname(os.path.abspath(__file__)))

from database import SessionLocal
from sqlalchemy import text

db = SessionLocal()
try:
    print("=== 采购订单 ===")
    rows = db.execute(text("SELECT id, order_no, supplier_id FROM purchase_orders WHERE account_id = 1")).fetchall()
    print(f"  共 {len(rows)} 条")
    for r in rows:
        print(f"  id={r[0]} no={r[1]} supplier={r[2]}")

    print("\n=== 供应商 ===")
    rows = db.execute(text("SELECT id, name FROM suppliers WHERE account_id = 1")).fetchall()
    for r in rows:
        print(f"  id={r[0]} name={r[1]}")

    print("\n=== 商品 ===")
    cols = db.execute(text("SELECT * FROM products LIMIT 1")).keys()
    print(f"  字段: {list(cols)}")
    rows = db.execute(text("SELECT id, name FROM products WHERE account_id = 1")).fetchall()
    for r in rows:
        print(f"  id={r[0]} name={r[1]}")

    print("\n=== 存货科目 1405 ===")
    rows = db.execute(text("""
        SELECT l.account_code, SUM(l.debit), SUM(l.credit), COUNT(*)
        FROM account_move_lines l JOIN account_moves m ON l.move_id = m.id
        WHERE m.account_id = 1 AND l.account_code LIKE '1405%'
        GROUP BY l.account_code
    """)).fetchall()
    for r in rows:
        print(f"  {r[0]}: 借={r[1]} 贷={r[2]} 笔数={r[3]}")

    print("\n=== 6401 主营业务成本 ===")
    rows = db.execute(text("""
        SELECT l.account_code, SUM(l.debit), SUM(l.credit), COUNT(*)
        FROM account_move_lines l JOIN account_moves m ON l.move_id = m.id
        WHERE m.account_id = 1 AND l.account_code LIKE '6401%'
        GROUP BY l.account_code
    """)).fetchall()
    for r in rows:
        print(f"  {r[0]}: 借={r[1]} 贷={r[2]} 笔数={r[3]}")

    print("\n=== 66xx 费用科目 ===")
    rows = db.execute(text("""
        SELECT l.account_code, SUM(l.debit), SUM(l.credit)
        FROM account_move_lines l JOIN account_moves m ON l.move_id = m.id
        WHERE m.account_id = 1 AND l.account_code LIKE '66%'
        GROUP BY l.account_code
    """)).fetchall()
    for r in rows:
        print(f"  {r[0]}: 借={r[1]} 贷={r[2]}")

    print("\n=== 库存流水 stock_moves ===")
    rows = db.execute(text("""
        SELECT sm.product_id, p.name, SUM(sm.quantity)
        FROM stock_moves sm JOIN products p ON sm.product_id = p.id
        WHERE sm.account_id = 1 GROUP BY sm.product_id, p.name
    """)).fetchall()
    for r in rows:
        print(f"  {r[1]}: 净数量={r[2]}")

finally:
    db.close()
