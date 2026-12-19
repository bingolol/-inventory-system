"""小型微利资格期间事实 resolver — 按所属期取资格判定资料的唯一取数入口

接口（GET /api/accounts/{id}/qualification）、前端与 AI 助手都调
resolve_qualification，不再各自判优惠。引擎接线（policy_engine /
engine_income_tax）由后续票消费本入口，本模块不反向依赖引擎。

口径选择规则（resolve_qualification 内实现）：
- ref_date 月份 == 12 → annual（年结/汇算清缴口径）；
- 其他月份 → prepayment（季度预缴口径），按月取所在季度
  （1-3→Q1、4-6→Q2、7-9→Q3、10-11→Q4）；
- 只取「同口径 + 同年度（+季度）」的事实行，另一口径的行不顶数
  （口径不符不跨用），只进 conflict_notes 说明。

法定限常量复用 policy/entity_profile.py 的 SMALL_MICRO_MAX_EMPLOYEES /
SMALL_MICRO_MAX_TOTAL_ASSETS（GT-D10），不抄第二份。

数据纪律（G-40）：缺就是 None——任何情况不得用 Account 当前值、0 或推算值
顶替缺失。状态三态 qualified / disqualified / pending_review，
不把「未填」当「不符合」。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Optional

from sqlalchemy.orm import Session

from enums import QualificationCaliber, QualificationStatus
from models_finance import EntityQualificationFact
from policy.entity_profile import (
    SMALL_MICRO_MAX_EMPLOYEES,
    SMALL_MICRO_MAX_TOTAL_ASSETS,
)
from utils.period import quarter_end_date, quarter_of_month

# 口径取值（值集唯一出处 enums.QualificationCaliber，G-33）
CALIBER_PREPAYMENT = QualificationCaliber.PREPAYMENT
CALIBER_ANNUAL = QualificationCaliber.ANNUAL

# 冻结契约的三态常量名（后续接线票按名消费；值集在 enums.py 登记）
QUALIFICATION_STATUS_QUALIFIED = QualificationStatus.QUALIFIED
QUALIFICATION_STATUS_DISQUALIFIED = QualificationStatus.DISQUALIFIED
QUALIFICATION_STATUS_PENDING_REVIEW = QualificationStatus.PENDING_REVIEW

# 待核缺失字段的中文名（missing_fields 用，也是录入端字段标签）
FIELD_LABEL_EMPLOYEE = "从业人数"
FIELD_LABEL_ASSETS = "资产总额"
FIELD_LABEL_INDUSTRY = "行业限制判定"


@dataclass(frozen=True)
class QualificationAssessment:
    """按所属期解析出的小微资格判定结果（冻结契约，字段与语义不许漂）"""
    status: str                          # QUALIFICATION_STATUS_* 三值之一
    ref_date: date
    caliber: str                         # "prepayment"（预缴口径）| "annual"（年度汇算口径）
    employee_count: Optional[int]        # 适用口径人数；缺失 None（不许给 0）
    total_assets: Optional[Decimal]      # 元；缺失 None
    industry_restricted: Optional[bool]  # True=限制禁止行业；False=非限制禁止；None=未核实
    small_micro_declared: Optional[bool] # 原表"已申报小微"勾选（申报事实原样保留，可独立于核实状态）
    reject_reason: str                   # disqualified 时的原因
    missing_fields: list                 # 待核时缺失/冲突字段中文名清单
    conflict_notes: list                 # 冲突与来源说明（保留双方出处）
    sources: list                        # 适用事实行来源 [{"fact_id","caliber","year","quarter","source_file","source_location","verify_status"}]


def resolve_caliber_for_date(ref_date: date) -> tuple[str, Optional[int]]:
    """ref_date → (caliber, quarter)。

    12 月是年结/汇算清缴窗口，资格按年度汇算口径（annual，quarter 为 None）；
    其余月份是季度预缴窗口，按月取所在季度（1-3→Q1、4-6→Q2、7-9→Q3、10-11→Q4），
    季度换算走 utils.period.quarter_of_month（G-39 唯一实现，不在调用点重算）。
    """
    if ref_date.month == 12:
        return CALIBER_ANNUAL, None
    return CALIBER_PREPAYMENT, quarter_of_month(ref_date.month)


def _other_caliber(caliber: str) -> str:
    return CALIBER_ANNUAL if caliber == CALIBER_PREPAYMENT else CALIBER_PREPAYMENT


def _rows_for(db: Session, account_id: int, caliber: str, year: int,
              quarter: Optional[int]):
    """取同口径 + 同年度（+季度）的事实行。annual 口径 quarter 恒为 NULL。"""
    query = db.query(EntityQualificationFact).filter(
        EntityQualificationFact.account_id == account_id,
        EntityQualificationFact.caliber == caliber,
        EntityQualificationFact.year == year,
    )
    if quarter is None:
        query = query.filter(EntityQualificationFact.quarter.is_(None))
    else:
        query = query.filter(EntityQualificationFact.quarter == quarter)
    return query.order_by(EntityQualificationFact.id).all()


def _other_caliber_rows(db: Session, account_id: int, caliber: str, year: int,
                        quarter: Optional[int]):
    """取「另一口径」同年度的事实行（只用于口径不符说明，不取数顶替）。

    适用口径是预缴时，另一口径是同年度的 annual 行；适用口径是 annual 时，
    另一口径是同年度全部预缴行（任一季度）。
    """
    other = _other_caliber(caliber)
    if other == CALIBER_ANNUAL:
        return _rows_for(db, account_id, other, year, None)
    query = db.query(EntityQualificationFact).filter(
        EntityQualificationFact.account_id == account_id,
        EntityQualificationFact.caliber == other,
        EntityQualificationFact.year == year,
    )
    return query.order_by(EntityQualificationFact.id).all()


def _source_of(row: EntityQualificationFact) -> dict:
    return {
        "fact_id": row.id,
        "caliber": row.caliber,
        "year": row.year,
        "quarter": row.quarter,
        "source_file": row.source_file,
        "source_location": row.source_location,
        "verify_status": row.verify_status,
    }


def _row_label(row: EntityQualificationFact) -> str:
    """事实行的人读定位（冲突说明里区分双方出处用）。"""
    period = f"{row.year}年度" if row.quarter is None else f"{row.year}Q{row.quarter}"
    where = row.source_file or "（未填来源文件）"
    if row.source_location:
        where += f" {row.source_location}"
    return f"{period}（{where}，行ID {row.id}）"


def _row_values(row: EntityQualificationFact) -> tuple:
    """判定数值一致性的字段组：人数/资产/行业/小微勾选。"""
    return (row.employee_count, row.total_assets_yuan,
            row.industry_restricted, row.small_micro_declared)


def decide_qualification(ref_date: date, caliber: str, rows, other_rows) -> QualificationAssessment:
    """纯决策函数：给定适用口径事实行与另一口径事实行，产出资格判定。

    独立成函数是因为同口径同所属期的冲突行被 DB 部分唯一索引挡在库外
    （重复录入明确报错，不静默覆盖），冲突分支只能用内存构造的行单测——
    resolve_qualification 负责取数，本函数负责全部判定规则，供两处复用。

    规则与优先级：

    1. 适用口径无事实行 → PENDING_REVIEW；另一口径有行时只进 conflict_notes
       （「口径不符不跨用」），不拿另一口径的值顶数。
    2. 同口径同年（季）多行数值不一致 → PENDING_REVIEW，conflict_notes 保留
       各行来源与数值（数值有歧义时返回 None，不任选一条）。
    3. 任一行 verify_status=disqualified → 原样 DISQUALIFIED + reject_reason
       （人核过的结论程序不推翻）。
    4. 任一行 verify_status=pending_review → PENDING_REVIEW（缺项按行汇总）。
    5. 全部 qualified：数值与法定限矛盾（人数>300、资产>5000 万、行业受限）
       → 降级 PENDING_REVIEW，conflict_notes 注明「资格判定与数值矛盾」；
       缺数值（人数/资产/行业未采集）→ PENDING_REVIEW，missing_fields 列名；
       数值齐且行业非限制 → QUALIFIED。

    数值与状态分离：employee_count/total_assets/industry_restricted 反映适用
    口径无歧义的原始事实（缺失或有歧义时为 None），status 反映资格判定结论；
    所以 PENDING_REVIEW 不代表数值必为 None（见规则 5 的缺行业/缺资产场景），
    唯独无事实行与多行冲突时一律 None。
    """
    sources = [_source_of(row) for row in rows]

    conflict_notes: list[str] = []
    missing_fields: list[str] = []

    # 规则 1：适用口径无事实行 → 待核；另一口径有行只说明，不顶数。
    if not rows:
        if other_rows:
            other_labels = "；".join(_row_label(row) for row in other_rows)
            conflict_notes.append(
                f"{ref_date.year} 年适用口径（{_caliber_label(caliber)}）无资格事实行，"
                f"口径不符不跨用；另一口径（{_caliber_label(_other_caliber(caliber))}）"
                f"有事实行：{other_labels}。不拿另一口径的数值顶数。"
            )
        return QualificationAssessment(
            status=QUALIFICATION_STATUS_PENDING_REVIEW,
            ref_date=ref_date,
            caliber=caliber,
            employee_count=None,
            total_assets=None,
            industry_restricted=None,
            small_micro_declared=None,
            reject_reason="",
            missing_fields=[FIELD_LABEL_EMPLOYEE, FIELD_LABEL_ASSETS, FIELD_LABEL_INDUSTRY],
            conflict_notes=conflict_notes,
            sources=[],
        )

    # 规则 2：同口径同所属期多行且数值不一致 → 待核，保留各行来源与数值。
    distinct_values = {_row_values(row) for row in rows}
    values_conflict = len(distinct_values) > 1
    if values_conflict:
        for row in rows:
            conflict_notes.append(
                f"同口径同所属期数值冲突：{_row_label(row)} 从业人数={row.employee_count}，"
                f"资产总额={row.total_assets_yuan} 元，行业限制={row.industry_restricted}，"
                f"已申报小微={row.small_micro_declared}。保留各行来源，不由程序任选。"
            )
        return QualificationAssessment(
            status=QUALIFICATION_STATUS_PENDING_REVIEW,
            ref_date=ref_date,
            caliber=caliber,
            employee_count=None,
            total_assets=None,
            industry_restricted=None,
            small_micro_declared=None,
            reject_reason="",
            missing_fields=[FIELD_LABEL_EMPLOYEE, FIELD_LABEL_ASSETS, FIELD_LABEL_INDUSTRY],
            conflict_notes=conflict_notes,
            sources=sources,
        )

    # 多行数值一致时按同一事实集处理，字段值取首个非空的（组内一致，None 组除外）。
    def _first_filled(getter):
        for row in rows:
            value = getter(row)
            if value is not None:
                return value
        return None

    employee_count = _first_filled(lambda row: row.employee_count)
    total_assets = _first_filled(lambda row: row.total_assets_yuan)
    industry_restricted = _first_filled(lambda row: row.industry_restricted)
    small_micro_declared = _first_filled(lambda row: row.small_micro_declared)

    # 规则 3：人工核实的「不符合」原样返回，程序不推翻。
    disqualified_rows = [row for row in rows if row.verify_status == QualificationStatus.DISQUALIFIED]
    if disqualified_rows:
        reasons = [row.verify_note for row in disqualified_rows if row.verify_note]
        reject_reason = "；".join(reasons) if reasons else "人工核实不符合小型微利条件（verify_status=disqualified）"
        return QualificationAssessment(
            status=QUALIFICATION_STATUS_DISQUALIFIED,
            ref_date=ref_date,
            caliber=caliber,
            employee_count=employee_count,
            total_assets=total_assets,
            industry_restricted=industry_restricted,
            small_micro_declared=small_micro_declared,
            reject_reason=reject_reason,
            missing_fields=[],
            conflict_notes=conflict_notes,
            sources=sources,
        )

    # 规则 4：任一行仍是待核 → 待核，缺项按行汇总。
    if any(row.verify_status == QualificationStatus.PENDING_REVIEW for row in rows):
        if employee_count is None:
            missing_fields.append(FIELD_LABEL_EMPLOYEE)
        if total_assets is None:
            missing_fields.append(FIELD_LABEL_ASSETS)
        if industry_restricted is None:
            missing_fields.append(FIELD_LABEL_INDUSTRY)
        if not missing_fields:
            missing_fields.append("核实状态（行仍标待核，数值齐全也须人工核实后才可采信）")
        return QualificationAssessment(
            status=QUALIFICATION_STATUS_PENDING_REVIEW,
            ref_date=ref_date,
            caliber=caliber,
            employee_count=employee_count,
            total_assets=total_assets,
            industry_restricted=industry_restricted,
            small_micro_declared=small_micro_declared,
            reject_reason="",
            missing_fields=missing_fields,
            conflict_notes=conflict_notes,
            sources=sources,
        )

    # 规则 5：全部 qualified。先查数值与法定限的矛盾（降级，不推翻 qualified 的
    # 行本身——矛盾留给人工复核），再查缺项。
    if employee_count is not None and employee_count > SMALL_MICRO_MAX_EMPLOYEES:
        conflict_notes.append(
            f"资格判定与数值矛盾：verify_status=qualified 但从业人数 {employee_count} 人"
            f"超过法定上限 {SMALL_MICRO_MAX_EMPLOYEES} 人。"
        )
    if total_assets is not None and Decimal(str(total_assets)) > SMALL_MICRO_MAX_TOTAL_ASSETS:
        conflict_notes.append(
            f"资格判定与数值矛盾：verify_status=qualified 但资产总额 {total_assets} 元"
            f"超过法定上限 {SMALL_MICRO_MAX_TOTAL_ASSETS} 元（5000 万元）。"
        )
    if industry_restricted is True:
        conflict_notes.append(
            "资格判定与数值矛盾：verify_status=qualified 但行业判定为限制或禁止行业。"
        )
    if conflict_notes:
        return QualificationAssessment(
            status=QUALIFICATION_STATUS_PENDING_REVIEW,
            ref_date=ref_date,
            caliber=caliber,
            employee_count=employee_count,
            total_assets=total_assets,
            industry_restricted=industry_restricted,
            small_micro_declared=small_micro_declared,
            reject_reason="",
            missing_fields=[],
            conflict_notes=conflict_notes,
            sources=sources,
        )

    if employee_count is None:
        missing_fields.append(FIELD_LABEL_EMPLOYEE)
    if total_assets is None:
        missing_fields.append(FIELD_LABEL_ASSETS)
    if industry_restricted is None:
        missing_fields.append(FIELD_LABEL_INDUSTRY)
    if missing_fields:
        return QualificationAssessment(
            status=QUALIFICATION_STATUS_PENDING_REVIEW,
            ref_date=ref_date,
            caliber=caliber,
            employee_count=employee_count,
            total_assets=total_assets,
            industry_restricted=industry_restricted,
            small_micro_declared=small_micro_declared,
            reject_reason="",
            missing_fields=missing_fields,
            conflict_notes=conflict_notes,
            sources=sources,
        )

    return QualificationAssessment(
        status=QUALIFICATION_STATUS_QUALIFIED,
        ref_date=ref_date,
        caliber=caliber,
        employee_count=employee_count,
        total_assets=total_assets,
        industry_restricted=industry_restricted,
        small_micro_declared=small_micro_declared,
        reject_reason="",
        missing_fields=[],
        conflict_notes=[],
        sources=sources,
    )


def _caliber_label(caliber: str) -> str:
    return "季度预缴" if caliber == CALIBER_PREPAYMENT else "年度汇算清缴"


def resolve_qualification(db: Session, account_id: int, ref_date: date) -> QualificationAssessment:
    """按所属期取小微资格判定（冻结契约的取数入口，规则见 decide_qualification）。

    取数范围只限「同口径 + 同年度（+季度）」的事实行，另一口径的行只作
    口径不符说明，不参与取值；Account 当前值一律不读（G-40：缺就是 None）。
    """
    caliber, quarter = resolve_caliber_for_date(ref_date)
    rows = _rows_for(db, account_id, caliber, ref_date.year, quarter)
    other_rows = _other_caliber_rows(db, account_id, caliber, ref_date.year, quarter)
    return decide_qualification(ref_date, caliber, rows, other_rows)


def resolve_filing_qualification(db: Session, account_id: int, year: int,
                                 quarter: int | None) -> QualificationAssessment:
    """申报、报表和向导共用所属期。12 月属于年结，第四季度预缴用 11 月取同季事实。"""
    if quarter is None:
        ref_date = date(year, 12, 31)
    elif quarter == 4:
        ref_date = date(year, 11, 30)
    else:
        ref_date = quarter_end_date(year, quarter)
    return resolve_qualification(db, account_id, ref_date)
