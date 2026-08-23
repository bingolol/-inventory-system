import sqlite3
conn = sqlite3.connect(r'C:\Users\Administrator\Desktop\inventory-system\backend\inventory.db')
c = conn.cursor()

print("=== 2025-12 对账单 ===")
c.execute('''
    SELECT id, period_start, period_end, opening_balance, closing_balance
    FROM bank_statements
    WHERE id = 9
''')
print(c.fetchall())

print("\n=== 2025-12 对账单明细 ===")
c.execute('''
    SELECT id, transaction_date, amount, description
    FROM bank_statement_lines
    WHERE statement_id = 9
    ORDER BY transaction_date
''')
for row in c.fetchall():
    print(row)

print("\n=== 2026-05 对账单 ===")
c.execute('''
    SELECT id, period_start, period_end, opening_balance, closing_balance
    FROM bank_statements
    WHERE id = 5
''')
print(c.fetchall())

print("\n=== 2026-05 对账单明细 ===")
c.execute('''
    SELECT id, transaction_date, amount, description
    FROM bank_statement_lines
    WHERE statement_id = 5
    ORDER BY transaction_date
''')
for row in c.fetchall():
    print(row)

conn.close()
