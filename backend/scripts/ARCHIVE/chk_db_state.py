"""Check DB state for account dd (id=17)"""
import sqlite3
DB = r"C:\Users\Administrator\Desktop\inventory-system\backend\inventory.db"
c = sqlite3.connect(DB)
cur = c.cursor()

print("=== Expenses ===")
for row in cur.execute("SELECT id, category, amount, is_reversed, reversed_at FROM expenses WHERE account_id=17"):
    print("  id=%s cat=%s amt=%s rev=%s rev_at=%s" % row)

print("\n=== Invoices ===")
for row in cur.execute("SELECT id, invoice_no, amount_with_tax, is_reversed FROM invoices WHERE account_id=17"):
    print("  id=%s no=%s amt=%s rev=%s" % row)

print("\n=== AccountMoves for expense reversal ===")
for row in cur.execute("SELECT id, source_model, date, amount_total FROM account_moves WHERE ledger_id IN (SELECT id FROM ledgers WHERE code='dd') AND source_model LIKE '%reverse%' ORDER BY id"):
    print("  id=%s model=%s date=%s amt=%s" % row)

print("\n=== StockMoves (check inventory reversal) ===")
for row in cur.execute("SELECT id, product_id, quantity, move_date, source_type FROM stock_moves WHERE account_id=17 AND source_type LIKE '%reversal%' ORDER BY id"):
    print("  id=%s pid=%s qty=%s date=%s type=%s" % row)

c.close()
