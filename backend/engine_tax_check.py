"""税务核对引擎 — 6 项账表核对，月结后自动联动

核对基准（project_memory「发票是真相源」原则）：
  - 核对项 1/2/3（销售额/销项税/进项税）：从发票表取数，发票是 L1 外部输入真相源
  - 核对项 4/6a（未交增值税/附加税计税依据）：总账余额，资产负债表科目月结不结转
  - 核对项 5/6b（所得税/附加税金额）：总账 pnl_dc，排除 period_close/year_close 结转分录
  - 损益核对：利润表 gross_profit_total

期间粒度：按纳税人类型自动切换
  - 小规模纳税人：按季度（增值税按季申报），period=YYYY-MM → 取当季发票
  - 一般纳税人：按月，period=YYYY-MM → 取当月发票
"""

import logging
from decimal import Decimal
from datetime import datetime, timedelta
from typing import Dict, List, Optional

from sqlalchemy.orm import Session

from models_finance import Ledger, VATDeclaration
from crud.finance._snapshot import LedgerSnapshot
from crud.finance.tax_declarations import (
    aggregate_vat_invoices, resolve_declaration_periods,
)
from services.vat_periods import resolve_vat_period, is_legacy_period
from utils import _d, Q2
from utils.period import parse_period
from account_codes import INCOME_TAX_EXPENSE, TAXES_AND_SURCHARGES_EXPENSE, VAT_UNPAID, VAT_UNPAID_TRANSFER

logger = logging.getLogger("inventory")


class TaxCheckEngine:

    def __init__(self, db: Session, account_id: int):
        self.db = db
        self.account_id = account_id
        import models
        self.account = db.query(models.Account).filter(models.Account.id == account_id).first()
        self.ledger = self.account and db.query(Ledger).filter(Ledger.code == self.account.code).first()
        self.warnings: List[str] = []

    def _resolve_invoice_period(self, period: str):
        """按核对月所属申报属期的身份区间取发票范围（左闭右开）。

        核对月先归入一个月度或季度申报，再取该申报的完整身份区间：
        2026-06 一般纳税人取 [6/17, 7/1)，小规模 2026-Q2 取 [4/1, 6/17)。
        同一属期身份多次切换时由 resolve_vat_period 明确报错，不合并两段。
        """
        vat_period, _ = resolve_declaration_periods(self.db, self.account_id, period)
        resolved = resolve_vat_period(self.db, self.account_id, vat_period)
        return resolved["start_at"], resolved["end_at"]

    def execute(self, period: str, declared: Optional[Dict] = None) -> Dict:
        declared_source = "manual" if declared else "snapshot"
        if not declared:
            from crud.finance.tax_declarations import load_declared_values
            declared = load_declared_values(self.db, self.account_id, period)
        declared = declared or {}
        self.warnings = []
        if declared_source == "snapshot":
            vat_period, _ = resolve_declaration_periods(self.db, self.account_id, period)
            vat_snapshot = self.db.query(VATDeclaration).filter(
                VATDeclaration.account_id == self.account_id,
                VATDeclaration.period == vat_period,
            ).first()
            if vat_snapshot is not None and is_legacy_period(
                    self.db, self.account_id, vat_snapshot):
                self.warnings.append(
                    "已保存的增值税申报快照区间与当前身份边界不一致；旧口径快照不参与核对")
                for key in ("sales", "output_vat", "input_vat",
                            "unpaid_vat", "vat_payable_l1"):
                    declared.pop(key, None)
        start_dt, end_dt = parse_period(period)
        checks = []

        sn = LedgerSnapshot(self.db, self.account_id, bs_cutoff=end_dt, period_start=start_dt, period_end=end_dt)

        # ── 发票汇总（核对项 1/2/3 的数据源）──
        # 发票是 L1 外部输入真相源，红字发票金额为负，汇总时自动抵消（等效于扣减退货冲红）
        inv_start, inv_end_exclusive = self._resolve_invoice_period(period)
        agg = aggregate_vat_invoices(self.db, self.account_id, inv_start, inv_end_exclusive)

        # ── 1. 销售额: 申报 vs 销项发票不含税金额合计 ──
        # 发票真相源：红字发票金额为负，汇总时自动抵消（等效于扣减退货冲红）
        invoice_end = inv_end_exclusive - timedelta(days=1)
        checks.append(self._ck("sales", "销售额", declared.get("sales"),
                               agg["output_total"], inv_start, invoice_end,
                               "销项发票不含税金额合计；不等同于所有已交付业务的营业收入"))

        # ── 2. 销项税额: 申报 vs 销项发票税额合计 ──
        checks.append(self._ck("output_vat", "销项税额", declared.get("output_vat"),
                               agg["output_tax_l1"], inv_start, invoice_end, "销项发票票面税额合计"))

        # ── 3. 进项税额: 申报 vs 进项发票税额合计（仅一般纳税人已认证专票）──
        checks.append(self._ck("input_vat", "进项税额", declared.get("input_vat"),
                               agg["input_tax_l1"], inv_start, invoice_end,
                               "现有发票汇总口径：本属期开具、已认证的专票；仅一般纳税人计入，不代表跨期开票的全部可抵扣额"))

        # ── 4. 未交增值税: 申报"应补税额" vs 222107 贷方余额 ──
        # 资产负债表科目，月结不结转，总账余额是正确数据源
        b4 = sn.crd(VAT_UNPAID)
        checks.append(self._ck("unpaid_vat", "未交增值税", declared.get("unpaid_vat"),
                               b4, start_dt, end_dt,
                               "截至月末222107贷方余额；是累计余额，不直接等同于本期应补税额", needs_ledger=True))

        # ── 5. 所得税: 申报 vs 6801 借方发生额（排除月结结转）──
        # pnl_dc 排除 period_close/year_close，避免结转分录抵消实际计提额
        b5, b5c = sn.pnl_dc(INCOME_TAX_EXPENSE, start_dt, end_dt)
        checks.append(self._ck("income_tax", "所得税费用", declared.get("income_tax"),
                               b5 - b5c, start_dt, end_dt,
                               "本月6801净借方发生额，排除损益结转；不是累计所得税、已预缴税额或本期应补税额", needs_ledger=True))

        # ── 6. 附加税: 申报计税依据 vs 222106借方, 申报附加税 vs 6403借方 ──
        # 222106 是资产负债表科目（转出未交增值税），月结不结转，用 per_dc
        b6a, _ = sn.per_dc(VAT_UNPAID_TRANSFER, start_dt, end_dt)
        # 6403 是损益类科目，月结会结转，用 pnl_dc 排除结转分录
        b6b, b6c = sn.pnl_dc(TAXES_AND_SURCHARGES_EXPENSE, start_dt, end_dt)
        checks.append(self._ck("vat_payable_l1", "附加税-计税依据(转出未交增值税)",
                               declared.get("vat_payable_l1"),
                               b6a, start_dt, end_dt,
                               "本月222106借方发生额；按现有转出未交增值税口径核对", needs_ledger=True))
        checks.append(self._ck("surcharge", "附加税-金额(税金及附加)",
                               declared.get("surcharge"),
                               b6b - b6c, start_dt, end_dt,
                               "本月6403净借方发生额，排除损益结转；包括该科目记录的税金及附加", needs_ledger=True))

        # ── 损益核对: 申报"利润总额" vs 利润表 ──
        from crud.finance import generate_income_statement
        ist = generate_income_statement(self.db, self.account_id,
                                        start_dt.strftime("%Y-%m-%d"),
                                        end_dt.strftime("%Y-%m-%d"))
        checks.append(self._ck("gross_profit", "利润总额", declared.get("gross_profit"),
                               ist["gross_profit_total"], start_dt, end_dt,
                               "本月利润表利润总额，不是本年累计金额", needs_ledger=True))

        invoice_lines = []
        for inv in agg["out_invoices"]:
            invoice_lines.append({
                "direction": "out",
                "invoice_no": inv.invoice_no,
                "issue_date": inv.issue_date_l1.strftime("%Y-%m-%d"),
                "invoice_type": getattr(inv.invoice_type, "value", str(inv.invoice_type)),
                "amount_without_tax_exact": str(_d(inv.amount_without_tax_l1).quantize(Q2)),
                "tax_amount_exact": str(_d(inv.tax_amount_l1).quantize(Q2)),
            })
        # 进项明细只列计入抵扣的：一般纳税人且已认证的专用发票，与汇总口径一致
        for inv in agg["in_invoices"]:
            if getattr(inv.invoice_type, "value", str(inv.invoice_type)) != "special":
                continue
            if getattr(inv.certification_status_l3, "value", str(inv.certification_status_l3)) != "certified":
                continue
            invoice_lines.append({
                "direction": "in",
                "invoice_no": inv.invoice_no,
                "issue_date": inv.issue_date_l1.strftime("%Y-%m-%d"),
                "invoice_type": "special",
                "amount_without_tax_exact": str(_d(inv.amount_without_tax_l1).quantize(Q2)),
                "tax_amount_exact": str(_d(inv.tax_amount_l1).quantize(Q2)),
            })

        return {
            "period": period,
            "period_start": start_dt.strftime("%Y-%m-%d"),
            "period_end": end_dt.strftime("%Y-%m-%d"),
            "declared_source": declared_source,
            "checks": checks,
            "invoice_lines": invoice_lines,
            "income_tax_summary": self._income_tax_summary(period),
            "declaration_status": self._declaration_status(period),
            "all_passed": all(c["passed"] for c in checks),
            "warnings": self.warnings,
        }

    def _income_tax_summary(self, period: str) -> Dict:
        """所得税三额分离：系统测算 / 实际申报 / 实际缴款。"""
        summary = {
            "system_estimated_tax_payable": None,
            "declared_tax_payable": None,
            "declared_prepaid_cumulative": None,
            "declared_tax_supplement": None,
            "paid_amount": Decimal("0.00"),
            "diff_system_vs_declared": None,
            "diff_declared_vs_paid": None,
        }
        year, month = int(period[:4]), int(period[5:7])
        quarter = (month - 1) // 3 + 1
        from crud.finance.tax_declarations import (
            generate_income_tax_prepayment, resolve_declaration_periods,
            tax_paid_amount,
        )
        from models_finance import IncomeTaxDeclaration

        if self.ledger:
            try:
                estimate = generate_income_tax_prepayment(self.db, self.account_id, year, quarter)
                summary["system_estimated_tax_payable"] = _d(
                    estimate["actual_tax_payable"]).quantize(Q2)
            except Exception:
                logger.exception("income tax estimate failed for account=%s period=%s",
                                 self.account_id, period)

        _, income_period = resolve_declaration_periods(self.db, self.account_id, period)
        declaration = self.db.query(IncomeTaxDeclaration).filter(
            IncomeTaxDeclaration.account_id == self.account_id,
            IncomeTaxDeclaration.period == income_period,
        ).first()
        if declaration:
            summary["declared_tax_payable"] = _d(declaration.actual_tax_payable_l1).quantize(Q2)
            summary["declared_prepaid_cumulative"] = _d(
                declaration.declared_prepaid_cumulative_l1).quantize(Q2)
            summary["declared_tax_supplement"] = _d(declaration.tax_supplement_l1).quantize(Q2)

        paid = tax_paid_amount(self.db, self.account_id, "income_tax", income_period)
        summary["paid_amount"] = paid.quantize(Q2)

        if summary["system_estimated_tax_payable"] is not None and summary["declared_tax_payable"] is not None:
            summary["diff_system_vs_declared"] = (
                summary["system_estimated_tax_payable"] - summary["declared_tax_payable"]).quantize(Q2)
        if summary["declared_tax_supplement"] is not None:
            summary["diff_declared_vs_paid"] = (
                summary["declared_tax_supplement"] - summary["paid_amount"]).quantize(Q2)
        return summary

    def _declaration_status(self, period: str) -> List[Dict]:
        """派生增值税/附加税/企业所得税的申报-缴款状态。"""
        from crud.finance.tax_declarations import derive_tax_status, resolve_declaration_periods
        vat_period, income_period = resolve_declaration_periods(self.db, self.account_id, period)
        rows = [
            derive_tax_status(self.db, self.account_id, "vat", vat_period),
            derive_tax_status(self.db, self.account_id, "surcharge", vat_period),
            derive_tax_status(self.db, self.account_id, "income_tax", income_period),
        ]
        return rows

    def _ck(self, key: str, name: str, declared, book: Decimal,
            start: datetime, end: datetime, basis: str, needs_ledger=False) -> dict:
        book_value = None if needs_ledger and not self.ledger else _d(book).quantize(Q2)
        declared_value = None if declared is None else Decimal(str(declared)).quantize(Q2)
        diff = None if book_value is None or declared_value is None else declared_value - book_value
        passed = diff is not None and abs(diff) <= Q2
        if book_value is None:
            reason = "缺少会计账簿，不能把未知账面金额当作0；请先完成账簿初始化"
        elif declared_value is None:
            reason = "缺失申报数据：未填写外部金额；确认金额后填写，确认无金额时填0"
        elif passed:
            reason = "所列口径金额一致（差额不超过0.01元）"
        else:
            reason = "外部金额与所列系统口径存在差异，请按来源和期间逐项核实"
        if not passed:
            self.warnings.append(f"{name}：{reason}" + (f"，差额{diff}元" if diff is not None else ""))
        return {
            "key": key, "name": name, "basis": basis,
            "period_start": start.strftime("%Y-%m-%d"), "period_end": end.strftime("%Y-%m-%d"),
            # 旧数值字段保留兼容；展示和助手计算使用精确十进制文本，避免大金额丢分。
            "book_exact": None if book_value is None else str(book_value),
            "declared_exact": None if declared_value is None else str(declared_value),
            "diff_exact": None if diff is None else str(diff),
            "declared": None if declared_value is None else float(declared_value),
            "book": None if book_value is None else float(book_value),
            "diff": None if diff is None else float(diff), "passed": passed,
            "status": "no_data" if diff is None else ("ok" if passed else "mismatch"),
            "reason": reason,
        }
