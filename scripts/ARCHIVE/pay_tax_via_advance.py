"""补做 3 笔陈洪亮垫付缴税分录 - 借 2221xx 贷 2241

业务事实：
- 6 月增值税 1236 元（陈洪亮垫付）
- 6 月城建税 43.26 元（陈洪亮垫付）
- 小规模期间增值税 41.58 元（陈洪亮垫付）
合计 1320.84 元，全部挂到 2241 其他应付款

走 personal_advance entry type：
  借 2221xx 应交税费（清负债）
  贷 2241 其他应付款（增加对陈洪亮的负债）
"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from decimal import Decimal
from datetime import date
from database import SessionLocal, _request_write_perm
from finance_integration import post_journal, get_or_create_ledger_id
from models_finance import LedgerAccount, AccountMoveLine, AccountMove
from uow import unit_of_work

# 3 笔缴税分录
TAX_PAYMENTS = [
    {
        "tax_name": "6 月增值税",
        "debit_account_code": "222107",  # 未交增值税
        "amount": Decimal("1236.00"),
        "payment_date": "2026-07-15",  # 实际缴款日（7 月 15 日缴款期限）
        "source_id_tag": "tax_pay_vat_jun",
    },
    {
        "tax_name": "6 月城建税",
        "debit_account_code": "222110",  # 应交城市维护建设税
        "amount": Decimal("43.26"),
        "payment_date": "2026-07-15",
        "source_id_tag": "tax_pay_urban_jun",
    },
    {
        "tax_name": "小规模期间增值税",
        "debit_account_code": "222103",  # 应交增值税-小规模
        "amount": Decimal("41.58"),
        "payment_date": "2026-07-15",
        "source_id_tag": "tax_pay_vat_small",
    },
]


def get_period_hash(tag: str) -> int:
    """生成确定性 source_id（与系统其他税凭证风格一致）"""
    from utils.period import period_hash
    return period_hash("2026-07", tag)


db = SessionLocal()
try:
    _request_write_perm.set(True)
    print("写权限已开启")

    # 冲红前状态
    ledger_id = get_or_create_ledger_id(db, 2)
    print("\n=== 缴税前 2221xx 余额 ===")
    accts = db.query(LedgerAccount).filter(
        LedgerAccount.ledger_id == ledger_id,
        LedgerAccount.code.like("2221%"),
        LedgerAccount.is_leaf == True,
    ).order_by(LedgerAccount.code).all()
    for a in accts:
        lines = db.query(AccountMoveLine).filter(
            AccountMoveLine.ledger_account_id == a.id,
        ).all()
        debit = sum((l.debit_l2 or Decimal("0")) for l in lines)
        credit = sum((l.credit_l2 or Decimal("0")) for l in lines)
        if debit - credit != 0:
            print(f"  {a.code} {a.name}: 余额={debit - credit}")

    acct_2241 = db.query(LedgerAccount).filter(
        LedgerAccount.ledger_id == ledger_id,
        LedgerAccount.code == "2241",
    ).first()
    lines = db.query(AccountMoveLine).filter(
        AccountMoveLine.ledger_account_id == acct_2241.id,
    ).all()
    debit_2241_before = sum((l.debit_l2 or Decimal("0")) for l in lines)
    credit_2241_before = sum((l.credit_l2 or Decimal("0")) for l in lines)
    bal_2241_before = debit_2241_before - credit_2241_before
    print(f"  2241 {acct_2241.name}: 余额={bal_2241_before}")

    # 过账 3 笔缴税分录
    print("\n=== 过账 3 笔缴税分录 ===")
    with unit_of_work(db):
        for item in TAX_PAYMENTS:
            print(f"\n处理: {item['tax_name']} {item['amount']} 元")
            print(f"  借 {item['debit_account_code']} / 贷 2241")
            source_id = get_period_hash(item["source_id_tag"])
            source = {
                "amount": item["amount"],
                "debit_account_code": item["debit_account_code"],
                "date": item["payment_date"],
                "partner_type": "advancer",
                "source_model": "personal_advance",
                "source_id": source_id,
            }
            move = post_journal(db, 2, "personal_advance", source, force=True)
            print(f"  凭证已生成: id={move.id}, name={move.name}, date={move.date_l1}")

    # 缴税后状态
    print("\n=== 缴税后 2221xx 余额 ===")
    for a in accts:
        lines = db.query(AccountMoveLine).filter(
            AccountMoveLine.ledger_account_id == a.id,
        ).all()
        debit = sum((l.debit_l2 or Decimal("0")) for l in lines)
        credit = sum((l.credit_l2 or Decimal("0")) for l in lines)
        if debit - credit != 0:
            print(f"  {a.code} {a.name}: 余额={debit - credit}")

    lines = db.query(AccountMoveLine).filter(
        AccountMoveLine.ledger_account_id == acct_2241.id,
    ).all()
    debit_2241 = sum((l.debit_l2 or Decimal("0")) for l in lines)
    credit_2241 = sum((l.credit_l2 or Decimal("0")) for l in lines)
    bal_2241_after = debit_2241 - credit_2241
    print(f"  2241 {acct_2241.name}: 余额={bal_2241_after}")
    print(f"  2241 变动: {bal_2241_after - bal_2241_before} (应为 -1320.84)")

finally:
    db.close()
