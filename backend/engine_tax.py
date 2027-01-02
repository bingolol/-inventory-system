"""月结核心税务计算与凭证生成引擎

按需结账，账表同源。补充结账支持历史月份，跨期冲回所得税。
"""

from services.tax_declaration_versions import active_version
import logging
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from typing import Dict, Optional

from sqlalchemy.orm import Session

from accounting_engine import is_prior_year_period
from enums import TaxpayerType, VatFilingCycle
from models import TaxpayerTypeHistory
from models_finance import AccountMove
from finance_integration import post_journal
from services.taxpayer_history import identity_segments, resolve_identity_record
from services.period_voucher_source import require_period_row, invalid
from services.accounting_periods import get_period_row
from utils import _d, Q2
from utils.period import (is_quarter_end_month, parse_period, period_hash, quarter_bounds,
                          quarter_of_date)
from crud.finance._snapshot import LedgerSnapshot
from crud.finance.tax_declarations import aggregate_vat_invoices
from lineage import reads
from policy.entity_profile import build_profile
from policy.taxpayer_context import vat_filing_cycle_for_type
from services.vat_periods import check_monthly_exemption_history, require_cycle_evidence
from policy.policy_engine import calculate_vat as policy_vat
from policy.vat_facts import ordinary_exemption_transfer_amount, resolve_small_scale_vat_policy
from account_codes import VAT_INPUT, VAT_OUTPUT
from operation_result import EntityType

logger = logging.getLogger("inventory")


class TaxAccrualEngine:

    def __init__(self, db: Session):
        self.db = db

    @reads(TaxpayerTypeHistory.taxpayer_type_l3)
    def execute(self, account_id: int, period: str,
                is_prior_year: Optional[bool] = None, *,
                account_period_id: int | None = None) -> Dict:
        period_start, close_dt = parse_period(period)
        # 直接补提历史属期时按业务日期自动判定；月结/补结账调用方必须显式传 False，
        # 避免次年 1 月补结 12 月时把当年所得税误记入 6901。
        prior_year = (is_prior_year if is_prior_year is not None
                      else is_prior_year_period(period_start.date()))

        import models
        account = self.db.query(models.Account).filter(
            models.Account.id == account_id
        ).first()
        from finance_integration import get_existing_ledger
        ledger = get_existing_ledger(self.db, account_id) if account else None
        if not ledger:
            return {"status": "error", "msg": "总账未初始化"}

        # This legacy internal entry cannot infer or create a period identity.
        source_period = require_period_row(self.db, ledger.id, account_period_id, period)
        if get_period_row(self.db, ledger.id, period) is not source_period:
            raise invalid("明确期间ID不属于唯一实际会计期间")
        if source_period.state != "open" or source_period.cost_closed or source_period.profit_closed:
            raise invalid("税务计提须真实开放期间，不能直接补写已关月份")

        # ── 所得税计算 + 资格待核闸门（第一道，必须在任何凭证之前）──
        # 小微资格待核且测算差额非零时整体失败：转出未交增值税、减免结转、
        # 计提/冲回都不发生（月结命令层在折旧/摊销之前还有第二道同闸门兜底）。
        from engine_income_tax import IncomeTaxEngine, assert_income_tax_postable
        r = IncomeTaxEngine(self.db).calculate(account_id, period)
        assert_income_tax_postable(r, period)

        vat_plan=self.prepare_vat(account_id,period)
        curr_vat=vat_plan['curr_vat']
        result_lines=list(vat_plan['lines'])
        for effect in vat_plan['effects']:
            post_journal(self.db,account_id,effect['source_type'],
                         {**effect['source'], 'account_period_id': source_period.id},force=effect['force'])

        if not prior_year:
            income=self.prepare_current_income_tax(account_id,period)
            for effect in income['effects']:
                post_journal(self.db,account_id,effect['source_type'],
                             {**effect['source'], 'account_period_id': source_period.id},force=effect['force'])
            return {'status':'ok','period':period,'is_prior_year':False,'curr_vat':float(curr_vat),
                    **{key:value for key,value in income.items() if key not in ('effects','lines')},
                    'lines':result_lines+income['lines']}

        # ── 所得税重算：增值税减免结转已入账（贷记 6301 营业外收入），
        # 税基必须与利润表利润总额同口径；重算后再过一次资格闸门。
        # 首算只用于前置闸门，保证待核时任何凭证都不发生。
        r = IncomeTaxEngine(self.db).calculate(account_id, period)
        assert_income_tax_postable(r, period)

        # ── 所得税回显与计提 ──
        rate_info = r.trace.get("rate", {})
        reason = rate_info.get("reason", "")
        reduction = rate_info.get("reduction", "")
        if reason:
            result_lines.append(reason)
        if reduction:
            result_lines.append(f"所得税减免: {reduction}")

        # 计提/冲回只由「资格可过账（上面 assert_income_tax_postable 已校验）+
        # 差额非零」决定：亏损月份目标税额就是 0、税率也为 0，拿税率当记账前提
        # 会把「累计亏损要冲回旧计提」整段跳过，累计计提永远收敛不到目标。
        if r.delta_l2 != 0:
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

        return {
            "status": "ok",
            "period": period,
            "is_prior_year": prior_year,
            "curr_vat": float(curr_vat),
            "cumulative_profit": float(r.profit_l2),
            "target_income_tax": float(r.tax_payable_l2),
            "income_tax_unconfirmed": r.small_micro_unconfirmed,
            "income_tax_note": r.small_micro_reduction_item,
            "posted_income_tax": float(r.posted_l2),
            "lines": result_lines,
        }

    @reads(TaxpayerTypeHistory.taxpayer_type_l3)
    def prepare_vat(self,account_id:int,period:str)->dict:
        """The existing VAT formula, now pure; actual posting is a scoped child."""
        import models
        from finance_integration import get_existing_ledger
        from errors import BusinessError,ErrorCode
        from engine_income_tax import IncomeTaxEngine,assert_income_tax_postable
        period_start,close_dt=parse_period(period)
        account=self.db.query(models.Account).filter_by(id=account_id).one_or_none()
        ledger=get_existing_ledger(self.db,account_id) if account else None
        if ledger is None:
            raise BusinessError(code=ErrorCode.LEDGER_NOT_INITIALIZED)
        assert_income_tax_postable(IncomeTaxEngine(self.db).calculate(account_id,period),period)
        effects=[]
        def emit(source_type,source,force=False):
            effects.append({'source_type':source_type,'source':source,'force':force})
        sn = LedgerSnapshot(self.db, account_id, bs_cutoff=close_dt, period_start=period_start, period_end=close_dt)

        result_lines = []

        # ── VAT 计算（按身份段切窗，逐段用各自身份汇总后相加）──
        quarter = quarter_of_date(period_start)
        quarter_start, quarter_end_exclusive = quarter_bounds(period_start.year, quarter)
        quarter_to_date_end = min(quarter_end_exclusive, close_dt + timedelta(seconds=1))
        month_end_exclusive = close_dt + timedelta(seconds=1)

        segments = identity_segments(
            self.db, account, quarter_start.date(), quarter_end_exclusive.date())
        if not segments:
            # 整季早于身份基线：交给解析器报 before_baseline，不能当作 0 税放行
            resolve_identity_record(self.db, account, period_start.date())

        small_parts = []
        cycle = VatFilingCycle.QUARTERLY
        # 一般身份不会触发个体小规模周期的必填闸；本月或季内小规模段才读取。
        require_cycle_evidence(self.db, account_id, period_start.date(), month_end_exclusive.date())
        if any(segment.taxpayer_type == TaxpayerType.SMALL_SCALE
               and segment.start < month_end_exclusive.date() for segment in segments):
            cycle = vat_filing_cycle_for_type(account, TaxpayerType.SMALL_SCALE)
        small_cycle_start = period_start if cycle == VatFilingCycle.MONTHLY else quarter_start
        general_vat = Decimal("0")
        for segment in segments:
            segment_start = datetime.combine(segment.start, datetime.min.time())
            segment_end = datetime.combine(segment.end_exclusive, datetime.min.time())
            if segment.taxpayer_type == TaxpayerType.SMALL_SCALE:
                # 小规模按核定月/季累计到月末：身份切换只取实际小规模区间
                window_start = max(segment_start, small_cycle_start)
                window_end = min(segment_end, quarter_to_date_end)
                if window_start >= window_end:
                    continue
                segment_profile = build_profile(
                    account, window_start.date(),
                    vat_type_override=TaxpayerType.SMALL_SCALE,
                    surcharge_halved_l3=account.surcharge_halved_l3)
                small_parts.append((window_start, aggregate_vat_invoices(
                    self.db, account_id, window_start, window_end,
                    account=account, profile=segment_profile,
                )))
            else:
                # 一般纳税人按月申报：只取本月与一般身份段的交集
                window_start = max(segment_start, period_start)
                window_end = min(segment_end, month_end_exclusive)
                if window_start >= window_end:
                    continue
                general_vat += self._general_segment_vat(sn, window_start, window_end)

        curr_vat = general_vat
        if small_parts:
            curr_vat += self._small_scale_vat(
                account, account_id, period, period_start, close_dt, sn,
                small_parts, result_lines, cycle, emit)

        if general_vat > Decimal("0"):
            vat_xfer_exists = sn.move_exists(EntityType.VAT_TRANSFER_OUT.value, period_start, close_dt)
            if not vat_xfer_exists:
                emit(EntityType.VAT_TRANSFER_OUT.value, {
                    "amount": general_vat,
                    "date": close_dt,
                    "source_model": EntityType.VAT_TRANSFER_OUT.value,
                    "source_id": period_hash(period, "vat_xfer"),
                })

        return {'curr_vat':curr_vat,'lines':result_lines,'effects':effects}

    def prepare_current_income_tax(self,account_id:int,period:str)->dict:
        """After all applicable VAT/asset effects, use the same real CIT result and source sequence."""
        from engine_income_tax import IncomeTaxEngine,assert_income_tax_postable
        from finance_integration import get_existing_ledger
        from errors import BusinessError,ErrorCode
        ledger=get_existing_ledger(self.db,account_id)
        if ledger is None:raise BusinessError(code=ErrorCode.LEDGER_NOT_INITIALIZED)
        actual=IncomeTaxEngine(self.db).calculate(account_id,period)
        assert_income_tax_postable(actual,period)
        start,end=parse_period(period)
        effect=None
        if actual.delta_l2!=0:
            reverse=actual.delta_l2<Decimal('0')
            kind=EntityType.TAX_INCOME_REVERSAL.value if reverse else EntityType.TAX_INCOME.value
            amount=abs(actual.delta_l2)
            effect={'source_type':kind,'source':{'amount':amount,'date':end,'source_model':kind,
                'source_id':self._current_year_income_source_id(ledger.id,period,start,end,
                    target=actual.tax_payable_l2,amount=amount,reverse=reverse)},'force':False}
        lines=[]
        info=actual.trace.get('rate',{})
        if info.get('reason'):lines.append(info['reason'])
        if info.get('reduction'):lines.append(f"所得税减免: {info['reduction']}")
        if effect:
            lines.append(f"所得税: {'-' if actual.delta_l2<0 else '+'}{abs(actual.delta_l2)}"+(' (冲回)' if actual.delta_l2<0 else ''))
        return {'effects':[effect] if effect else [],'lines':lines,'cumulative_profit':float(actual.profit_l2),
                'target_income_tax':float(actual.tax_payable_l2),'income_tax_unconfirmed':actual.small_micro_unconfirmed,
                'income_tax_note':actual.small_micro_reduction_item,'posted_income_tax':float(actual.posted_l2)}

    @staticmethod
    def _general_segment_vat(sn: LedgerSnapshot, start: datetime,
                             end_exclusive: datetime) -> Decimal:
        """一般纳税人段内增值税：段内销项 − 期初留抵 − 段内进项，不跨身份取数。"""
        end = end_exclusive - timedelta(seconds=1)
        out_d, out_c = sn.biz_dc(VAT_OUTPUT, start, end)
        in_d, in_c = sn.biz_dc(VAT_INPUT, start, end)
        from crud.finance.tax_declarations import opening_vat_credit
        carry_forward = opening_vat_credit(sn, start)
        return max((out_c - out_d) - carry_forward - (in_d - in_c), Decimal("0"))

    def _small_scale_vat(self, account, account_id: int, period: str,
                         period_start: datetime, close_dt: datetime,
                         sn: LedgerSnapshot, parts: list, result_lines: list, cycle: str, emit) -> Decimal:
        """小规模按核定属期汇总，属期末月结处理免税结转。"""
        first_start = parts[0][0]
        totals = {
            key: sum((agg[key] for _, agg in parts), Decimal("0"))
            for key in ("output_total", "ordinary_revenue", "ordinary_tax_l1",
                        "special_revenue_1pct", "special_revenue_3pct")
        }
        profile = build_profile(
            account, first_start.date(),
            vat_type_override=TaxpayerType.SMALL_SCALE,
            surcharge_halved_l3=account.surcharge_halved_l3)
        policy = resolve_small_scale_vat_policy(first_start.date())
        vat_result = policy_vat(
            profile=profile,
            total_revenue_l1=totals["output_total"],
            ordinary_revenue=totals["ordinary_revenue"],
            special_revenue_1pct=totals["special_revenue_1pct"],
            special_revenue_3pct=totals["special_revenue_3pct"],
            ref_date=first_start.date(),
            filing_cycle=cycle,
        )

        if cycle == VatFilingCycle.MONTHLY:
            # 新月报结转使用独立 source_id；旧季结凭证不得假装是本月合法凭证。
            from models_finance import VATDeclaration
            from utils.period import next_month_start
            from errors import BusinessError, ErrorCode
            sid = period_hash(period, "monthly_exemption")
            target = ordinary_exemption_transfer_amount(
                policy, totals["ordinary_revenue"], totals["ordinary_tax_l1"],
                ordinary_exempt=vat_result.ordinary_exempt)
            active = check_monthly_exemption_history(
                self.db, account_id, period, period_start.date(),
                next_month_start(period_start.date()), target)
            snapshot = self.db.query(VATDeclaration).filter(active_version(VATDeclaration),
                VATDeclaration.account_id == account_id,
                VATDeclaration.period == period,
            ).first()
            if snapshot is not None and _d(snapshot.vat_payable_l1) != vat_result.tax_payable:
                raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={
                    "details": f"{period} 已保存申报与本期测算不一致，请核对后再月结"})
            if not active and target > 0:
                emit(EntityType.VAT_EXEMPTION.value, {
                    "amount": target, "date": close_dt,
                    "source_model": EntityType.VAT_EXEMPTION.value, "source_id": sid,
                }, force=True)
                result_lines.append(f"增值税月度减免结转: {target} → 营业外收入")
            return vat_result.tax_payable

        if is_quarter_end_month(period_start.month):
            exemption_closed = sn.move_exists(EntityType.VAT_EXEMPTION.value, period_start, close_dt)
            if not exemption_closed and not vat_result.is_at_or_above_threshold:
                # 只转出普票实际入账税额，且不超过普票收入×1%，防止科目穿负
                exemption_amt = ordinary_exemption_transfer_amount(
                    policy, totals["ordinary_revenue"], totals["ordinary_tax_l1"],
                    ordinary_exempt=vat_result.ordinary_exempt)
                if exemption_amt > 0:
                    emit(EntityType.VAT_EXEMPTION.value, {
                        "amount": exemption_amt,
                        "date": close_dt,
                        "source_model": EntityType.VAT_EXEMPTION.value,
                        "source_id": period_hash(period, "exemption"),
                    })
                    result_lines.append(f"增值税减免结转: {exemption_amt} → 营业外收入")
            elif exemption_closed and vat_result.is_at_or_above_threshold:
                result_lines.append(
                    "警告：季度销售额已达到起征点，但已存在增值税减免结转凭证，请核对并冲回"
                )
        return vat_result.tax_payable

    def _current_year_income_source_id(self, ledger_id: int, period: str,
                                       period_start, close_dt,
                                       target: Decimal, amount: Decimal,
                                       reverse: bool) -> int:
        """当年所得税计提/冲回差额凭证的幂等 source_id。

        与 _post_prior_year_income_tax 同一后缀方案
        「目标税额:本次差额:同属期同方向已生成次数」：同一状态重复执行 delta 归零
        不进计提分支；差额变化时组成新键入账，累计收敛到目标（G-T4-1：原固定键
        会让同属期第二次同向更正被 post_journal 幂等防御静默吞掉）。
        次数统计含历史人工/级联修正入账的同类型凭证——它们改变序列号，
        恰好避免与旧差额撞键。
        """
        sequence = self.db.query(AccountMove).filter(
            AccountMove.ledger_id == ledger_id,
            AccountMove.source_type == (EntityType.TAX_INCOME_REVERSAL.value if reverse
                                        else EntityType.TAX_INCOME.value),
            AccountMove.date_l1 >= period_start.date(),
            AccountMove.date_l1 <= close_dt,
        ).count()
        suffix = (f"{target.quantize(Q2, rounding=ROUND_HALF_UP)}:"
                  f"{amount.quantize(Q2, rounding=ROUND_HALF_UP)}:{sequence}")
        tag = f"income_rev:{suffix}" if reverse else f"income:{suffix}"
        return period_hash(period, tag)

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
            AccountMove.source_type == (EntityType.TAX_INCOME_PRIOR_YEAR_REVERSAL.value if reverse
                                         else EntityType.TAX_INCOME_PRIOR_YEAR.value),
            AccountMove.date_l1 >= period_start.date(),
            AccountMove.date_l1 <= close_dt,
        ).count()
        suffix = (f"{target.quantize(Q2, rounding=ROUND_HALF_UP)}:{amount.quantize(Q2, rounding=ROUND_HALF_UP)}:{sequence}")
        if reverse:
            accrual_type = EntityType.TAX_INCOME_PRIOR_YEAR_REVERSAL.value
            close_type = EntityType.TAX_INCOME_PRIOR_YEAR_CLOSE_REVERSAL.value
            accrual_sid = period_hash(period, f"income_prior_rev:{suffix}")
            close_sid = period_hash(period, f"income_prior_close_rev:{suffix}")
        else:
            accrual_type = EntityType.TAX_INCOME_PRIOR_YEAR.value
            close_type = EntityType.TAX_INCOME_PRIOR_YEAR_CLOSE.value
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
