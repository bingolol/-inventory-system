"""月结核心税务计算与凭证生成引擎

按需结账，账表同源。补充结账支持历史月份，跨期冲回所得税。
"""

import logging
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from typing import Dict, Optional

from sqlalchemy.orm import Session
from sqlalchemy import func as sqlfunc

from accounting_engine import is_prior_year_period
from models_finance import Ledger, AccountMove
from finance_integration import post_journal
from utils import _d, Q2
from utils.period import parse_period, period_hash, quarter_bounds
from crud.finance._snapshot import LedgerSnapshot
from crud.finance.tax_declarations import aggregate_vat_invoices
from lineage import reads, TIER_L3
from policy.entity_profile import build_profile, EntityProfile, resolve_taxpayer_type_by_date
from policy.policy_engine import calculate_vat as policy_vat
from policy.vat_facts import resolve_small_scale_vat_policy

logger = logging.getLogger("inventory")


class TaxAccrualEngine:

    def __init__(self, db: Session):
        self.db = db

    @reads("Account.taxpayer_type_l3", tier=TIER_L3, source="policy")
    def execute(self, account_id: int, period: str, taxpayer_type: str = "",
                is_prior_year: Optional[bool] = None) -> Dict:
        period_start, close_dt = parse_period(period)
        # 直接补提历史属期时按业务日期自动判定；月结/补结账调用方必须显式传 False，
        # 避免次年 1 月补结 12 月时把当年所得税误记入 6901。
        prior_year = (is_prior_year if is_prior_year is not None
                      else is_prior_year_period(period_start.date()))

        import models
        account = self.db.query(models.Account).filter(
            models.Account.id == account_id
        ).first()
        vat_type_ov = resolve_taxpayer_type_by_date(account, self.db, period_start.date()) if account else None
        profile = build_profile(account, period_start.date(), vat_type_override=vat_type_ov,
                                surcharge_halved_l3=account.surcharge_halved_l3 if account else None) if account else EntityProfile(
            vat_type="small_scale", income_type="small_micro", surcharge_halved_l3=True, effective_date=period_start.date()
        )
        ledger = account and self.db.query(Ledger).filter(
            Ledger.code == account.code
        ).first()
        if not ledger:
            return {"status": "error", "msg": "总账未初始化"}

        sn = LedgerSnapshot(self.db, account_id, bs_cutoff=close_dt, period_start=period_start, period_end=close_dt)

        result_lines = []

        # ── VAT 计算（按主体画像分流）──
        if profile.vat_type == "small_scale":
            # 小规模按季度判断起征点：月结同样取季度累计，与申报/报表共用同一套事实
            quarter = (period_start.month - 1) // 3 + 1
            quarter_start, quarter_end_exclusive = quarter_bounds(period_start.year, quarter)
            quarter_to_date_end = min(quarter_end_exclusive, close_dt + timedelta(seconds=1))
            quarter_agg = aggregate_vat_invoices(
                self.db, account_id, quarter_start, quarter_to_date_end,
                account=account, profile=profile,
            )
            policy = resolve_small_scale_vat_policy(period_start.date())
            vat_result = policy_vat(
                profile=profile,
                total_revenue_l1=quarter_agg["output_total"],
                ordinary_revenue=quarter_agg["ordinary_revenue"],
                special_revenue_1pct=quarter_agg["special_revenue_1pct"],
                special_revenue_3pct=quarter_agg["special_revenue_3pct"],
                ref_date=period_start.date(),
            )
            curr_vat = vat_result.tax_payable
            input_vat = Decimal("0")
            carry_forward_l1 = Decimal("0")

            if period_start.month in (3, 6, 9, 12):
                exemption_closed = sn.move_exists("vat_exemption", period_start, close_dt)
                if not exemption_closed and not vat_result.is_at_or_above_threshold:
                    # 只转出普票实际入账税额，且不超过普票收入×1%，防止科目穿负
                    ordinary_tax_booked = _d(quarter_agg["ordinary_tax_l1"]).quantize(Q2)
                    ordinary_tax_reduced = (
                        _d(quarter_agg["ordinary_revenue"]) * policy.reduced_rate
                    ).quantize(Q2, rounding=ROUND_HALF_UP)
                    exemption_amt = min(ordinary_tax_booked, ordinary_tax_reduced)
                    if exemption_amt > 0:
                        post_journal(self.db, account_id, "vat_exemption", {
                            "amount": exemption_amt,
                            "date": close_dt,
                            "source_model": "vat_exemption",
                            "source_id": period_hash(period, "exemption"),
                        })
                        result_lines.append(f"增值税减免结转: {exemption_amt} → 营业外收入")
                        logger.info(f"月结 {period} 增值税减免结转: {exemption_amt}")
                elif exemption_closed and vat_result.is_at_or_above_threshold:
                    result_lines.append(
                        "警告：季度销售额已达到起征点，但已存在增值税减免结转凭证，请核对并冲回"
                    )
        else:
            out_d, out_c = sn.biz_dc("222101", period_start, close_dt)
            output_vat = out_c - out_d
            in_d, in_c = sn.biz_dc("222102", period_start, close_dt)
            input_vat = in_d - in_c

            prev_input_end = period_start - timedelta(seconds=1)
            prev_input_total = sn.bal_at("222102", prev_input_end)
            prev_output_total = sn.crd_at("222101", prev_input_end)
            carry_forward_l1 = max(prev_input_total - prev_output_total, Decimal("0"))

            curr_vat = max(output_vat - carry_forward_l1 - input_vat, Decimal("0"))

            if curr_vat > Decimal("0"):
                vat_xfer_exists = sn.move_exists("vat_transfer_out", period_start, close_dt)
                if not vat_xfer_exists:
                    post_journal(self.db, account_id, "vat_transfer_out", {
                        "amount": curr_vat,
                        "date": close_dt,
                        "source_model": "vat_transfer_out",
                        "source_id": period_hash(period, "vat_xfer"),
                    })
                    logger.info(f"月结 {period} 转出未交增值税: {curr_vat}")

        # ── 所得税计算（委托 IncomeTaxEngine）──
        from engine_income_tax import IncomeTaxEngine
        r = IncomeTaxEngine(self.db).calculate(account_id, period)

        rate_info = r.trace.get("rate", {})
        reason = rate_info.get("reason", "")
        reduction = rate_info.get("reduction", "")
        if reason:
            result_lines.append(reason)
        if reduction:
            result_lines.append(f"所得税减免: {reduction}")

        if r.tax_rate_l2 > 0 and r.delta_l2 != 0:
            if prior_year:
                self._post_prior_year_income_tax(
                    account_id, period, close_dt, abs(r.delta_l2),
                    target=r.tax_payable_l2,
                    reverse=r.delta_l2 < Decimal("0"),
                    ledger_id=ledger.id,
                )
                if r.delta_l2 > Decimal("0"):
                    result_lines.append(f"以前年度所得税: +{r.delta_l2}")
                    logger.info(f"月结 {period} 补提以前年度所得税: +{r.delta_l2}")
                else:
                    result_lines.append(f"以前年度所得税: -{abs(r.delta_l2)} (冲回)")
                    logger.info(f"月结 {period} 冲回以前年度所得税: {abs(r.delta_l2)}")
            elif r.delta_l2 > Decimal("0"):
                post_journal(self.db, account_id, "tax_income", {
                    "amount": r.delta_l2,
                    "date": close_dt,
                    "source_model": "tax_income",
                    "source_id": period_hash(period, "income"),
                })
                result_lines.append(f"所得税: +{r.delta_l2}")
                logger.info(f"月结 {period} 计提所得税: +{r.delta_l2}")
            else:
                post_journal(self.db, account_id, "tax_income_reversal", {
                    "amount": abs(r.delta_l2),
                    "date": close_dt,
                    "source_model": "tax_income_reversal",
                    "source_id": period_hash(period, "income_rev"),
                })
                result_lines.append(f"所得税: -{abs(r.delta_l2)} (冲回)")
                logger.info(f"月结 {period} 冲回所得税: {abs(r.delta_l2)}")

        return {
            "status": "ok",
            "period": period,
            "is_prior_year": prior_year,
            "curr_vat": float(curr_vat),
            "cumulative_profit": float(r.profit_l2),
            "target_income_tax": float(r.tax_payable_l2),
            "posted_income_tax": float(r.posted_l2),
            "lines": result_lines,
        }

    def _post_prior_year_income_tax(self, account_id: int, period: str,
                                    close_dt, amount: Decimal, target: Decimal,
                                    reverse: bool, ledger_id: int) -> None:
        """以前年度所得税补提/冲回：先过 6901，再结转 3004 未分配利润。

        补提：借 6901 / 贷 222105；借 3004 / 贷 6901。
        冲回：借 222105 / 贷 6901；借 6901 / 贷 3004。

        source_id 带「目标税额:本次差额:同属期同方向已生成次数」：同一状态重复执行
        保持幂等；冲回后再次补提同一差额时次数递增，不会命中已冲红的旧凭证。
        """
        period_start, _ = parse_period(period)
        sequence = self.db.query(AccountMove).filter(
            AccountMove.ledger_id == ledger_id,
            AccountMove.source_model == ('tax_income_prior_year_reversal' if reverse
                                         else 'tax_income_prior_year'),
            AccountMove.date_l1 >= period_start.date(),
            AccountMove.date_l1 <= close_dt,
        ).count()
        suffix = (f"{target.quantize(Q2)}:{amount.quantize(Q2)}:{sequence}")
        if reverse:
            accrual_type = "tax_income_prior_year_reversal"
            close_type = "tax_income_prior_year_close_reversal"
            accrual_sid = period_hash(period, f"income_prior_rev:{suffix}")
            close_sid = period_hash(period, f"income_prior_close_rev:{suffix}")
        else:
            accrual_type = "tax_income_prior_year"
            close_type = "tax_income_prior_year_close"
            accrual_sid = period_hash(period, f"income_prior:{suffix}")
            close_sid = period_hash(period, f"income_prior_close:{suffix}")

        post_journal(self.db, account_id, accrual_type, {
            "amount": amount,
            "date": close_dt,
            "source_model": accrual_type,
            "source_id": accrual_sid,
        })
        post_journal(self.db, account_id, close_type, {
            "amount": amount,
            "date": close_dt,
            "source_model": close_type,
            "source_id": close_sid,
        })
