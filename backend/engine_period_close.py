"""期间损益结转引擎 — 月结最后一步

契约（原方案逐条确认）:
  1. list_subaccount_balances 列出父科目及其所有子科目的累计余额
  2. 收入类（贷方余额→借方结转）: 6001/6051/6301（含子科目）
  3. 费用类（借方余额→贷方结转）: 6401/6403/6601/6602/6603/6701/6801（含子科目）
  4. 差额进 4103（净利润贷方，净损失借方）
  5. post_journal(account_id, "period_close", {lines, date, source_model, source_id}, force)
  6. source_id = period_hash(period, "period_close")
  7. 12月额外 year_close: 4103→4104，source_id = period_hash(period, "year_close")
  8. force=False 幂等（source_id），force=True 覆盖

破坏性升级（不兼容老数据）:
  - 损益结转按"每个非零余额科目分别结转"原则，确保每个子科目都被结平
  - 原因：附加税计提写入明细 640302/640303/640304，主科目 6403 余额为 0。
    若只汇总到父科目结转，子科目余额会滞留，导致父科目残留贷方、子科目残留借方，
    虽 BS 能"形式上"平衡（父+子净额抵消），但会计核算错误（每个科目应结平）。
  - 正确做法：用 LIKE 'code%' 列出所有子科目，对每个非零余额科目分别生成结转分录。
  - 会计科目编码体系（4-2-2 结构）保证 LIKE 'code%' 前缀匹配不会误伤：
    6001 主营业务收入 → 子科目 600101/600102/...
    6403 税金及附加   → 子科目 640302/640303/640304/...
    不存在跳级编码（如 64031 这种 5 位科目）。
"""

import logging
from datetime import datetime
from decimal import Decimal
from typing import Dict, List, Tuple

from sqlalchemy.orm import Session
from sqlalchemy import func as sqlfunc

from models_finance import AccountMove, AccountMoveLine, Ledger, LedgerAccount
from finance_integration import post_journal, reverse_journal
from utils import _d, Q2
from utils.price import ROUND_HALF_UP
from utils.period import next_month_start, parse_period, period_hash
from services.accounting_periods import effective_close_moves, mark_period_closed
from account_codes import ADMINISTRATIVE_EXPENSES, FINANCIAL_EXPENSES, INCOME_TAX_EXPENSE, MAIN_BUSINESS_COST, MAIN_BUSINESS_INCOME, NON_OPERATING_EXPENSES, NON_OPERATING_INCOME, OTHER_BUSINESS_INCOME, PROFIT_DISTRIBUTION, PROFIT_FOR_YEAR, SELLING_EXPENSES, TAXES_AND_SURCHARGES_EXPENSE, TAX_LATE_FEE_EXPENSE
from operation_result import EntityType

logger = logging.getLogger("inventory")


class PeriodCloseEngine:

    INCOME_CODES = [MAIN_BUSINESS_INCOME, OTHER_BUSINESS_INCOME, NON_OPERATING_INCOME]
    EXPENSE_CODES = [MAIN_BUSINESS_COST, TAXES_AND_SURCHARGES_EXPENSE, ADMINISTRATIVE_EXPENSES, SELLING_EXPENSES, FINANCIAL_EXPENSES, NON_OPERATING_EXPENSES, TAX_LATE_FEE_EXPENSE, INCOME_TAX_EXPENSE]

    def __init__(self, db: Session):
        self.db = db

    def list_subaccount_balances(self, ledger: Ledger, code: str,
                                  close_dt: datetime) -> List[Tuple[str, Decimal, Decimal]]:
        """列出 code 及其所有子科目（以 code 为前缀）的累计 (debit, credit)。

        返回 [(sub_code, debit, credit), ...]，每个子科目一行。
        损益结转必须按子科目分别结平：附加税计提写入 640302/640303/640304，
        必须对每个子科目分别生成结转分录，否则子科目余额会滞留。
        """
        if not ledger:
            return []
        pattern = f"{code}%"
        rows = self.db.query(
            LedgerAccount.code,
            sqlfunc.coalesce(sqlfunc.sum(AccountMoveLine.debit_l2), 0),
            sqlfunc.coalesce(sqlfunc.sum(AccountMoveLine.credit_l2), 0),
        ).join(
            AccountMoveLine, AccountMoveLine.ledger_account_id == LedgerAccount.id
        ).join(
            AccountMove, AccountMoveLine.move_id == AccountMove.id
        ).filter(
            LedgerAccount.ledger_id == ledger.id,
            AccountMove.ledger_id == ledger.id,
            AccountMove.state == "posted",
            LedgerAccount.code.like(pattern),
            AccountMove.date_l1 <= close_dt
        ).group_by(LedgerAccount.code).all()
        return [(row[0], _d(row[1]), _d(row[2])) for row in rows]

    def execute(self, account_id: int, period: str, force: bool = False) -> Dict:
        period_start, close_dt = parse_period(period)
        from finance_integration import get_existing_ledger
        ledger = get_existing_ledger(self.db, account_id)

        if not ledger:
            return {"status": "error", "msg": "总账未初始化"}

        # ── 第 1 步：幂等检查（已被反月结冲红的结转凭证不算仍生效）──
        if not force:
            existing = effective_close_moves(
                self.db, ledger.id, period_start.date(),
                next_month_start(period_start.date()),
            )
            if existing:
                return {"status": "skipped", "period": period,
                        "msg": "已结转过，使用 force=True 重跑"}

        # ── 第 2 步：force 模式下先冲红旧凭证（必须在读余额之前）──
        # 冲红后收入/费用余额恢复为原始值 + 新增调整（如附加税），
        # 然后读取的余额才是正确的待结转金额。
        if force:
            # 12月需要先冲红 year_close，否则 4103 余额不正确
            if period_start.month == 12:
                reverse_journal(self.db, account_id, EntityType.YEAR_CLOSE.value,
                                period_hash(period, EntityType.YEAR_CLOSE.value),
                                reversal_date=close_dt, force=True)
            reverse_journal(self.db, account_id, EntityType.PERIOD_CLOSE.value,
                            period_hash(period, EntityType.PERIOD_CLOSE.value),
                            reversal_date=close_dt, force=True)

        plan=self.prepare_profit(ledger,period)
        if plan['effects']:
            effect=plan['effects'][0]
            post_journal(self.db,account_id,effect['source_type'],effect['source'],force=effect['force'])

        # ── 第 6 步：12月额外 year_close ──
        year_close_result = None
        if period_start.month == 12:
            year_close_result = self._execute_year_close(
                ledger, account_id, period, close_dt, force
            )

        # ── 第 7 步：写入期间关闭状态 ──
        # 没有损益可结转的月份不会生成 period_close 凭证，关闭状态必须由期间表表达；
        # 不制造零金额凭证，预览与写拦截都从 is_period_closed 读取这条状态。
        mark_period_closed(self.db, ledger.id, period)

        return {
            "status": "ok",
            "period": period,
            **{key:value for key,value in plan.items() if key!='effects'},
            "year_close": year_close_result,
        }

    def prepare_profit(self,ledger,period:str)->dict:
        """Same balance-to-lines formula, only actual posted rows; no write."""
        _,close_dt=parse_period(period)
        # ── 第 3 步：取损益科目余额（按子科目分别列出）──
        lines = []
        total_revenue_l1 = Decimal("0")
        total_expense = Decimal("0")

        for code in self.INCOME_CODES:
            # 收入类：贷方余额 → 借方结转
            for sub_code, d, c in self.list_subaccount_balances(ledger, code, close_dt):
                balance = c - d
                amt = balance.quantize(Q2, rounding=ROUND_HALF_UP)
                if abs(amt) >= Q2:
                    if balance > 0:
                        lines.append({"account_code": sub_code,
                                      "debit": amt, "credit": Decimal("0")})
                    else:
                        lines.append({"account_code": sub_code,
                                      "debit": Decimal("0"), "credit": abs(amt)})
                    total_revenue_l1 += amt

        for code in self.EXPENSE_CODES:
            # 费用类：借方余额 → 贷方结转
            for sub_code, d, c in self.list_subaccount_balances(ledger, code, close_dt):
                balance = d - c
                amt = balance.quantize(Q2, rounding=ROUND_HALF_UP)
                if abs(amt) >= Q2:
                    if balance > 0:
                        lines.append({"account_code": sub_code,
                                      "debit": Decimal("0"), "credit": amt})
                    else:
                        lines.append({"account_code": sub_code,
                                      "debit": abs(amt), "credit": Decimal("0")})
                    total_expense += amt

        # ── 第 4 步：差额进 4103 ──
        net_profit = total_revenue_l1 - total_expense
        if abs(net_profit) >= Q2:
            if net_profit > 0:
                lines.append({"account_code": PROFIT_FOR_YEAR,
                              "debit": Decimal("0"),
                              "credit": net_profit.quantize(Q2, rounding=ROUND_HALF_UP)})
            else:
                lines.append({"account_code": PROFIT_FOR_YEAR,
                              "debit": abs(net_profit).quantize(Q2, rounding=ROUND_HALF_UP),
                              "credit": Decimal("0")})

        effects=[{'source_type':EntityType.PERIOD_CLOSE.value,'source':{'lines':lines,'date':close_dt,
                  'source_model':EntityType.PERIOD_CLOSE.value,'source_id':period_hash(period,EntityType.PERIOD_CLOSE.value)},
                  'force':True}] if lines else []
        return {'total_revenue_l1':float(total_revenue_l1),'total_expense':float(total_expense),
                'net_profit':float(net_profit),'voucher_posted':bool(lines),'effects':effects}

    def _execute_year_close(self, ledger: Ledger, account_id: int,
                            period: str, close_dt: datetime,
                            force: bool) -> Dict:
        plan=self.prepare_year(ledger,period)
        if plan['effects']:
            effect=plan['effects'][0]
            post_journal(self.db,account_id,effect['source_type'],effect['source'],force=effect['force'])
        return {key:value for key,value in plan.items() if key!='effects'}

    def prepare_year(self,ledger,period:str)->dict:
        """Same December profit transfer, after actual profit child has posted."""
        _start,close_dt=parse_period(period)
        # 注意：year_close 的冲红已在 execute() Step 2 中完成（force 模式下）
        # 此处只需读取 4103 余额并过账新的 year_close
        period_start, _ = parse_period(period)

        # 4103 无子科目，但用 list_subaccount_balances 保持口径一致
        # 取列表第一项（4103 自身）；列表为空表示无 4103 科目
        rows = self.list_subaccount_balances(ledger, PROFIT_FOR_YEAR, close_dt)
        if rows:
            _, d, c = rows[0]
        else:
            d, c = Decimal("0"), Decimal("0")
        balance_4103 = (c - d).quantize(Q2, rounding=ROUND_HALF_UP)

        if balance_4103 == Decimal("0"):
            return {"status": "skipped", "reason": "4103 余额为 0","effects":[]}

        if balance_4103 > 0:
            year_lines = [
                {"account_code": PROFIT_FOR_YEAR, "debit": balance_4103,
                 "credit": Decimal("0")},
                {"account_code": PROFIT_DISTRIBUTION, "debit": Decimal("0"),
                 "credit": balance_4103},
            ]
        else:
            bal = abs(balance_4103)
            year_lines = [
                {"account_code": PROFIT_DISTRIBUTION, "debit": bal,
                 "credit": Decimal("0")},
                {"account_code": PROFIT_FOR_YEAR, "debit": Decimal("0"),
                 "credit": bal},
            ]

        effective=effective_close_moves(self.db,ledger.id,period_start.date(),
                                      next_month_start(period_start.date()),EntityType.YEAR_CLOSE.value)
        if effective:
            return {'status':'skipped','reason':'年结原券仍有效','effects':[]}
        return {'status':'ok','transferred':float(balance_4103),'effects':[{'source_type':EntityType.YEAR_CLOSE.value,
                    'source':{'lines':year_lines,'date':close_dt,'source_model':EntityType.YEAR_CLOSE.value,
                              'source_id':period_hash(period,EntityType.YEAR_CLOSE.value)},'force':True}]}
