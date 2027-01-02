"""税务核对引擎 — 6 项账表核对，月结后自动联动

核对基准（project_memory「发票是真相源」原则）：
  - 核对项 1/2/3（销售额/销项税/进项税）：从发票表取数，发票是 L1 外部输入真相源
  - 核对项 4/6a（未交增值税/附加税计税依据）：总账余额，资产负债表科目月结不结转
  - 核对项 5/6b（所得税/附加税金额）：总账 pnl_dc，排除 period_close/year_close 结转分录
  - 损益核对：利润表 gross_profit_total

期间粒度：按纳税人类型自动切换
  - 小规模纳税人：按核定月/季，period=YYYY-MM → 取所属申报期发票
  - 一般纳税人：按月，period=YYYY-MM → 取当月发票

切换月分段核对（#88，与 #82 declaration-status 两段口径对齐）：
  核对月落在身份切换月内时，按已确认身份段（services.vat_periods.
  declaration_periods_for_window，唯一段切分入口）拆窗，每段各自核对自己的
  销项/进项/账面余额，响应在 segments 里逐段返回一组结果；顶层 checks 与
  invoice_lines 是各段的并集，保证任何一条发票都不被静默丢弃。每段的账面侧
  与发票侧使用同一时间基准（该段窗口，未交增值税等累计余额取该段期末），
  跨段/跨期口径差异由每行 basis 与 period_start/period_end 显式写明。
"""

from services.tax_declaration_versions import active_version
import logging
from decimal import Decimal
from datetime import datetime, timedelta
from typing import Dict, List, Optional

from sqlalchemy.orm import Session

from models_finance import VATDeclaration
from crud.finance._snapshot import LedgerSnapshot
from crud.finance.tax_declarations import (
    aggregate_vat_invoices, load_declared_values_for,
)
from services.vat_periods import (annotate_cycle_status, conflicting_cycle_declarations,
                                  declaration_periods_for_window, is_legacy_period)
from enums import PaymentTaxType, TaxpayerType, VAT_PERIOD_DECLARATION_TAX_TYPES
from utils import _d, Q2
from utils.price import ROUND_HALF_UP
from utils.period import month_period_to_quarter, parse_period, quarter_of_month, validate_period
from account_codes import INCOME_TAX_EXPENSE, TAXES_AND_SURCHARGES_EXPENSE, VAT_UNPAID, VAT_UNPAID_TRANSFER

logger = logging.getLogger("inventory")


class TaxCheckEngine:

    def __init__(self, db: Session, account_id: int):
        self.db = db
        self.account_id = account_id
        import models
        self.account = db.query(models.Account).filter(models.Account.id == account_id).first()
        from finance_integration import get_existing_ledger
        self.ledger = get_existing_ledger(db, account_id) if self.account else None
        self.warnings: List[str] = []

    def _month_windows(self, period: str):
        """核对月的日历窗口（左闭右开 datetime）与其包含的身份段列表。"""
        start_dt, end_dt = parse_period(period)
        month_end_excl = end_dt + timedelta(seconds=1)
        segments = declaration_periods_for_window(
            self.db, self.account_id, start_dt.date(), month_end_excl.date())
        return start_dt, month_end_excl, segments

    def execute(self, period: str, declared: Optional[Dict] = None) -> Dict:
        declared_source = "manual" if declared else "snapshot"
        manual_declared = dict(declared) if declared else None
        self.warnings = []
        start_dt, month_end_excl, segments = self._month_windows(period)

        built = [self._build_segment(start_dt, month_end_excl, resolved,
                                     declared_source, manual_declared)
                 for resolved in segments]

        # 不许静默丢数据：核对月内、按现有口径应计入的发票若没落进任何段窗口，显式提示。
        self._assert_invoices_covered(start_dt, month_end_excl, built)

        all_checks = [row for segment in built for row in segment["checks"]]
        all_lines = [line for segment in built for line in segment["invoice_lines"]]

        return {
            "period": period,
            "period_start": start_dt.strftime("%Y-%m-%d"),
            "period_end": (month_end_excl - timedelta(days=1)).strftime("%Y-%m-%d"),
            "declared_source": declared_source,
            "segments": built,
            "checks": all_checks,
            "invoice_lines": all_lines,
            "income_tax_summary": self._income_tax_summary(period),
            "declaration_status": self._declaration_status(segments),
            "all_passed": bool(all_checks) and all(c["passed"] for c in all_checks),
            "warnings": self.warnings,
        }

    def _build_segment(self, month_start: datetime, month_end_excl: datetime,
                       resolved: Dict, declared_source: str,
                       manual_declared: Optional[Dict]) -> Dict:
        """把一个身份段解析成一个核对分组：发票侧与账面侧同用该段窗口。"""
        taxpayer_type = resolved["taxpayer_type"]
        vat_period = resolved["period"]
        is_quarter = resolved["is_quarter"]
        # 企业所得税预缴始终按季：季度段直接用属期，月度段折算所属季度。
        income_period = vat_period if is_quarter else month_period_to_quarter(vat_period)

        inv_start = resolved["start_at"]
        inv_end_excl = resolved["end_at"]
        invoice_end = inv_end_excl - timedelta(days=1)
        # 账面侧窗口 = 该段窗口与核对月日历的交集：切换月按段拆，非切换月等价于整月/季。
        book_start = max(inv_start, month_start)
        book_end = min(inv_end_excl, month_end_excl) - timedelta(seconds=1)

        agg = aggregate_vat_invoices(self.db, self.account_id, inv_start, inv_end_excl)
        sn = LedgerSnapshot(self.db, self.account_id, bs_cutoff=book_end,
                            period_start=book_start, period_end=book_end)

        declared = self._segment_declared(vat_period, income_period,
                                          declared_source, manual_declared)
        conflicts = conflicting_cycle_declarations(
            self.db, self.account_id, inv_start.date(), inv_end_excl.date())
        if conflicts:
            self.warnings.append(f"{vat_period} 与既存申报 {', '.join(conflicts)} 周期冲突，须核对原始依据")
            for key in ("sales", "output_vat", "input_vat", "unpaid_vat", "vat_payable_l1", "surcharge"):
                declared.pop(key, None)

        checks = []
        # ── 1/2/3 发票侧：销项不含税/销项税/进项税，取该段窗口内的发票 ──
        checks.append(self._ck("sales", "销售额", declared.get("sales"),
                               agg["output_total"], inv_start, invoice_end,
                               "销项发票不含税金额 + 无票销售不含税收入；不含税合计口径，"
                               "不等同于所有已交付业务的营业收入",
                               taxpayer_type))
        if taxpayer_type == TaxpayerType.GENERAL:
            checks.append(self._ck("output_vat", "销项税额", declared.get("output_vat"),
                                   agg["output_tax_l1"], inv_start, invoice_end,
                                   "销项发票票面税额 + 无票销售按征收率分离的销项税额合计",
                                   taxpayer_type))
        else:
            # 小规模：普票可结转免税，普票与无票销售不进核对基数，仅专票票面税额参核。
            # 外部对照与一般纳税人共用 output_vat 单字段，按身份段各取各的口径；
            # 申报快照的专票拆分由 load_declared_values_for 归一化到该键，存量为空时不返回键（no_data）。
            special_tax_total = agg["special_tax_1pct"] + agg["special_tax_3pct"]
            checks.append(self._ck("output_vat", "销项税额", declared.get("output_vat"),
                                   special_tax_total, inv_start, invoice_end,
                                   "小规模仅专票票面税额参与核对，普票与无票销售不进基数（普票可结转免税）",
                                   taxpayer_type))
        checks.append(self._ck("input_vat", "进项税额", declared.get("input_vat"),
                               agg["input_tax_l1"], inv_start, invoice_end,
                               "现有发票汇总口径：本属期开具、已认证的专票；仅一般纳税人计入，不代表跨期开票的全部可抵扣额",
                               taxpayer_type))
        # ── 4 未交增值税：222107 贷方余额（累计余额，取该段期末）──
        checks.append(self._ck("unpaid_vat", "未交增值税", declared.get("unpaid_vat"),
                               sn.crd(VAT_UNPAID), book_start, book_end,
                               "截至该段期末222107贷方余额；是累计余额，不直接等同于本期应补税额",
                               taxpayer_type, needs_ledger=True))
        # ── 5 所得税：6801 借方净发生额（排除损益结转），取该段窗口 ──
        b5, b5c = sn.pnl_dc(INCOME_TAX_EXPENSE, book_start, book_end)
        checks.append(self._ck("income_tax", "所得税费用", declared.get("income_tax"),
                               b5 - b5c, book_start, book_end,
                               "该段6801净借方发生额，排除损益结转；不是累计所得税、已预缴税额或本期应补税额",
                               taxpayer_type, needs_ledger=True))
        # ── 6 附加税：计税依据取 222106 借方；金额取 6403 净借方 ──
        b6a, _ = sn.per_dc(VAT_UNPAID_TRANSFER, book_start, book_end)
        b6b, b6c = sn.pnl_dc(TAXES_AND_SURCHARGES_EXPENSE, book_start, book_end)
        checks.append(self._ck("vat_payable_l1", "附加税-计税依据(转出未交增值税)",
                               declared.get("vat_payable_l1"), b6a, book_start, book_end,
                               "该段222106借方发生额；按现有转出未交增值税口径核对",
                               taxpayer_type, needs_ledger=True))
        checks.append(self._ck("surcharge", "附加税-金额(税金及附加)",
                               declared.get("surcharge"), b6b - b6c, book_start, book_end,
                               "该段6403净借方发生额，排除损益结转；包括该科目记录的税金及附加",
                               taxpayer_type, needs_ledger=True))
        # ── 损益核对：利润总额（利润表），取该段窗口 ──
        from services.report_statements import read_income_statement
        ist = read_income_statement(self.db, self.account_id,
                                    book_start.strftime("%Y-%m-%d"),
                                    book_end.strftime("%Y-%m-%d"),
                                    require_ledger=False)
        checks.append(self._ck("gross_profit", "利润总额", declared.get("gross_profit"),
                               ist["gross_profit_total"], book_start, book_end,
                               "该段利润表利润总额，不是本年累计金额",
                               taxpayer_type, needs_ledger=True))

        invoice_lines = self._segment_invoice_lines(agg, taxpayer_type)

        return {
            "period": vat_period,
            "taxpayer_type": taxpayer_type,
            "is_quarter": is_quarter,
            "invoice_period_start": inv_start.strftime("%Y-%m-%d"),
            "invoice_period_end": invoice_end.strftime("%Y-%m-%d"),
            "book_period_start": book_start.strftime("%Y-%m-%d"),
            "book_period_end": book_end.strftime("%Y-%m-%d"),
            "checks": checks,
            "invoice_lines": invoice_lines,
        }

    def _segment_declared(self, vat_period: str, income_period: str,
                          declared_source: str, manual_declared: Optional[Dict]) -> Dict:
        """取该段的外部对照金额：手工录入沿用整月所填；快照按该段属期各取各的。"""
        if declared_source == "manual":
            return dict(manual_declared or {})
        declared = load_declared_values_for(self.db, self.account_id,
                                            vat_period, income_period)
        vat_snapshot = self.db.query(VATDeclaration).filter(active_version(VATDeclaration),
            VATDeclaration.account_id == self.account_id,
            VATDeclaration.period == vat_period,
        ).first()
        if vat_snapshot is not None and is_legacy_period(
                self.db, self.account_id, vat_snapshot):
            self.warnings.append(
                f"{vat_period}（{vat_snapshot.taxpayer_type}）已保存的增值税申报快照区间"
                "与当前身份边界不一致；旧口径快照不参与核对")
            for key in ("sales", "output_vat", "input_vat",
                        "unpaid_vat", "vat_payable_l1"):
                    declared.pop(key, None)
        return declared

    def _segment_invoice_lines(self, agg: Dict, taxpayer_type: str) -> List[Dict]:
        lines = []
        for inv in agg["out_invoices"]:
            lines.append(self._invoice_line(inv, "out", taxpayer_type,
                                            getattr(inv.invoice_type, "value", str(inv.invoice_type))))
        # 进项明细只列计入抵扣的：一般纳税人且已认证的专用发票，与汇总口径一致
        for inv in agg["in_invoices"]:
            if getattr(inv.invoice_type, "value", str(inv.invoice_type)) != "special":
                continue
            if getattr(inv.certification_status_l3, "value",
                       str(inv.certification_status_l3)) != "certified":
                continue
            lines.append(self._invoice_line(inv, "in", taxpayer_type, "special"))
        return lines

    @staticmethod
    def _invoice_line(inv, direction: str, taxpayer_type: str, invoice_type: str) -> Dict:
        return {
            "direction": direction,
            "invoice_no": inv.invoice_no,
            "issue_date": inv.issue_date_l1.strftime("%Y-%m-%d"),
            "invoice_type": invoice_type,
            "taxpayer_type": taxpayer_type,
            "amount_without_tax_exact": str(_d(inv.amount_without_tax_l1).quantize(Q2, rounding=ROUND_HALF_UP)),
            "tax_amount_exact": str(_d(inv.tax_amount_l1).quantize(Q2, rounding=ROUND_HALF_UP)),
        }

    def _assert_invoices_covered(self, month_start: datetime, month_end_excl: datetime,
                                 built: List[Dict]) -> None:
        """核对月内应计入的发票（销项全部 + 已认证专票）必须落进某一段，否则显式提示。

        段窗口按身份边界天然铺满核对月；这里做确定性护栏：若因身份段解析异常
        导致某张应计入发票没进任何段，绝不静默少算，而是点名提示（#88 判据 2）。
        """
        import models
        from enums import InvoiceDirection, InvoiceType, CertificationStatus
        counted = self.db.query(models.Invoice).filter(
            models.Invoice.account_id == self.account_id,
            models.Invoice.issue_date_l1 >= month_start,
            models.Invoice.issue_date_l1 < month_end_excl,
        ).all()
        covered = {line["invoice_no"] for segment in built
                   for line in segment["invoice_lines"]}
        for inv in counted:
            direction = getattr(inv.direction, "value", str(inv.direction))
            itype = getattr(inv.invoice_type, "value", str(inv.invoice_type))
            cert = getattr(inv.certification_status_l3, "value",
                           str(inv.certification_status_l3))
            should_count = direction == InvoiceDirection.OUT or (
                direction == InvoiceDirection.IN and itype == InvoiceType.SPECIAL
                and cert == CertificationStatus.CERTIFIED)
            if should_count and inv.invoice_no not in covered:
                self.warnings.append(
                    f"发票 {inv.invoice_no}（开票日 "
                    f"{inv.issue_date_l1.strftime('%Y-%m-%d')}）落在核对月内，"
                    "但不属于任何已确认身份段窗口，未纳入核对；请核对纳税人身份历史")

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
        year, month = validate_period(period)
        quarter = quarter_of_month(month)
        from crud.finance.tax_declarations import (
            generate_income_tax_prepayment, resolve_declaration_periods,
            tax_paid_amount,
        )
        from models_finance import IncomeTaxDeclaration

        if self.ledger:
            try:
                estimate = generate_income_tax_prepayment(self.db, self.account_id, year, quarter)
                summary["system_estimated_tax_payable"] = _d(
                    estimate["actual_tax_payable"]).quantize(Q2, rounding=ROUND_HALF_UP)
            except Exception:
                logger.exception("income tax estimate failed for account=%s period=%s",
                                 self.account_id, period)

        _, income_period = resolve_declaration_periods(self.db, self.account_id, period)
        declaration = self.db.query(IncomeTaxDeclaration).filter(active_version(IncomeTaxDeclaration),
            IncomeTaxDeclaration.account_id == self.account_id,
            IncomeTaxDeclaration.period == income_period,
        ).first()
        if declaration:
            # 官方列未录入（新口径缺项）保持 None：不拿 0 或系统测算值顶替缺失官方数，
            # 差异列随 None 保持未知（no_data），缺项标待核由快照口径标注展示。
            if declaration.actual_tax_payable_l1 is not None:
                summary["declared_tax_payable"] = _d(declaration.actual_tax_payable_l1).quantize(Q2, rounding=ROUND_HALF_UP)
            if declaration.declared_prepaid_cumulative_l1 is not None:
                summary["declared_prepaid_cumulative"] = _d(
                    declaration.declared_prepaid_cumulative_l1).quantize(Q2, rounding=ROUND_HALF_UP)
            if declaration.tax_supplement_l1 is not None:
                summary["declared_tax_supplement"] = _d(declaration.tax_supplement_l1).quantize(Q2, rounding=ROUND_HALF_UP)

        paid = tax_paid_amount(self.db, self.account_id, "income_tax", income_period)
        summary["paid_amount"] = paid.quantize(Q2, rounding=ROUND_HALF_UP)

        if summary["system_estimated_tax_payable"] is not None and summary["declared_tax_payable"] is not None:
            summary["diff_system_vs_declared"] = (
                summary["system_estimated_tax_payable"] - summary["declared_tax_payable"]).quantize(Q2, rounding=ROUND_HALF_UP)
        if summary["declared_tax_supplement"] is not None:
            summary["diff_declared_vs_paid"] = (
                summary["declared_tax_supplement"] - summary["paid_amount"]).quantize(Q2, rounding=ROUND_HALF_UP)
        return summary

    def _declaration_status(self, segments: List[Dict]) -> List[Dict]:
        """派生增值税/附加税/企业所得税的申报-缴款状态：按身份段逐段列出。"""
        from crud.finance.tax_declarations import derive_tax_status
        rows = []
        seen_income = set()
        for resolved in segments:
            vat_period = resolved["period"]
            income_period = (vat_period if resolved["is_quarter"]
                             else month_period_to_quarter(vat_period))
            for tax_type in VAT_PERIOD_DECLARATION_TAX_TYPES:
                row = derive_tax_status(self.db, self.account_id, tax_type, vat_period)
                rows.append(annotate_cycle_status(self.db, self.account_id, row, resolved))
            if income_period not in seen_income:
                seen_income.add(income_period)
                rows.append(derive_tax_status(self.db, self.account_id,
                                              PaymentTaxType.INCOME_TAX, income_period))
        return rows

    def _ck(self, key: str, name: str, declared, book: Decimal,
            start: datetime, end: datetime, basis: str, taxpayer_type: str,
            needs_ledger=False) -> dict:
        book_value = None if needs_ledger and not self.ledger else _d(book).quantize(Q2, rounding=ROUND_HALF_UP)
        declared_value = None if declared is None else Decimal(str(declared)).quantize(Q2, rounding=ROUND_HALF_UP)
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
            "key": key, "name": name, "basis": basis, "taxpayer_type": taxpayer_type,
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
