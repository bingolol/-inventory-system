import sqlite3
conn = sqlite3.connect(r'C:\Users\Administrator\Desktop\inventory-system\backend\inventory.db')
c = conn.cursor()
c.execute('''
    SELECT id, transaction_date, amount, transaction_type, description
    FROM bank_transactions
    WHERE bank_account_id = 2
    ORDER BY transaction_date
''')
print("所有银行交易:")
for row in c.fetchall():
    print(row)
conn.close()
