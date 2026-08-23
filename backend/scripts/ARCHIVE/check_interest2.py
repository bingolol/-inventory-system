import sqlite3
conn = sqlite3.connect(r'C:\Users\Administrator\Desktop\inventory-system\backend\inventory.db')
c = conn.cursor()

print("=== 所有银行交易（利息相关） ===")
c.execute('''
    SELECT id, transaction_date, amount, transaction_type, description
    FROM bank_transactions
    WHERE bank_account_id = 2 AND (description LIKE '%息%' OR description LIKE '%interest%')
    ORDER BY transaction_date
''')
for row in c.fetchall():
    print(row)

print("\n=== 所有银行交易 ===")
c.execute('''
    SELECT id, transaction_date, amount, transaction_type, description
    FROM bank_transactions
    WHERE bank_account_id = 2
    ORDER BY transaction_date
''')
for row in c.fetchall():
    print(row)

conn.close()
