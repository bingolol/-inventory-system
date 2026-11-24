"""ReportReconciliation — 声明式对账

第一条 side（engine vs SQL）：从 Field DSL Source 声明派生一条独立 SQL 路径，
与 ReportEngine 的正常 resolve 路径对比，发现 bug。

第二条 side 不在此文件（source_mode=both 的 DualSource verification 在引擎内）。

设计原则：
- 独立 SQL 路径不复用 snapshot.trace_* 方法（避免继承同一 bug）
- 直接用 SQLAlchemy ORM 查 AccountMoveLine/Invoice/StockMove 等表
- 应用相同的 bucket 过滤（PNL_EXCLUDED/BUSINESS_ONLY/INTERNAL_ONLY）
- 应用相同的 cutoff（period_start/period_end 或 bs_cutoff）
- OPENING / CLASSIFIED_SUM 跳过（无法独立验证）；ESCAPE_HATCH 中三条已登记
  资产字段（ending_cash/ending_bank/inventory）走等价 SQL 第二路径（#265 验收），
  其余 ESCAPE_HATCH 跳过

输出：ReconciliationResult，每个字段带一个**验证身份**（`FieldEvidence`），
汇总层的计数与 status 全部从身份派生——调用方不再自己减、自己补：

- 独立验证（`independent`）：两条真不同的路算出同一件事，比对结果有证明力；
- 自证（`self_evident`）：两侧用同一套算法，只能抓展示层映射错与精度差，
  不计入独立验证；
- 跳过（`skipped`）：这一项没验证，必带 reason，不产生数值差异。

三条身份互斥且穷尽：一个字段要么独立验证过（匹配或不匹配）、要么自证过
（匹配或不匹配）、要么跳过。不存在「既自证又独立」或「跳过了但算通过」。
"""
from dataclasses import dataclass, field as dc_field
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

from domain.ledger_sign import signed_by_side

from .dsl import Field, Source, Formula, Bucket, Part
from enums import ReportSourceMode
from operation_result import EntityType
from utils.price import RECONCILE_TOLERANCE


# ═══════════════════════════════════════════════════════════════
# 验证身份
# ═══════════════════════════════════════════════════════════════

class EvidenceIdentity:
    """一个字段的验证身份：三选一，互斥且穷尽。

    - INDEPENDENT "independent"：两条独立取数路径都算出了这个字段，比对有意义。
    - SELF_EVIDENT "self_evident"：两侧用同一套算法算同一件事；比对通过只说明
      展示层映射与精度没错，不说明口径正确，不得计入独立验证。
    - SKIPPED "skipped"：这一项没验证（如期初、分类聚合、自定义 resolver），
      必须写明原因；不产生数值差异，也不得被当成「通过」。

    身份决定一个字段能不能进哪个计数：`independent_*` 只数 INDEPENDENT，
    `self_evident_*` 只数 SELF_EVIDENT，`skipped_*` 只数 SKIPPED。
    """
    INDEPENDENT = "independent"
    SELF_EVIDENT = "self_evident"
    SKIPPED = "skipped"

    VALUES = frozenset({INDEPENDENT, SELF_EVIDENT, SKIPPED})


# 哪些公式的第二意见与主路径同源（自证），以及为什么。
# 判据是「两侧是否调用同一份算法或同一份数据」：取数查询独立、但聚合函数是
# 同一份、或第二意见直接读主路径已经在用的那个对象时，比对抓不到口径错——
# 这种只能自证。
# 没登记在这里的公式，其第二路径是另一套写法（独立）。
# 只登记真的会走到比对的公式：CLASSIFIED_SUM 在 _reconcile_source 里直接跳过，
# 不在本表里登记（登记了也是不可达的配置）。
SELF_EVIDENT_FORMULAS = {
    # SQL 侧与引擎侧都调 reports.inventory.stock_components（同一份按商品聚合）
    Formula.STOCK_MOVES: (
        "两侧共用同一份库存聚合函数 stock_components，取数查询独立、聚合算法同源"),
}


def self_evident_reason_for(field: Field, *, fallback_used: bool = False) -> Optional[str]:
    """这个字段为什么只能自证；独立验证返回 None。

    判据看**这次比对实际走的路径**，不看声明的潜力：
    - 主路径的公式本身同源 → 自证；
    - 兜底变换只有真的兜底了才同源：值非 0 时两侧都走各自的取数（独立），
      值 = 0 时第二意见直接读快照的期初对象，与主路径同一份数据 → 自证。

    `fallback_used` 由比对现场传入（引擎值是否为 0），不靠调用方猜。
    """
    reason = SELF_EVIDENT_FORMULAS.get(field.source.formula)
    if reason:
        return reason
    if (fallback_used and field.transform is not None
            and field.transform.formula == Formula.OPENING_FALLBACK):
        return ("第二意见走期初兜底，直接读快照的期初余额对象，与主路径同一份数据")
    return None


def _identity_note(reason: Optional[str], note: str) -> str:
    """把「为什么同源」并进字段说明；独立验证的字段原样返回说明。"""
    if not reason:
        return note
    return f"{note}；自证：{reason}" if note else f"自证：{reason}"


class ReconciliationStatus:
    """对账验证状态：让「零验证」「只有自证」「全通过」三件事一眼可辨。

    判定顺序即 if 链顺序（差异优先于覆盖面，独立验证优先于自证）：
    - UNVERIFIED "unverified"：没有任何字段完成独立验证，且没有自证差异。
      「通过」结论不存在；只有自证列时也落这里——自证不是验证。
    - MISMATCH_FOUND "mismatch_found"：任一条路径（独立或自证）发现真实差异。
      自证抓到的是展示层映射错与精度差，同样是真差异，必须告警。
    - SELF_EVIDENT_ONLY "self_evident_only"：全部字段都是自证且都匹配。
      能说「展示层没错」，不能说「口径对」。
    - PARTIAL_VERIFIED "partial_verified"：独立验证覆盖不全（有跳过或自证），
      已验证部分全部匹配；不得显示「对账通过」。
    - ALL_VERIFIED_MATCHED "all_verified_matched"：全部字段独立验证且全部匹配；
      唯一允许显示「对账通过」的状态。

    不属于 backend/enums.py 的业务分类枚举（G-33 射程）：它是报表对账机制的
    内部状态机，取值只由本模块 ReconciliationResult.status 产出，无前端下拉，
    真相源与算法同文件，防止判据与取值漂移。
    """
    UNVERIFIED = "unverified"
    MISMATCH_FOUND = "mismatch_found"
    SELF_EVIDENT_ONLY = "self_evident_only"
    PARTIAL_VERIFIED = "partial_verified"
    ALL_VERIFIED_MATCHED = "all_verified_matched"

    VALUES = frozenset({UNVERIFIED, MISMATCH_FOUND, SELF_EVIDENT_ONLY,
                        PARTIAL_VERIFIED, ALL_VERIFIED_MATCHED})


@dataclass
class FieldReconciliation:
    """单个字段的对账结果。

    `identity` 是这个字段的验证身份（见 EvidenceIdentity），`matched` 只对
    独立验证与自证两种身份有意义；跳过的字段 matched 恒为 False，
    engine_value / sql_value 里不参与比对的一侧为 None。
    """
    key: str
    label: str
    engine_value: Optional[Decimal]
    sql_value: Optional[Decimal]
    diff: Optional[Decimal]
    matched: bool
    identity: str
    skip_reason: str = ""
    note: str = ""                  # 附加说明（如 DualSource 切换口径）

    @property
    def skipped(self) -> bool:
        return self.identity == EvidenceIdentity.SKIPPED

    @property
    def independent(self) -> bool:
        return self.identity == EvidenceIdentity.INDEPENDENT

    @property
    def self_evident(self) -> bool:
        return self.identity == EvidenceIdentity.SELF_EVIDENT


@dataclass
class ReconciliationResult:
    """整张报表的对账结果。

    每个字段自带身份；本类的全部计数与状态都由字段身份派生，不接受外部
    传入的计数或布尔——「验证了几项、是否通过」不是调用方减出来的。
    """
    report_type: str
    fields: List[FieldReconciliation]

    def _count(self, identity: str, *, matched: Optional[bool] = None) -> int:
        return sum(1 for f in self.fields
                   if f.identity == identity
                   and (matched is None or f.matched is matched))

    @property
    def total_count(self) -> int:
        return len(self.fields)

    @property
    def independent_count(self) -> int:
        return self._count(EvidenceIdentity.INDEPENDENT)

    @property
    def independent_matched_count(self) -> int:
        return self._count(EvidenceIdentity.INDEPENDENT, matched=True)

    @property
    def independent_mismatched_count(self) -> int:
        return self.independent_count - self.independent_matched_count

    @property
    def self_evident_count(self) -> int:
        return self._count(EvidenceIdentity.SELF_EVIDENT)

    @property
    def self_evident_matched_count(self) -> int:
        return self._count(EvidenceIdentity.SELF_EVIDENT, matched=True)

    @property
    def self_evident_mismatched_count(self) -> int:
        return self.self_evident_count - self.self_evident_matched_count

    @property
    def skipped_count(self) -> int:
        return self._count(EvidenceIdentity.SKIPPED)

    @property
    def mismatched_count(self) -> int:
        """全部真实差异：独立与自证都算，跳过的字段不算差异。"""
        return self.independent_mismatched_count + self.self_evident_mismatched_count

    @property
    def all_matched(self) -> bool:
        """全部独立验证过且全部匹配。

        判据是 independent_count > 0 且 independent_count == total_count 且
        无差异：空集上「全匹配」是空洞真；只有自证的列也不是「全匹配」。
        """
        return (self.independent_count > 0
                and self.independent_count == self.total_count
                and self.mismatched_count == 0)

    @property
    def status(self) -> str:
        """验证状态，取值见 ReconciliationStatus；消费方以本字段为唯一判据。"""
        if self.mismatched_count > 0:
            return ReconciliationStatus.MISMATCH_FOUND
        if self.independent_count == 0:
            if self.self_evident_count == 0:
                return ReconciliationStatus.UNVERIFIED
            return ReconciliationStatus.SELF_EVIDENT_ONLY
        if self.independent_count < self.total_count:
            return ReconciliationStatus.PARTIAL_VERIFIED
        return ReconciliationStatus.ALL_VERIFIED_MATCHED

    def mismatches(self) -> List[FieldReconciliation]:
        """真实差异字段：独立与自证的差异都算，跳过的字段不在其中。"""
        return [f for f in self.fields if not f.skipped and not f.matched]

    def to_dict(self) -> dict:
        return {
            "report_type": self.report_type,
            # 三个身份各自的计数并列给出：消费方判「能不能显示对账通过」只读
            # independent_verified 与 summary.status，不自己从总数里减。
            "independent_verified": self.independent_count,
            "self_evident_verified": self.self_evident_count,
            "skipped_count": self.skipped_count,
            "summary": {
                "total": self.total_count,
                "independent_verified": self.independent_count,
                "independent_matched": self.independent_matched_count,
                "independent_mismatched": self.independent_mismatched_count,
                "self_evident_verified": self.self_evident_count,
                "self_evident_matched": self.self_evident_matched_count,
                "self_evident_mismatched": self.self_evident_mismatched_count,
                "skipped": self.skipped_count,
                "mismatched": self.mismatched_count,
                "all_matched": self.all_matched,
                "status": self.status,
            },
            "fields": [
                {
                    "key": f.key,
                    "label": f.label,
                    "identity": f.identity,
                    "engine_value": (float(f.engine_value)
                                     if f.engine_value is not None else None),
                    "sql_value": float(f.sql_value) if f.sql_value is not None else None,
                    "diff": float(f.diff) if f.diff is not None else None,
                    "matched": f.matched,
                    "skip_reason": f.skip_reason,
                    "note": f.note,
                }
                for f in self.fields
            ],
        }


# ═══════════════════════════════════════════════════════════════
# 对账取数（engine 结果 → engine_values）
# ═══════════════════════════════════════════════════════════════

def values_for_reconcile(result: dict, fields: List[Field]) -> Dict[str, Any]:
    """从 ReportEngine.execute 的结果里取出参与双路径对账的数值。

    判据是「报表定义声明过的字段」，不是键名前缀：以 _ 开头的中间字段
    （如 _ap_credit_part，可见字段 accounts_payable 由 SUM_FIELDS 引用它构成）
    同样是报表字段，必须带真值进对账；没在定义里声明过的键才是接口自己附加的
    元字段（如 _reconciliation），不参与比对。按前缀剔键会把前者一起丢掉，
    对账侧就把它们当成不存在的字段比出假差异。
    """
    declared = {f.key for f in fields}
    out: Dict[str, Any] = {}
    for key, value in result.items():
        if key not in declared:
            continue
        if isinstance(value, dict) and "value" in value:
            out[key] = value["value"]
        elif isinstance(value, (int, float)):
            out[key] = value
    return out


# ═══════════════════════════════════════════════════════════════
# 独立 SQL 查询路径
# ═══════════════════════════════════════════════════════════════

# Bucket → 排除的 source_model 集合
_BUCKET_EXCLUDE = {
    Bucket.PNL_EXCLUDED: frozenset({EntityType.PERIOD_CLOSE.value, EntityType.YEAR_CLOSE.value}),
    Bucket.BUSINESS_ONLY: frozenset({
        EntityType.VAT_TRANSFER_OUT.value, EntityType.TAX_SURCHARGE.value, EntityType.TAX_INCOME.value,
        EntityType.TAX_INCOME_REVERSAL.value, EntityType.VAT_EXEMPTION.value,
        EntityType.PERIOD_CLOSE.value, EntityType.YEAR_CLOSE.value,
    }),
    Bucket.INTERNAL_ONLY: None,  # 特殊处理：include 而非 exclude
    Bucket.ALL: frozenset(),
}

_INTERNAL_TRANSFER_MODELS = frozenset({
    EntityType.VAT_TRANSFER_OUT.value, EntityType.TAX_SURCHARGE.value, EntityType.TAX_INCOME.value,
    EntityType.TAX_INCOME_REVERSAL.value, EntityType.VAT_EXEMPTION.value,
    EntityType.PERIOD_CLOSE.value, EntityType.YEAR_CLOSE.value,
})


def _like_prefix(code: str) -> str:
    """科目编码转 LIKE 前缀串：%/_/\\ 一律按字面匹配，与 Python startswith 对齐。"""
    return code.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _sql_ledger_query(db, ledger, codes: List[str], bucket: Bucket,
                      start=None, end=None, bs_cutoff=None,
                      source_mode: str = "include", prefix: bool = False) -> Tuple[Decimal, Decimal]:
    """独立 SQL 查询：返回 (sum_debit, sum_credit)

    不复用 snapshot.trace_* 方法，直接 ORM 查询。
    source_mode:
    - "include": 只包含 _INTERNAL_TRANSFER_MODELS 中的 source_model
    - "exclude": 排除 bucket 对应的 source_model
    - "all": 不做 source_model 过滤
    prefix:
    - False: 科目编码精确匹配（code IN）
    - True: 前缀匹配（code LIKE 'code%'，含编码本身），与引擎
      trace_cum_dc_prefix 的 `full_code == code or full_code.startswith(code)`
      同一套语义
    """
    from models_finance import AccountMove, AccountMoveLine, LedgerAccount
    from sqlalchemy import func, or_

    q = db.query(
        func.coalesce(func.sum(AccountMoveLine.debit_l2), 0).label("d"),
        func.coalesce(func.sum(AccountMoveLine.credit_l2), 0).label("c"),
    ).select_from(LedgerAccount
    ).join(AccountMoveLine, AccountMoveLine.ledger_account_id == LedgerAccount.id
    ).join(AccountMove, AccountMoveLine.move_id == AccountMove.id
    )
    if prefix:
        q = q.filter(or_(*(
            LedgerAccount.code.like(_like_prefix(code) + "%", escape="\\")
            for code in codes
        )))
    else:
        q = q.filter(LedgerAccount.code.in_(codes))
    q = q.filter(
        LedgerAccount.ledger_id == ledger.id,
        AccountMove.state == "posted",
    )

    # 日期过滤
    if start is not None and end is not None:
        q = q.filter(AccountMove.date_l1 >= start, AccountMove.date_l1 <= end)
    elif bs_cutoff is not None:
        q = q.filter(AccountMove.date_l1 <= bs_cutoff)

    # source_model 过滤。快照侧把 source_type 为 NULL 的行归一为 "" 保留
    # （_snapshot.py 的 sm or ""），旧 helpers 的 _lp 同为 IS NULL OR NOT IN；
    # SQL 三值逻辑会把 NOT IN 对 NULL 行求成 NULL 而整行丢弃，必须显式 OR IS NULL
    # 与另两条路径对齐，否则 NULL source_type 的凭证两路径处理相反。
    if source_mode == "include":
        q = q.filter(AccountMove.source_type.in_(_INTERNAL_TRANSFER_MODELS))
    elif source_mode == "exclude":
        exclude_set = _BUCKET_EXCLUDE.get(bucket, frozenset())
        if exclude_set:
            q = q.filter(or_(
                AccountMove.source_type.is_(None),
                AccountMove.source_type.notin_(exclude_set),
            ))
    # "all" 不过滤

    row = q.one()
    return Decimal(str(row.d)), Decimal(str(row.c))


def _sql_invoice_tax_net(db, account_id: int, bs_cutoff=None) -> Decimal:
    """独立 SQL：发票表销项税 - 进项税（已认证专票）"""
    from models import Invoice
    from sqlalchemy import func
    from enums import InvoiceDirection, InvoiceType, CertificationStatus

    q_out = db.query(func.coalesce(func.sum(Invoice.tax_amount_l1), 0)).filter(
        Invoice.account_id == account_id,
        Invoice.direction == InvoiceDirection.OUT,
    )
    q_in = db.query(func.coalesce(func.sum(Invoice.tax_amount_l1), 0)).filter(
        Invoice.account_id == account_id,
        Invoice.direction == InvoiceDirection.IN,
        Invoice.invoice_type == InvoiceType.SPECIAL,
        Invoice.certification_status_l3 == CertificationStatus.CERTIFIED,
    )
    if bs_cutoff is not None:
        q_out = q_out.filter(Invoice.issue_date_l1 <= bs_cutoff)
        q_in = q_in.filter(Invoice.issue_date_l1 <= bs_cutoff)

    out_tax = Decimal(str(q_out.scalar()))
    in_tax = Decimal(str(q_in.scalar()))
    return out_tax - in_tax


def _sql_stock_moves_value(db, account_id: int, bs_cutoff=None) -> Decimal:
    """独立 SQL：库存流水聚合（与 _resolve_stock_moves 同口径）

    按产品聚合 quantity_l1 与 total_cost_l2，正库存余额累加成本。
    """
    from models import StockMove
    from sqlalchemy import func

    q = db.query(
        StockMove.product_id,
        StockMove.quantity_l1,
        StockMove.total_cost_l2,
    ).filter(StockMove.account_id == account_id)
    if bs_cutoff is not None:
        q = q.filter(StockMove.move_date_l1 <= bs_cutoff)

    rows = q.all()
    from .inventory import stock_components
    aggregates, _move_ids = stock_components(rows)
    return sum((value for quantity, value in aggregates.values() if quantity > 0), Decimal("0"))


def _sql_bank_txns_value(db, account_id: int, bs_cutoff=None) -> Decimal:
    """独立 SQL：银行流水期末余额"""
    from models import BankTransaction
    from sqlalchemy import func, case

    q = db.query(
        func.coalesce(func.sum(
            case(
                (BankTransaction.transaction_type == 'inflow', BankTransaction.amount_l1),
                else_=-BankTransaction.amount_l1,
            )
        ), 0)
    ).filter(BankTransaction.account_id == account_id)
    if bs_cutoff is not None:
        q = q.filter(BankTransaction.transaction_date_l1 <= bs_cutoff)
    return Decimal(str(q.scalar()))


def _sql_cash_txns_value(db, account_id: int, bs_cutoff=None) -> Decimal:
    """独立 SQL：现金流水期末余额"""
    from models import CashFlowTransaction
    from sqlalchemy import func, case

    q = db.query(
        func.coalesce(func.sum(
            case(
                (CashFlowTransaction.type == 'inflow', CashFlowTransaction.amount_l1),
                else_=-CashFlowTransaction.amount_l1,
            )
        ), 0)
    ).filter(CashFlowTransaction.account_id == account_id)
    if bs_cutoff is not None:
        q = q.filter(CashFlowTransaction.transaction_date_l1 <= bs_cutoff)
    return Decimal(str(q.scalar()))


# ═══════════════════════════════════════════════════════════════
# ReportReconciliation 主类
# ═══════════════════════════════════════════════════════════════

class ReportReconciliation:
    """报表对账引擎：从 DSL Source 派生独立 SQL，与 ReportEngine 对比"""

    def __init__(self, db, snapshot, report_type: str = "unknown"):
        # 窗口口径直接问 snapshot，不把它的字段抄进本实例——
        # 抄一份等于把「窗口怎么算」写进第二个模块，改了这边那边不知道。
        self.db = db
        self.snapshot = snapshot
        self.report_type = report_type

    @property
    def _ledger(self):
        return self.snapshot.ledger

    @property
    def _account_id(self):
        return self.snapshot.account_id

    @property
    def _bs_cutoff(self):
        return self.snapshot.cutoff

    @property
    def _period_start(self):
        return self.snapshot.window_start

    @property
    def _period_end(self):
        return self.snapshot.window_end

    def reconcile(self, fields: List[Field], engine_values: Dict[str, Decimal],
                  source_mode: str = ReportSourceMode.INVOICE) -> ReconciliationResult:
        """对账主入口

        Args:
            fields: 报表字段定义
            engine_values: ReportEngine.execute() 的结果 {key: value}
            source_mode: ReportSourceMode 成员值，决定 DualSource 取哪一侧

        Returns:
            ReconciliationResult
        """
        result = ReconciliationResult(report_type=self.report_type, fields=[])

        for f in fields:
            # label=None 的字段是内部辅助字段（如 _vat_net），跳过对账
            if f.label is None:
                continue
            eng_val = Decimal(str(engine_values.get(f.key, 0)))
            sql_val, note, skipped, skip_reason = self._reconcile_field(f, source_mode)

            if skipped:
                # 跳过：不产生数值差异，engine_value 保留（它确实算出来了），
                # 但没有第二意见；matched 恒为 False——「没验证」不是「匹配」。
                result.fields.append(FieldReconciliation(
                    key=f.key, label=f.label,
                    engine_value=eng_val, sql_value=None, diff=None,
                    matched=False, identity=EvidenceIdentity.SKIPPED,
                    skip_reason=skip_reason, note=note,
                ))
                continue

            diff = eng_val - sql_val
            # 两条独立取数路径各有舍入，容忍带见 RECONCILE_TOLERANCE
            matched = abs(diff) < RECONCILE_TOLERANCE
            # 兜底是否真的生效由引擎值判定：值为 0 才会兜底到期初对象
            fallback_used = eng_val == Decimal("0")
            reason = self_evident_reason_for(f, fallback_used=fallback_used)
            result.fields.append(FieldReconciliation(
                key=f.key, label=f.label,
                engine_value=eng_val, sql_value=sql_val,
                diff=diff, matched=matched,
                identity=(EvidenceIdentity.SELF_EVIDENT if reason
                          else EvidenceIdentity.INDEPENDENT),
                note=_identity_note(reason, note),
            ))

        return result

    def _reconcile_field(self, f: Field, source_mode: str) -> Tuple[Optional[Decimal], str, bool, str]:
        """对单个字段派生独立 SQL，并应用 transform（与 ReportEngine 一致）

        返回 (sql_value, note, skipped, skip_reason)
        """
        if f.source.formula == Formula.ESCAPE_HATCH:
            sql_val, note, skipped, skip_reason = self._reconcile_escape_hatch(f)
            if skipped:
                return sql_val, note, skipped, skip_reason
        else:
            sql_val, note, skipped, skip_reason = self._reconcile_source(f.source, source_mode)
            if skipped or sql_val is None:
                return sql_val, note, skipped, skip_reason

        # 应用 transform（与 ReportEngine._apply_transform 一致）
        if f.transform:
            tf_val = self._apply_transform_sql(f.transform, sql_val)
            if tf_val is not None:
                sql_val = tf_val
                note = (note + " + transform:" + f.transform.formula.name).strip()

        return sql_val, note, False, ""

    # ── ESCAPE_HATCH 三条已登记资产的等价 SQL 第二路径（#265 验收项）──

    def _ledger_branch_active(self) -> bool:
        """resolver 总账主分支是否生效：有账本且有已加载的凭证行。

        这是分支状态判断（该走哪条独立路径），不是取值复算：总账主分支下
        resolver 输出 = trace_bal（内存折叠），SQL 直查聚合同一批行即第二路径。
        回退分支（无账本/无行时按期初与收付款推导）与总账 SQL 不同源，落 skip
        显式登记，不猜、不顶替（空不是 0）。
        """
        snap = self.snapshot
        return snap.has_ledger and bool(snap.trace_row_count)

    def _reconcile_escape_hatch(self, f: Field) -> Tuple[Optional[Decimal], str, bool, str]:
        """ESCAPE_HATCH 字段的独立第二路径。

        只登记三条资产字段（#265 验收）：
        - ending_cash → 1001 累计借-贷直查
        - ending_bank → 1002 累计借-贷直查
        - inventory   → 存货组成科目累计借-贷直查；无总账行时库存流水聚合直查
        其余 ESCAPE_HATCH（如 gross_profit_total 与 DSL 侧共用同一 resolver，
        比对是自证）与三个字段的回退分支显式 skip。
        """
        from account_codes import BANK_DEPOSITS, CASH_ON_HAND, INVENTORY_COMPONENT_CODES

        if f.key == "ending_cash":
            if not self._ledger_branch_active():
                return None, "ESCAPE_HATCH 回退分支（期初+收付款推导），总账 SQL 路径不适用", True, "escape_hatch_fallback"
            d, c = _sql_ledger_query(self.db, self._ledger, [CASH_ON_HAND], Bucket.PNL_EXCLUDED,
                                     bs_cutoff=self._bs_cutoff, source_mode="all")
            return d - c, "escape_hatch独立路径: 1001累计借-贷直查", False, ""

        if f.key == "ending_bank":
            if not self._ledger_branch_active():
                return None, "ESCAPE_HATCH 回退分支（期初+流水推导），总账 SQL 路径不适用", True, "escape_hatch_fallback"
            d, c = _sql_ledger_query(self.db, self._ledger, [BANK_DEPOSITS], Bucket.PNL_EXCLUDED,
                                     bs_cutoff=self._bs_cutoff, source_mode="all")
            return d - c, "escape_hatch独立路径: 1002累计借-贷直查", False, ""

        if f.key == "inventory":
            snap = self.snapshot
            # 分支判据也按前缀认行（#248 D2）：分录记在组成科目的子科目上时，
            # 精确键查不到会误入库存流水聚合分支，与引擎的账本分支比出假差异
            on_component_codes = any(
                full_code.startswith(code)
                for code in INVENTORY_COMPONENT_CODES
                for full_code in snap.trace_account_codes()
            )
            if snap.ledger is not None and on_component_codes:
                # 前缀口径与引擎 inventory_value 同开关（#248 D2）：组成科目建了
                # 子科目时两条路径都必须覆盖子科目，否则比出假差异
                d, c = _sql_ledger_query(self.db, self._ledger, list(INVENTORY_COMPONENT_CODES), Bucket.PNL_EXCLUDED,
                                         bs_cutoff=self._bs_cutoff, source_mode="all", prefix=True)
                return d - c, "escape_hatch独立路径: 存货组成科目累计借-贷直查", False, ""
            value = _sql_stock_moves_value(self.db, self._account_id, self._bs_cutoff)
            return value, "escape_hatch独立路径: 库存流水聚合直查", False, ""

        return None, "ESCAPE_HATCH 自定义 resolver，无法独立验证", True, "escape_hatch"

    def _apply_transform_sql(self, transform: Source, value: Decimal) -> Optional[Decimal]:
        """独立 SQL 路径应用 transform（与 ReportEngine._apply_transform 一致）"""
        formula = transform.formula

        if formula == Formula.POSITIVE_PART:
            return max(value, Decimal("0"))

        if formula == Formula.NEGATIVE_PART:
            v = max(-value, Decimal("0"))
            return abs(v) if transform.abs else v

        if formula == Formula.NEGATE:
            return -value

        if formula == Formula.OPENING_FALLBACK:
            # 值=0 时兜底到期初（与 engine 一致）
            if value == Decimal("0") and self.snapshot.opening_balance:
                return Decimal(str(getattr(self.snapshot.opening_balance, transform.opening_key, 0) or 0))
            return value

        if formula == Formula.SUBACCOUNT_FALLBACK:
            # 主科目=0 时回退到子科目（与 engine 一致）
            if value == Decimal("0") and transform.subaccount_codes:
                sub_value = Decimal("0")
                for sub_code in transform.subaccount_codes:
                    d, c = self._sql_ledger([sub_code], Bucket.PNL_EXCLUDED, mode="period")
                    sub_value += signed_by_side(d, c, 'net')
                return sub_value
            return value

        # 未知 transform，不处理
        return value

    def _reconcile_source(self, source: Source, source_mode: str) -> Tuple[Optional[Decimal], str, bool, str]:
        """根据 Source.formula 派生独立 SQL"""
        formula = source.formula

        # DualSource：按 source_mode 选择 primary 或 secondary
        if formula == Formula.DUAL_SOURCE:
            if source_mode == ReportSourceMode.LEDGER and source.secondary:
                val, note, sk, reason = self._reconcile_source(source.secondary, source_mode)
                return val, f"DualSource.secondary(ledger口径): {note}", sk, reason
            else:
                val, note, sk, reason = self._reconcile_source(source.primary, source_mode)
                return val, f"DualSource.primary(invoice口径): {note}", sk, reason

        # 总账类公式（前缀口径与引擎 _resolve_cum 同开关：#248 D2 前缀聚合后，
        # 两条路径必须同用「本科目及其子科目」，否则子科目场景比出假差异）
        if formula == Formula.CUM_BALANCE:
            d, c = self._sql_ledger(source.codes, source.bucket, mode="cum",
                                    prefix=source.prefix_match)
            return signed_by_side(d, c, 'net'), "", False, ""

        if formula == Formula.CUM_CREDIT:
            d, c = self._sql_ledger(source.codes, source.bucket, mode="cum",
                                    prefix=source.prefix_match)
            return signed_by_side(d, c, 'credit_net'), "", False, ""

        if formula == Formula.PERIOD_NET:
            d, c = self._sql_ledger(source.codes, source.bucket, mode="period",
                                    prefix=source.prefix_match)
            return signed_by_side(d, c, 'net'), "", False, ""

        if formula == Formula.COMPOSITE:
            return self._reconcile_composite(source), "", False, ""

        if formula == Formula.INVOICE_TAX_NET:
            return _sql_invoice_tax_net(self.db, self._account_id, self._bs_cutoff), "", False, ""

        if formula == Formula.STOCK_MOVES:
            return _sql_stock_moves_value(self.db, self._account_id, self._bs_cutoff), "", False, ""

        if formula == Formula.BANK_TXNS:
            return _sql_bank_txns_value(self.db, self._account_id, self._bs_cutoff), "", False, ""

        if formula == Formula.CASH_TXNS:
            return _sql_cash_txns_value(self.db, self._account_id, self._bs_cutoff), "", False, ""

        # 不可独立验证的类型
        if formula == Formula.SUM_FIELDS:
            return None, "SUM_FIELDS 依赖子字段，对账在子字段层验证", True, "aggregation"

        if formula == Formula.ESCAPE_HATCH:
            return None, "ESCAPE_HATCH 自定义 resolver，无法独立验证", True, "escape_hatch"

        if formula == Formula.OPENING:
            return None, "OPENING 期初数据，不在 SQL 对账范围", True, "opening"

        if formula == Formula.CLASSIFIED_SUM:
            return None, "CLASSIFIED_SUM 依赖分类器缓存，需独立验证分类器", True, "classifier"

        # Transform 类型（POSITIVE_PART/NEGATIVE_PART/OPENING_FALLBACK/SUBACCOUNT_FALLBACK/NEGATE）
        # 这些是 transform，不应在 source 位置出现；若出现，跳过
        return None, f"未知/Transform formula: {formula}", True, "unknown_formula"

    def _sql_ledger(self, codes: List[str], bucket: Bucket, mode: str,
                    prefix: bool = False) -> Tuple[Decimal, Decimal]:
        """总账查询：与 ReportEngine._resolve_cum 口径对齐

        cum 模式（CUM_BALANCE/CUM_CREDIT）：与 engine 的 trace_cum_dc 一致，不排除 source_model
        period 模式（PERIOD_NET）：按 bucket 排除（与 engine 的 trace_pnl_dc/trace_biz_dc 一致）
        prefix：前缀匹配科目编码（cum 模式下与 trace_cum_dc_prefix 同语义），仅由
        COMPOSITE 的 part.prefix_match 驱动
        """
        if mode == "cum":
            # cum 模式：engine 用 trace_cum_dc 不排除任何 source_model
            return _sql_ledger_query(
                self.db, self._ledger, codes, bucket,
                bs_cutoff=self._bs_cutoff, source_mode="all", prefix=prefix,
            )
        else:  # period
            return _sql_ledger_query(
                self.db, self._ledger, codes, bucket,
                start=self._period_start, end=self._period_end,
                source_mode="exclude", prefix=prefix,
            )

    def _reconcile_composite(self, source: Source) -> Decimal:
        """COMPOSITE 独立 SQL：按 part.side 和 part.sign 聚合

        模式选择与 engine._resolve_composite 对齐：
        - BS（无 period_start/end）→ cum 模式（用 bs_cutoff）
        - IS（有 period_start/end）→ period 模式

        prefix_match 与 engine 同一套分支：engine 只在 cum 分支认
        part.prefix_match（trace_cum_dc_prefix），period 分支一律按精确编码逐科
        取数；SQL 侧同样只在 cum 模式展开前缀，保证两条路径不因该开关比出假差异。
        """
        has_period = self._period_start is not None and self._period_end is not None
        mode = "period" if has_period else "cum"
        value = Decimal("0")
        for part in source.parts:
            prefix = part.prefix_match and mode == "cum"
            d, c = self._sql_ledger(part.codes, source.bucket, mode=mode, prefix=prefix)
            if part.side == "debit":
                value += d * part.sign
            elif part.side == "credit":
                value += c * part.sign
            else:
                value += signed_by_side(d, c, 'net') * part.sign
        return value
