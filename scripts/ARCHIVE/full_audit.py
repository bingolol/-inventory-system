"""全面审计账本和税务 - 检查遗漏、异常、bug"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from decimal import Decimal
from datetime import date, datetime
from database import SessionLocal
import models
from models_finance import (
    LedgerAccount, AccountMove, AccountMoveLine,
    SurchargeDeclaration, VATDeclaration
)
from models import Invoice, FixedAsset
from finance_integration import get_or_create_ledger_id
from operation_result import EntityType
from utils import end_of_day

db = SessionLocal()
try:
    ledger_id = get_or_create_ledger_id(db, 2)
    account = db.query(models.Account).filter(models.Account.id == 2).first()
    print(f"账户: id={account.id}, name={account.name}")
    print(f"纳税人类型: {account.taxpayer_type_l3}")

    # ============================
    # 1. 所有科目余额（截止当前）
    # ============================
    print("\n" + "=" * 70)
    print("【1】所有非零科目余额（截止 2026-07-14）")
    print("=" * 70)
    accts = db.query(LedgerAccount).filter(
        LedgerAccount.ledger_id == ledger_id,
        LedgerAccount.is_leaf == True,
    ).order_by(LedgerAccount.code).all()

    issues = []
    for a in accts:
        lines = db.query(AccountMoveLine).join(AccountMove, AccountMoveLine.move_id == AccountMove.id).filter(
            AccountMoveLine.ledger_account_id == a.id,
        ).all()
        debit = sum((l.debit_l2 or Decimal("0")) for l in lines)
        credit = sum((l.credit_l2 or Decimal("0")) for l in lines)
        bal = debit - credit
        if bal != 0:
            print(f"  {a.code} {a.name}: 借={debit} 贷={credit} 余额={bal}")

    # ============================
    # 2. 税费科目异常检查
    # ============================
    print("\n" + "=" * 70)
    print("【2】税费科目异常检查")
    print("=" * 70)

    # 2.1 增值税相关科目
    print("\n--- 增值税科目 ---")
    vat_codes = ["222101", "222102", "222103", "222106", "222107"]
    vat_total = Decimal("0")
    for code in vat_codes:
        acct = db.query(LedgerAccount).filter(
            LedgerAccount.ledger_id == ledger_id,
            LedgerAccount.code == code,
        ).first()
        if acct:
            lines = db.query(AccountMoveLine).join(AccountMove, AccountMoveLine.move_id == AccountMove.id).filter(
                AccountMoveLine.ledger_account_id == acct.id,
            ).all()
            debit = sum((l.debit_l2 or Decimal("0")) for l in lines)
            credit = sum((l.credit_l2 or Decimal("0")) for l in lines)
            bal = debit - credit
            print(f"  {code} {acct.name}: 余额={bal}")
            vat_total += bal
    print(f"  增值税净额(应纳为负): {vat_total}")
    # 222106 转出未交增值税应该=0（月末结转到 222107）
    acct_222106 = db.query(LedgerAccount).filter(
        LedgerAccount.ledger_id == ledger_id, LedgerAccount.code == "222106").first()
    if acct_222106:
        lines = db.query(AccountMoveLine).join(AccountMove, AccountMoveLine.move_id == AccountMove.id).filter(
            AccountMoveLine.ledger_account_id == acct_222106.id).all()
        bal_222106 = sum((l.debit_l2 or Decimal("0")) for l in lines) - sum((l.credit_l2 or Decimal("0")) for l in lines)
        if bal_222106 != 0:
            print(f"  ⚠️ 222106 转出未交增值税余额={bal_222106}（应为 0，月末结转到 222107）")
            issues.append(f"222106 余额 {bal_222106} 不为 0")

    # 2.2 附加税科目
    print("\n--- 附加税科目 ---")
    surcharge_codes = ["222110", "222111", "222112"]
    for code in surcharge_codes:
        acct = db.query(LedgerAccount).filter(
            LedgerAccount.ledger_id == ledger_id,
            LedgerAccount.code == code,
        ).first()
        if acct:
            lines = db.query(AccountMoveLine).join(AccountMove, AccountMoveLine.move_id == AccountMove.id).filter(
                AccountMoveLine.ledger_account_id == acct.id,
            ).all()
            debit = sum((l.debit_l2 or Decimal("0")) for l in lines)
            credit = sum((l.credit_l2 or Decimal("0")) for l in lines)
            bal = debit - credit
            print(f"  {code} {acct.name}: 余额={bal}")
            if code == "222110" and bal > 0:
                print(f"  ⚠️ 222110 城建税借方余额 {bal}（已缴未计提或误冲红）")
                issues.append(f"222110 城建税借方余额 {bal}")
            if code in ("222111", "222112") and bal != 0:
                print(f"  ⚠️ {code} 余额 {bal}（应为 0，教育费附加免征）")
                issues.append(f"{code} 余额 {bal} 不为 0")

    # 2.3 所得税科目
    print("\n--- 所得税科目 ---")
    acct_222105 = db.query(LedgerAccount).filter(
        LedgerAccount.ledger_id == ledger_id, LedgerAccount.code == "222105").first()
    if acct_222105:
        lines = db.query(AccountMoveLine).join(AccountMove, AccountMoveLine.move_id == AccountMove.id).filter(
            AccountMoveLine.ledger_account_id == acct_222105.id).all()
        bal = sum((l.debit_l2 or Decimal("0")) for l in lines) - sum((l.credit_l2 or Decimal("0")) for l in lines)
        print(f"  222105 应交所得税: 余额={bal}")
        if bal > 0:
            print(f"  ⚠️ 所得税借方余额（多缴？）")
            issues.append(f"222105 所得税借方余额 {bal}")

    # ============================
    # 3. 凭证完整性检查
    # ============================
    print("\n" + "=" * 70)
    print("【3】凭证完整性检查")
    print("=" * 70)

    # 3.1 借贷不平的凭证
    print("\n--- 借贷不平的凭证 ---")
    moves = db.query(AccountMove).filter(AccountMove.ledger_id == ledger_id).all()
    unbalanced_count = 0
    for m in moves:
        lines = db.query(AccountMoveLine).filter(AccountMoveLine.move_id == m.id).all()
        debit = sum((l.debit_l2 or Decimal("0")) for l in lines)
        credit = sum((l.credit_l2 or Decimal("0")) for l in lines)
        if abs(debit - credit) > Decimal("0.01"):
            print(f"  ⚠️ move id={m.id}, name={m.name}: 借={debit} 贷={credit} 差={debit-credit}")
            unbalanced_count += 1
            issues.append(f"凭证 {m.id} {m.name} 借贷不平")
    if unbalanced_count == 0:
        print(f"  ✅ 所有凭证借贷平衡")

    # 3.2 孤立的冲红凭证（is_reversal=True 但找不到原凭证）
    print("\n--- 孤立冲红凭证检查 ---")
    reversal_moves = db.query(AccountMove).filter(
        AccountMove.ledger_id == ledger_id,
        AccountMove.is_reversal == True,
    ).all()
    orphan_count = 0
    for r in reversal_moves:
        # 冲红凭证应该有对应的原凭证
        # 通过 name 模式 "冲红-XXX" 找原凭证
        if r.name and r.name.startswith("冲红-"):
            orig_name = r.name[3:]
            orig = db.query(AccountMove).filter(
                AccountMove.ledger_id == ledger_id,
                AccountMove.name == orig_name,
            ).first()
            if not orig:
                print(f"  ⚠️ 冲红凭证 move id={r.id}, name={r.name} 找不到原凭证")
                orphan_count += 1
                issues.append(f"孤立冲红凭证 {r.id} {r.name}")
    if orphan_count == 0:
        print(f"  ✅ 所有冲红凭证都有对应原凭证")

    # 3.3 没有明细的凭证
    print("\n--- 没有明细的凭证 ---")
    empty_moves = db.query(AccountMove).filter(AccountMove.ledger_id == ledger_id).all()
    empty_count = 0
    for m in empty_moves:
        lines = db.query(AccountMoveLine).filter(AccountMoveLine.move_id == m.id).all()
        if not lines:
            print(f"  ⚠️ move id={m.id}, name={m.name} 没有明细行")
            empty_count += 1
            issues.append(f"凭证 {m.id} {m.name} 没有明细")
    if empty_count == 0:
        print(f"  ✅ 所有凭证都有明细行")

    # ============================
    # 4. 税务申报记录检查
    # ============================
    print("\n" + "=" * 70)
    print("【4】税务申报记录检查")
    print("=" * 70)

    # 4.1 VAT 申报
    print("\n--- 增值税申报 ---")
    vat_decls = db.query(VATDeclaration).filter(
        VATDeclaration.account_id == 2,
    ).order_by(VATDeclaration.id).all()
    for d in vat_decls:
        print(f"  id={d.id}, period={d.period}, output_tax_l1={getattr(d, 'output_tax_l1', 'N/A')}, "
              f"input_tax_l1={getattr(d, 'input_tax_l1', 'N/A')}, "
              f"vat_payable_l1={getattr(d, 'vat_payable_l1', 'N/A')}, "
              f"status={getattr(d, 'status', 'N/A')}")

    # 4.2 附加税申报
    print("\n--- 附加税申报 ---")
    surcharge_decls = db.query(SurchargeDeclaration).filter(
        SurchargeDeclaration.account_id == 2,
    ).order_by(SurchargeDeclaration.id).all()
    for d in surcharge_decls:
        print(f"  id={d.id}, period={d.period}, urban={d.urban_construction_tax_l1}, "
              f"edu={d.education_surcharge_l1}, local_edu={d.local_education_surcharge_l1}, "
              f"total={d.total_l1}, status={d.status}")

    # ============================
    # 5. 发票检查
    # ============================
    print("\n" + "=" * 70)
    print("【5】发票检查")
    print("=" * 70)

    invoices = db.query(Invoice).filter(Invoice.account_id == 2).order_by(Invoice.id).all()
    print(f"\n总发票数: {len(invoices)}")
    for inv in invoices:
        print(f"  id={inv.id}, number={inv.invoice_number}, direction={inv.direction}, "
              f"type={inv.invoice_type}, tax_amount={inv.tax_amount_l1}, "
              f"certification={getattr(inv, 'certification_status_l3', 'N/A')}, "
              f"issue_date={inv.issue_date_l1}")

    # ============================
    # 6. 月结状态检查
    # ============================
    print("\n" + "=" * 70)
    print("【6】月结状态检查")
    print("=" * 70)

    # 查 period_close 凭证
    period_close_moves = db.query(AccountMove).filter(
        AccountMove.ledger_id == ledger_id,
        AccountMove.source_model == EntityType.PERIOD_CLOSE,
        AccountMove.is_reversal == False,
    ).order_by(AccountMove.date_l1).all()
    print(f"\nperiod_close 凭证:")
    for m in period_close_moves:
        print(f"  id={m.id}, name={m.name}, date={m.date_l1}, source_id={m.source_id}")

    # year_close 凭证
    year_close_moves = db.query(AccountMove).filter(
        AccountMove.ledger_id == ledger_id,
        AccountMove.source_model == EntityType.YEAR_CLOSE,
        AccountMove.is_reversal == False,
    ).order_by(AccountMove.date_l1).all()
    print(f"\nyear_close 凭证:")
    for m in year_close_moves:
        print(f"  id={m.id}, name={m.name}, date={m.date_l1}")

    # ============================
    # 7. 固定资产检查
    # ============================
    print("\n" + "=" * 70)
    print("【7】固定资产检查")
    print("=" * 70)

    fas = db.query(FixedAsset).filter(FixedAsset.account_id == 2).order_by(FixedAsset.id).all()
    for fa in fas:
        print(f"  id={fa.id}, name={fa.name}, cost={fa.cost}, salvage={fa.salvage_value}, "
              f"useful_life={fa.useful_life_months}, purchase_date={fa.purchase_date}, "
              f"paid={getattr(fa, 'paid', 'N/A')}")

    # ============================
    # 8. 个人垫付检查（2241 明细）
    # ============================
    print("\n" + "=" * 70)
    print("【8】个人垫付检查（2241 其他应付款明细）")
    print("=" * 70)

    acct_2241 = db.query(LedgerAccount).filter(
        LedgerAccount.ledger_id == ledger_id, LedgerAccount.code == "2241").first()
    if acct_2241:
        lines = db.query(AccountMoveLine).join(AccountMove, AccountMoveLine.move_id == AccountMove.id).filter(
            AccountMoveLine.ledger_account_id == acct_2241.id,
        ).order_by(AccountMove.id).all()
        debit = sum((l.debit_l2 or Decimal("0")) for l in lines)
        credit = sum((l.credit_l2 or Decimal("0")) for l in lines)
        print(f"  2241 余额: 借={debit} 贷={credit} 净={debit-credit}")
        # 按来源分组
        from collections import defaultdict
        by_source = defaultdict(lambda: {"debit": Decimal("0"), "credit": Decimal("0")})
        for l in lines:
            m = l.move
            key = f"{m.source_model}/{m.source_id}"
            by_source[key]["debit"] += (l.debit_l2 or Decimal("0"))
            by_source[key]["credit"] += (l.credit_l2 or Decimal("0"))
        print(f"  按来源分组:")
        for key, vals in sorted(by_source.items()):
            print(f"    {key}: 借={vals['debit']} 贷={vals['credit']}")

    # ============================
    # 9. 6-30 BS 平衡验证
    # ============================
    print("\n" + "=" * 70)
    print("【9】BS 平衡验证 (2026-06-30)")
    print("=" * 70)

    cutoff = date(2026, 6, 30)
    total_debit = Decimal("0")
    total_credit = Decimal("0")
    assets = Decimal("0")
    liabilities = Decimal("0")
    equity = Decimal("0")
    pnl = Decimal("0")
    for a in accts:
        lines = db.query(AccountMoveLine).join(AccountMove, AccountMoveLine.move_id == AccountMove.id).filter(
            AccountMoveLine.ledger_account_id == a.id,
            AccountMove.date_l1 <= cutoff,
        ).all()
        debit = sum((l.debit_l2 or Decimal("0")) for l in lines)
        credit = sum((l.credit_l2 or Decimal("0")) for l in lines)
        bal = debit - credit
        total_debit += debit
        total_credit += credit
        if a.code.startswith("1"):
            assets += bal
        elif a.code.startswith("2") and bal < 0:
            liabilities += -bal
        elif a.code.startswith("4"):
            equity += -bal
        elif a.code.startswith("5") or a.code.startswith("6"):
            pnl += -bal

    print(f"  借方累计: {total_debit}")
    print(f"  贷方累计: {total_credit}")
    print(f"  借贷差额: {total_debit - total_credit}")
    print(f"  资产合计: {assets}")
    print(f"  负债合计: {liabilities}")
    print(f"  权益合计: {equity}")
    print(f"  损益类(未结转): {pnl}")
    print(f"  负债+权益+损益: {liabilities + equity + pnl}")
    print(f"  平衡差额(资产-负债-权益-损益): {assets - liabilities - equity - pnl}")

    # ============================
    # 10. 问题汇总
    # ============================
    print("\n" + "=" * 70)
    print("【10】问题汇总")
    print("=" * 70)
    if not issues:
        print("  ✅ 未发现问题")
    else:
        for i, issue in enumerate(issues, 1):
            print(f"  {i}. {issue}")

finally:
    db.close()
