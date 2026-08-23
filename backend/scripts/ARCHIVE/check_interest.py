import sqlite3
conn = sqlite3.connect(r'C:\Users\Administrator\Desktop\inventory-system\backend\inventory.db')
c = conn.cursor()

print("=== 所有银行交易（利息相关） ===")
c.execute('''
    SELECT id, transaction_date, amount, transaction_type, description
    FROM bank_transactions
    WHERE bank_account_id = 2 AND description LIKE '%息%'
    ORDER BY transaction_date
''')
for row in c.fetchall():
    print(row)

print("\n=== 所有会计凭证行（利息相关） ===")
c.execute('''
    SELECT am.id, am.date, aml.account_code, aml.debit, aml.credit, aml.name
    FROM account_moves am
    JOIN account_move_lines aml ON am.id = aml.move_id
    WHERE aml.account_code IN ('1002', '6041')
    ORDER BY am.date
''')
for row in c.fetchall():
    print(row)

conn.close()
