"""清空 account_id=1 的全部业务数据，为重建做准备"""
import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))
from database import SessionLocal
from sqlalchemy import text

db = SessionLocal()

# 按外键依赖顺序逐表清空
tables = [
    "account_move_lines",
    "account_moves",
    "account_partial_reconciles",
    "vat_declarations",
    "surcharge_declarations",
    "bank_transactions",
    "bank_reconciliations",
    "bank_statement_lines",
    "receipts",
    "expense_payment_allocations",
    "payments",
    "expenses",
    "personal_advances",
    "personal_advance_repayments",
    "purchase_order_items",
    "sale_order_items",
    "purchase_orders",
    "sale_orders",
    "invoices",
    "invoice_items",
    "stock_moves",
    "inventories",
    "fixed_assets",
    "fixed_asset_depreciations",
    "intangible_assets",
    "intangible_asset_amortizations",
    "opening_balances",
    "ledger_account_balances",
    "sale_returns",
    "sale_return_items",
    "purchase_returns",
    "bad_debts",
    "purchase_estimates",
    "purchase_estimate_items",
    "taxpayer_type_histories",
    "operation_logs",
]

for tbl in tables:
    try:
        result = db.execute(text(f"DELETE FROM {tbl}"))
        print(f"  {tbl}: {result.rowcount} rows deleted")
    except Exception as e:
        print(f"  {tbl}: SKIP ({e})")

# 清理产品/客户/供应商（保留结构）
for tbl in ["products", "suppliers", "customers"]:
    try:
        result = db.execute(text(f"DELETE FROM {tbl} WHERE account_id = 1"))
        print(f"  {tbl} (account=1): {result.rowcount} rows deleted")
    except Exception as e:
        print(f"  {tbl}: SKIP ({e})")

db.commit()
db.close()
print("\nDone. Ready for rebuild.")
