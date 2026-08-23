import sqlite3
conn = sqlite3.connect(r'C:\Users\Administrator\Desktop\inventory-system\backend\inventory.db')
c = conn.cursor()

print("=== 所有会计凭证行（银行账户ledger_account_id=2） ===")
c.execute('''
    SELECT am.id, am.date, aml.ledger_account_id, aml.debit, aml.credit, aml.name
    FROM account_moves am
    JOIN account_move_lines aml ON am.id = aml.move_id
    WHERE aml.ledger_account_id = 2 AND am.account_id = 3
    ORDER BY am.date
''')
for row in c.fetchall():
    print(row)

print("\n=== 计算余额 ===")
c.execute('''
    SELECT SUM(aml.debit) - SUM(aml.credit) as balance
    FROM account_moves am
    JOIN account_move_lines aml ON am.id = aml.move_id
    WHERE aml.ledger_account_id = 2 AND am.account_id = 3
''')
print("余额:", c.fetchone()[0])

conn.close()
