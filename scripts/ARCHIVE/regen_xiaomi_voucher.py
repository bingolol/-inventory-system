"""重新生成小米专票采购凭证（验证 JR-01 修改后贷方为 2241）"""
import sys
import os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from decimal import Decimal
from database import SessionLocal, _request_write_perm
import models
import models_finance
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from engine_finance import FinanceEngine
from operation_result import EntityType

db = SessionLocal()
_request_write_perm.set(True)

try:
    # 1. 验证 PurchaseOrder id=1 存在且 payment_method=private_advance
    po = db.query(models.PurchaseOrder).filter(models.PurchaseOrder.id == 1).first()
    if not po:
        print("ERROR: PurchaseOrder id=1 不存在")
        sys.exit(1)
    print(f"PurchaseOrder id={po.id}, order_no={po.order_no}")
    print(f"  total_price_l1={po.total_price_l1}, tax_amount_l1={po.tax_amount_l1}")
    print(f"  payment_method={po.payment_method}")
    print(f"  supplier_id={po.supplier_id}, purchase_date_l1={po.purchase_date_l1}")

    # 2. 查看现有凭证（包括已冲红的）
    from finance_integration import get_or_create_ledger_id
    ledger_id = get_or_create_ledger_id(db, 2)
    print(f"\nLedger id={ledger_id} (account_id=2)")

    existing_moves = db.query(AccountMove).filter(
        AccountMove.ledger_id == ledger_id,
        AccountMove.source_model == EntityType.PURCHASE_ORDER,
        AccountMove.source_id == 1,
    ).order_by(AccountMove.id).all()
    print(f"\n现有 PurchaseOrder id=1 的凭证（共 {len(existing_moves)} 条）:")
    for m in existing_moves:
        print(f"  Move id={m.id}, name={m.name}, move_type={m.move_type}, "
              f"date={m.date_l1}, is_reversal={m.is_reversal}, "
              f"reversed_entry_id={m.reversed_entry_id}, state={m.state}")
        for line in m.line_ids:
            acct = db.query(LedgerAccount).filter(LedgerAccount.id == line.ledger_account_id).first()
            print(f"    Line: account_code={acct.code if acct else 'N/A'}, "
                  f"debit={line.debit_l2}, credit={line.credit_l2}")

    # 3. 先查询是否需要冲红 id=70（如果 is_reversal=False 则需要先冲红）
    move_70 = db.query(AccountMove).filter(AccountMove.id == 70).first()
    if move_70:
        print(f"\n--- 检查 Move id=70 状态 ---")
        print(f"  is_reversal={move_70.is_reversal}, reversed_entry_id={move_70.reversed_entry_id}")
        if not move_70.is_reversal:
            print("  Move id=70 未被冲红，需要先冲红再重建凭证")
            # 查看是否有冲红凭证指向 70
            reversal_of_70 = db.query(AccountMove).filter(
                AccountMove.reversed_entry_id == 70,
                AccountMove.is_reversal == True,
            ).first()
            if reversal_of_70:
                print(f"  找到冲红凭证: Move id={reversal_of_70.id}")
            else:
                print("  未找到冲红凭证，需要执行 reverse_journal")
        else:
            print("  Move id=70 已是冲红凭证")

    # 4. 检查 id=71, 72 是否存在
    for mid in [71, 72]:
        m = db.query(AccountMove).filter(AccountMove.id == mid).first()
        if m:
            print(f"  Move id={mid} 存在: is_reversal={m.is_reversal}, "
                  f"reversed_entry_id={m.reversed_entry_id}, source_id={m.source_id}")
        else:
            print(f"  Move id={mid} 不存在")

    # 5. 仅当 id=70 已被冲红（有冲红凭证指向它）时才重建
    need_rebuild = False
    if move_70 and not move_70.is_reversal:
        reversal_of_70 = db.query(AccountMove).filter(
            AccountMove.reversed_entry_id == 70,
            AccountMove.is_reversal == True,
        ).first()
        if reversal_of_70:
            need_rebuild = True
            print(f"\n--- id=70 已被 Move id={reversal_of_70.id} 冲红，可以重建 ---")

    if not need_rebuild and move_70 and not move_70.is_reversal:
        print("\n--- 需要先冲红 Move id=70，然后重建 ---")
        from engine_journal import JournalEngine
        from operation_result import EntityType as ET
        je = JournalEngine(db)
        # 使用 reverse_journal 冲红
        from finance_integration import reverse_journal
        try:
            reversed_move = reverse_journal(db, 2, "purchase_order", 1, force=True)
            db.commit()
            print(f"冲红成功: 新冲红凭证 Move id={reversed_move.id}")
            need_rebuild = True
        except Exception as e:
            print(f"冲红失败: {type(e).__name__}: {e}")
            db.rollback()

    if need_rebuild:
        print("\n--- 重新生成凭证 ---")
        fe = FinanceEngine(db, 2)
        new_move = fe.record_purchase(po, force=True)
        db.commit()
        print(f"新凭证创建成功: Move id={new_move.id}, name={new_move.name}")

        # 4. 验证新凭证贷方科目
        print(f"\n新凭证 id={new_move.id} 明细:")
        for line in new_move.line_ids:
            acct = db.query(LedgerAccount).filter(LedgerAccount.id == line.ledger_account_id).first()
            print(f"  account_code={acct.code}, account_name={acct.name}, "
                  f"debit={line.debit_l2}, credit={line.credit_l2}")

        # 5. 验证贷方是否为 2241
        credit_accounts = []
        for line in new_move.line_ids:
            if line.credit_l2 and line.credit_l2 > 0:
                acct = db.query(LedgerAccount).filter(LedgerAccount.id == line.ledger_account_id).first()
                credit_accounts.append(acct.code)

        print(f"\n贷方科目列表: {credit_accounts}")
        if "2241" in credit_accounts:
            print("✅ 验证通过：贷方包含 2241 其他应付款（个人垫付）")
        else:
            print("❌ 验证失败：贷方不包含 2241")
    else:
        print("\n--- 跳过重建凭证（前置条件不满足）---")

    # 6. 检查 Invoice id=8 状态
    inv = db.query(models.Invoice).filter(models.Invoice.id == 8).first()
    if inv:
        print(f"\nInvoice id=8: invoice_no={inv.invoice_no}, direction={inv.direction}")
        print(f"  amount_with_tax={inv.amount_with_tax_l1}, tax_amount={inv.tax_amount_l1}")
        print(f"  related_order_type={inv.related_order_type}, related_order_id={inv.related_order_id}")

finally:
    db.close()
