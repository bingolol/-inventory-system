"""检查 restored.db 中的 account_moves 和业务实体细节"""
import sqlite3
import json

DB = r"C:\Users\Administrator\Desktop\inventory-system\backend\restored.db"

conn = sqlite3.connect(DB)
cursor = conn.cursor()

print("=== restored.db 中巧游电子的 account_moves (19 条) ===")
cursor.execute("""
    SELECT id, name, move_type, date_l1, source_model, source_id, amount_total_l2, is_reversal
    FROM account_moves WHERE ledger_id=2
    ORDER BY id
""")
moves = cursor.fetchall()
for r in moves:
    print(f"  id={r[0]}, name={r[1]}, type={r[2]}, date={r[3]}, src={r[4]}:{r[5]}, amt={r[6]}, rev={r[7]}")

print(f"\n=== account_moves source_model 分布 ===")
cursor.execute("""
    SELECT source_model, COUNT(*), SUM(amount_total_l2)
    FROM account_moves WHERE ledger_id=2
    GROUP BY source_model
""")
for r in cursor.fetchall():
    print(f"  {r[0]}: count={r[1]}, total_amount={r[2]}")

print("\n=== restored.db 中巧游电子的 invoices (18 条) ===")
cursor.execute("""
    SELECT id, invoice_no, direction, invoice_type, tax_rate_l1,
           amount_without_tax_l1, tax_amount_l1, amount_with_tax_l1,
           seller_name, buyer_name, issue_date_l1, account_id
    FROM invoices WHERE account_id=2
    ORDER BY issue_date_l1
""")
for r in cursor.fetchall():
    print(f"  id={r[0]}, no={r[1]}, dir={r[2]}, type={r[3]}, rate={r[4]}, amt={r[5]}, tax={r[6]}, total={r[7]}, date={r[10]}")

print("\n=== restored.db 中巧游电子的 sale_orders ===")
cursor.execute("""
    SELECT id, order_no, customer_id, order_type, total_price_l1, tax_amount_l1,
           has_invoice_l1, payment_status, status, sale_date_l1
    FROM sale_orders WHERE account_id=2
    ORDER BY sale_date_l1
""")
for r in cursor.fetchall():
    print(f"  id={r[0]}, no={r[1]}, cust={r[2]}, type={r[3]}, total={r[4]}, tax={r[5]}, inv={r[6]}, pay={r[7]}, st={r[8]}, date={r[9]}")

print("\n=== restored.db 中巧游电子的 purchase_orders ===")
cursor.execute("""
    SELECT id, order_no, supplier_id, order_type, total_price_l1, tax_amount_l1,
           payment_method, payment_status, status, purchase_date_l1
    FROM purchase_orders WHERE account_id=2
    ORDER BY purchase_date_l1
""")
for r in cursor.fetchall():
    print(f"  id={r[0]}, no={r[1]}, sup={r[2]}, type={r[3]}, total={r[4]}, tax={r[5]}, pay_m={r[6]}, pay_s={r[7]}, st={r[8]}, date={r[9]}")

print("\n=== restored.db 中巧游电子的 expenses ===")
cursor.execute("""
    SELECT id, category, functional_category, amount_l1, expense_date_l1,
           payment_method, payment_status, description, account_id
    FROM expenses WHERE account_id=2
    ORDER BY expense_date_l1
""")
for r in cursor.fetchall():
    print(f"  id={r[0]}, cat={r[1]}, func={r[2]}, amt={r[3]}, date={r[4]}, pay_m={r[5]}, pay_s={r[6]}, desc={r[7]}")

print("\n=== restored.db 中巧游电子的 receipts ===")
cursor.execute("PRAGMA table_info(receipts)")
cols = [c[1] for c in cursor.fetchall()]
print(f"receipts 表字段: {cols}")
cursor.execute(f"SELECT {', '.join(cols)} FROM receipts WHERE account_id=2 ORDER BY 1")
for r in cursor.fetchall():
    print(f"  {r}")

print("\n=== restored.db 中巧游电子的 bank_transactions ===")
cursor.execute("PRAGMA table_info(bank_transactions)")
cols = [c[1] for c in cursor.fetchall()]
print(f"bank_transactions 表字段: {cols}")
cursor.execute(f"SELECT id, transaction_type, amount_l2, transaction_date_l1, description, flow_category_l2 FROM bank_transactions WHERE account_id=2 ORDER BY transaction_date_l1")
for r in cursor.fetchall():
    print(f"  id={r[0]}, type={r[1]}, amt={r[2]}, date={r[3]}, desc={r[4]}, cat={r[5]}")

print("\n=== restored.db 中巧游电子的 personal_advances ===")
cursor.execute("""
    SELECT id, advance_no, advancer_name, amount_l1, advance_date_l1,
           debit_account_code, description, repayment_status
    FROM personal_advances WHERE account_id=2
    ORDER BY advance_date_l1
""")
for r in cursor.fetchall():
    print(f"  id={r[0]}, no={r[1]}, name={r[2]}, amt={r[3]}, date={r[4]}, debit={r[5]}, desc={r[6]}, st={r[7]}")

print("\n=== restored.db 中巧游电子的 fixed_assets ===")
cursor.execute("""
    SELECT id, asset_code, name, category, original_value_l1, salvage_rate_l3,
           useful_life_l3, start_date_l1, accumulated_depreciation_l4, status, paid
    FROM fixed_assets WHERE account_id=2
""")
for r in cursor.fetchall():
    print(f"  id={r[0]}, code={r[1]}, name={r[2]}, cat={r[3]}, orig={r[4]}, sal={r[5]}, life={r[6]}, date={r[7]}, dep={r[8]}, st={r[9]}, paid={r[10]}")

print("\n=== restored.db 中巧游电子的 vat_declarations ===")
cursor.execute("""
    SELECT id, period, taxpayer_type, sales_amount_l1, output_tax_l1,
           input_tax_l1, tax_payable_l1, status
    FROM vat_declarations WHERE account_id=2
    ORDER BY period
""")
for r in cursor.fetchall():
    print(f"  id={r[0]}, period={r[1]}, type={r[2]}, sales={r[3]}, output={r[4]}, input={r[5]}, payable={r[6]}, status={r[7]}")

print("\n=== restored.db 中巧游电子的 surcharge_declarations ===")
cursor.execute("""
    SELECT id, period, vat_declaration_id, urban_construction_tax_l1,
           education_surcharge_l1, local_education_surcharge_l1, total, status
    FROM surcharge_declarations WHERE account_id=2
    ORDER BY period
""")
for r in cursor.fetchall():
    print(f"  id={r[0]}, period={r[1]}, vat_id={r[2]}, city={r[3]}, edu={r[4]}, local={r[5]}, total={r[6]}, status={r[7]}")

print("\n=== restored.db 中巧游电子的 stock_moves ===")
cursor.execute("""
    SELECT id, product_id, quantity_l1, total_cost_l2, move_date_l1, move_type
    FROM stock_moves WHERE account_id=2
    ORDER BY id
""")
for r in cursor.fetchall():
    print(f"  id={r[0]}, prod={r[1]}, qty={r[2]}, cost={r[3]}, date={r[4]}, type={r[5]}")

conn.close()
