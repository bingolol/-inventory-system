"""ReportReconciliation — 声明式对账

第一条 side（engine vs SQL）：从 Field DSL Source 声明派生一条独立 SQL 路径，
与 ReportEngine 的正常 resolve 路径对比，发现 bug。

第二条 side 不在此文件（source_mode=both 的 DualSource verification 在引擎内）。

第三条 side（底稿 vs DSL，#265）：报送底稿（cwbb_xqykjzz 的 legacy 拼装路径）
与 DSL 字段逐行比对——底稿的利润表/现金流量表行走 legacy 直算、资产负债表
行走 DSL，同一张官方底稿两份数字必须零比对；差异只报不改真值，比对是只读的
第二意见。

设计原则：
- 独立 SQL 路径不复用 snapshot.trace_* 方法（避免继承同一 bug）
- 直接用 SQLAlchemy ORM 查 AccountMoveLine/Invoice/StockMove 等表
- 应用相同的 bucket 过滤（PNL_EXCLUDED/BUSINESS_ONLY/INTERNAL_ONLY）
- 应用相同的 cutoff（period_start/period_end 或 bs_cutoff）
- OPENING / CLASSIFIED_SUM 跳过（无法独立验证）；ESCAPE_HATCH 中三条已登记
  资产字段（ending_cash/ending_bank/inventory）走等价 SQL 第二路径（#265 验收），
  其余 ESCAPE_HATCH 跳过

输出：ReconciliationResult，包含每个字段的 engine_value / sql_value / diff / matched，
以及汇总层的验证状态 status（ReconciliationStatus 四态）——「零验证」与「全通过」
靠它区分，不靠 all_matched 布尔（#273）。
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
# 结果数据结构
# ═══════════════════════════════════════════════════════════════

class ReconciliationStatus:
    """对账验证状态（#273）：让「零验证」与「全通过」一眼可辨，不靠计数字段推导。

    四态判据，判定顺序即 if 链顺序（差异优先于覆盖面）：
    - UNVERIFIED "unverified"：verified_count == 0，没有任何字段完成独立验证，
      「通过」结论不存在。all_matched 恒为 False，界面不得显示「对账通过」。
    - MISMATCH_FOUND "mismatch_found"：verified_count > 0 且 mismatched_count > 0，
      独立验证已发现真实差异；无论覆盖面如何都是告警态，界面必须显示差异。
    - PARTIAL_VERIFIED "partial_verified"：0 < verified_count < total_count 且
      mismatched_count == 0，已验证部分全部匹配；覆盖不全，不得显示「对账通过」。
    - ALL_VERIFIED_MATCHED "all_verified_matched"：verified_count == total_count
      且 mismatched_count == 0（total_count > 0），全部字段完成独立验证且全部匹配；
      唯一允许显示「对账通过」的状态。

    不属于 backend/enums.py 的业务分类枚举（G-33 射程）：它是报表对账机制的
    内部状态机，取值只由本模块 ReconciliationResult.status 产出，无前端下拉，
    真相源与算法同文件，防止判据与取值漂移。
    """
    UNVERIFIED = "unverified"
    MISMATCH_FOUND = "mismatch_found"
    PARTIAL_VERIFIED = "partial_verified"
    ALL_VERIFIED_MATCHED = "all_verified_matched"

    VALUES = frozenset({UNVERIFIED, MISMATCH_FOUND, PARTIAL_VERIFIED, ALL_VERIFIED_MATCHED})


@dataclass
class FieldReconciliation:
    """单个字段的对账结果"""
    key: str
    label: str
    engine_value: Decimal
    sql_value: Optional[Decimal]   # None 表示跳过（ESCAPE_HATCH/OPENING 等）
    diff: Decimal
    matched: bool
    skipped: bool = False           # True 表示该字段无法独立验证
    skip_reason: str = ""
    note: str = ""                  # 附加说明（如 DualSource 切换口径）


@dataclass
class ReconciliationResult:
    """整张报表的对账结果"""
    report_type: str
    fields: List[FieldReconciliation]
    # 这一列的「第二意见」是否与底稿同源（自证）。
    # True 表示两侧用同一套算法算同一件事，比对通过不能证明口径正确，
    # 只能抓到展示层映射错与精度差；消费方不得把这种列算作「已验证」。
    self_evident: bool = False
    self_evident_reason: str = ""

    @property
    def total_count(self) -> int:
        return len(self.fields)

    @property
    def skipped_count(self) -> int:
        return sum(1 for f in self.fields if f.skipped)

    @property
    def verified_count(self) -> int:
        return self.total_count - self.skipped_count

    @property
    def matched_count(self) -> int:
        return sum(1 for f in self.fields if f.matched and not f.skipped)

    @property
    def mismatched_count(self) -> int:
        return self.verified_count - self.matched_count

    @property
    def all_matched(self) -> bool:
        """向后兼容布尔：确实验证过且已验证的全部匹配。

        判据是 verified_count > 0 且 mismatched_count == 0，不是单纯的
        mismatched_count == 0：空集上「全匹配」是空洞真，零验证时保持 True
        会让「28 行全部跳过」与「全部验证通过」在消费方眼里同形（#273 票面
        缺陷）。未验证 ≠ 通过，与 status 的 UNVERIFIED 态同口径；想知道
        纯差异计数读 mismatched_count。
        """
        return self.verified_count > 0 and self.mismatched_count == 0

    @property
    def status(self) -> str:
        """验证状态，取值见 ReconciliationStatus；消费方以本字段为唯一判据。"""
        if self.verified_count == 0:
            return ReconciliationStatus.UNVERIFIED
        if self.mismatched_count > 0:
            return ReconciliationStatus.MISMATCH_FOUND
        if self.skipped_count > 0:
            return ReconciliationStatus.PARTIAL_VERIFIED
        return ReconciliationStatus.ALL_VERIFIED_MATCHED

    def mismatches(self) -> List[FieldReconciliation]:
        return [f for f in self.fields if not f.matched and not f.skipped]

    def to_dict(self) -> dict:
        return {
            "report_type": self.report_type,
            # 顶层并列验证计数与状态：消费方（界面/助手）判「能不能显示对账通过」
            # 只读 verified_count 与 summary.status，不从计数字段自行推导（#273）。
            "verified_count": self.verified_count,
            "skipped_count": self.skipped_count,
            # 自证列的一等事实（#351）：这一列的「第二意见」与底稿同源，
            # 比对通过只说明展示层映射与精度没错，不说明口径正确。
            # 消费方据此不得把本列计入「独立验证」。
            "self_evident": self.self_evident,
            "self_evident_reason": self.self_evident_reason,
            "summary": {
                "total": self.total_count,
                "verified": self.verified_count,
                "matched": self.matched_count,
                "mismatched": self.mismatched_count,
                "skipped": self.skipped_count,
                "all_matched": self.all_matched,
                "status": self.status,
                "self_evident": self.self_evident,
            },
            "fields": [
                {
                    "key": f.key,
                    "label": f.label,
                    "engine_value": float(f.engine_value),
                    "sql_value": float(f.sql_value) if f.sql_value is not None else None,
                    "diff": float(f.diff),
                    "matched": f.matched,
                    "skipped": f.skipped,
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
                result.fields.append(FieldReconciliation(
                    key=f.key, label=f.label,
                    engine_value=eng_val, sql_value=None,
                    diff=Decimal("0"), matched=True,
                    skipped=True, skip_reason=skip_reason, note=note,
                ))
            else:
                diff = eng_val - sql_val
                # 两条独立取数路径各有舍入，容忍带见 RECONCILE_TOLERANCE
                matched = abs(diff) < RECONCILE_TOLERANCE
                result.fields.append(FieldReconciliation(
                    key=f.key, label=f.label,
                    engine_value=eng_val, sql_value=sql_val,
                    diff=diff, matched=matched, note=note,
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


# ═══════════════════════════════════════════════════════════════
# 第三条 side：报送底稿（legacy 拼装）vs DSL 字段逐行比对（#265）
# ═══════════════════════════════════════════════════════════════

# 官方报送口径的可见列：年报不报本期列，月季报不报上年列，
# 与 cwbb_xqykjzz.py 的列展示跳过逻辑同口径；隐藏列不比（不在报送面里）。
_CWBB_VISIBLE_COLUMNS = {
    "monthly": ("period", "cumulative"),
    "quarterly": ("period", "cumulative"),
    "annual": ("cumulative", "prior"),
}

# 比对列 → 底稿行金额键
_CWBB_COLUMN_AMOUNT_KEY = {
    "end": "end_amount", "start": "start_amount",
    "period": "period_amount", "cumulative": "cumulative_amount",
    "prior": "prior_amount",
}


def _draft_line_key(line) -> str:
    """行在对账载荷里的键：单一 DSL 字段用字段键，多字段求和用 + 连接，
    无 DSL 对应的行用行次键，保证消费方能按行认领。"""
    keys = getattr(line, "dsl_keys", ())
    if keys:
        return "+".join(keys)
    return f"line_{line.line_no:02d}"


def reconcile_draft_lines(*, report_type: str, column: str, lines,
                          draft_rows: List[dict],
                          dsl_values: Dict[str, Any],
                          self_evident: bool = False,
                          self_evident_reason: str = "") -> ReconciliationResult:
    """一列底稿行 vs DSL 字段逐行比对（#265 第三条 side）。

    engine_value = DSL 字段值（主路径），sql_value = 底稿行金额（第二意见）。
    容差沿用 RECONCILE_TOLERANCE（两分）：两路径各有展示层舍入，容差内视为一致；
    超容差记 mismatched，summary.status 落 mismatch_found——底稿属对外报送，
    差异只能显式暴露，不静默放过。
    展示口径（display_abs/display_negate）在比对前按映射表声明归一；口径分歧
    （exclude_opening 期初排除）不归一，原样报差异——口径分歧本身就是要暴露的。
    底稿数值与 DSL 真值一律不改：本函数只读，不派生、不调平任何一侧。
    """
    fields: List[FieldReconciliation] = []
    rows_by_line = {row.get("line_no"): row for row in draft_rows}
    amount_key = _CWBB_COLUMN_AMOUNT_KEY[column]
    for line in lines:
        key = _draft_line_key(line)
        row = rows_by_line.get(line.line_no)
        if row is None:
            fields.append(FieldReconciliation(
                key=key, label=line.name, engine_value=Decimal("0"), sql_value=None,
                diff=Decimal("0"), matched=True, skipped=True,
                skip_reason="draft_row_missing", note="底稿行缺行，无法比对"))
            continue

        dsl_keys = line.dsl_keys
        if not dsl_keys:
            legacy_keys = getattr(line, "legacy_keys", None)
            if legacy_keys is not None:
                note = ("官方表样固有无取数行" if not legacy_keys
                        else "DSL 报表定义无对应字段，第二意见覆盖不了该行")
            else:
                note = "官方表样固有无取数行"
            fields.append(FieldReconciliation(
                key=key, label=line.name, engine_value=Decimal("0"), sql_value=None,
                diff=Decimal("0"), matched=True, skipped=True,
                skip_reason="no_dsl_field", note=note))
            continue

        # 第四态（#248 D1）：有取数键但科目不在本账套的底稿行「本账套不适用」，
        # 不参与数值差异——一边空白一边 0.00 不是差异，硬比会报假差异。
        if row.get(amount_key.replace('_amount', '_status')) == 'not_applicable':
            fields.append(FieldReconciliation(
                key=key, label=line.name, engine_value=Decimal("0"), sql_value=None,
                diff=Decimal("0"), matched=True, skipped=True,
                skip_reason="not_applicable", note="底稿行不适用（本账套无对应科目），不参与数值差异"))
            continue

        missing_dsl = getattr(line, "missing_dsl", ())
        if missing_dsl:
            fields.append(FieldReconciliation(
                key=key, label=line.name, engine_value=Decimal("0"), sql_value=None,
                diff=Decimal("0"), matched=True, skipped=True,
                skip_reason="partial_dsl_coverage",
                note="底稿行含 DSL 定义没有的字段: " + "、".join(missing_dsl)))
            continue

        dsl_absent = [k for k in dsl_keys if k not in dsl_values]
        if dsl_absent:
            fields.append(FieldReconciliation(
                key=key, label=line.name, engine_value=Decimal("0"), sql_value=None,
                diff=Decimal("0"), matched=True, skipped=True,
                skip_reason="dsl_field_missing",
                note="DSL 执行结果缺字段: " + "、".join(dsl_absent)))
            continue
        dsl_val = sum((Decimal(str(dsl_values[k])) for k in dsl_keys), Decimal("0"))

        draft_raw = row.get(amount_key)
        if draft_raw is None:
            fields.append(FieldReconciliation(
                key=key, label=line.name, engine_value=dsl_val, sql_value=None,
                diff=Decimal("0"), matched=True, skipped=True,
                skip_reason="draft_row_pending", note="底稿行待确认（无数值），不与真值硬比"))
            continue

        note = ""
        if getattr(line, "display_abs", False):
            dsl_val = abs(dsl_val)
            note = "display:abs（官方表样正数列示）"
        if getattr(line, "display_negate", False):
            dsl_val = -dsl_val
            note = "display:negate（官方表样支出项正数列示）"
        if getattr(line, "exclude_opening", False):
            note = "底稿存货其中行排除未分类历史期初、DSL 含期初：口径分歧原样暴露，不归一"

        draft_val = Decimal(str(draft_raw))
        diff = dsl_val - draft_val
        matched = abs(diff) < RECONCILE_TOLERANCE
        fields.append(FieldReconciliation(
            key=key, label=line.name, engine_value=dsl_val, sql_value=draft_val,
            diff=diff, matched=matched, note=note))

    return ReconciliationResult(
        report_type=f"{report_type}@{column}", fields=fields,
        self_evident=self_evident, self_evident_reason=self_evident_reason)


def reconcile_cwbb_draft(db, account_id: int, report: dict, report_type: str) -> dict:
    """报送底稿 vs DSL 逐行比对编排（#265 第三条 side）。

    只读第二意见：底稿数值、DSL 真值、导出文件一律不改；差异进载荷由消费方
    处置（阻断或转待确认），比对侧不调平任何一侧、不做恒等凑平。
    三个报表各自按官方可见列与 DSL 同窗执行引擎；每列一个 ReconciliationResult，
    复用 #273 的 summary.status + 顶层计数控件，不造新形状。
    现金流量表底稿与比对列同走 DSL 的确认分类取数，两侧属于同一路径；比对只能
    发现展示层映射错与精度差，不能发现口径错，因此标记为自证。
    """
    from datetime import datetime

    from crud.finance._snapshot import LedgerSnapshot
    from reports.cwbb_lines import (
        CWBB_BALANCE_SHEET_LINES,
        CWBB_CASH_FLOW_LINES,
        CWBB_INCOME_STATEMENT_LINES,
    )
    from reports.definitions.balance_sheet import BALANCE_SHEET
    from reports.cash_flow_credibility import cash_flow_values
    from reports.definitions.income_statement import INCOME_STATEMENT
    from reports.engine import ReportEngine
    from utils import end_of_day

    periods = report["periods"]
    period_start = datetime.strptime(periods["period_start"], "%Y-%m-%d")
    period_end = datetime.strptime(periods["period_end"], "%Y-%m-%d")
    year_start = datetime.strptime(periods["year_start"], "%Y-%m-%d")
    prior_start = datetime.strptime(periods["prior_year_start"], "%Y-%m-%d")
    prior_end = datetime.strptime(periods["prior_year_end"], "%Y-%m-%d")
    columns = _CWBB_VISIBLE_COLUMNS[report_type]

    # ── 资产负债表：期末/年初两列，窗口与底稿拼装同参数 ──
    # 底稿的 BS 行与这里的两列都用 ReportEngine().execute(BALANCE_SHEET, ...)：
    # 两侧同源，比对只能抓展示层映射错与精度差，抓不到口径错。
    # 这是本列的一等事实（#351），不隐藏、不假装验证过——消费方据此不得把它
    # 算作独立验证（self_evident=True）。
    bs_payload = {}
    bs_snapshots = {
        "end": LedgerSnapshot(db, account_id, bs_cutoff=end_of_day(period_end)),
        "start": LedgerSnapshot(db, account_id, bs_cutoff=year_start, opening_at=year_start),
    }
    for column, snapshot in bs_snapshots.items():
        values = ReportEngine().execute(BALANCE_SHEET, snapshot)
        bs_payload[column] = reconcile_draft_lines(
            report_type="cwbb_xqykjzz.balance_sheet", column=column,
            lines=CWBB_BALANCE_SHEET_LINES, draft_rows=report["balance_sheet"],
            dsl_values=values,
            self_evident=True,
            self_evident_reason=(
                "底稿资产负债表行与比对列都由 ReportEngine 执行 BALANCE_SHEET 得出，"
                "两侧同源：本列比对只能发现展示层映射错与精度差，不能发现口径错"),
        ).to_dict()

    # ── 利润表/现金流量表：按官方可见列执行，窗口与底稿 legacy 直算同参数 ──
    is_windows = {
        "period": (period_start, period_end),
        "cumulative": (year_start, period_end),
        "prior": (prior_start, prior_end),
    }
    is_payload = {}
    for column in columns:
        start, end = is_windows[column]
        sn = LedgerSnapshot(db, account_id, bs_cutoff=end_of_day(end),
                            period_start=start, period_end=end_of_day(end))
        values = ReportEngine().execute(INCOME_STATEMENT, sn)
        is_payload[column] = reconcile_draft_lines(
            report_type="cwbb_xqykjzz.income_statement", column=column,
            lines=CWBB_INCOME_STATEMENT_LINES, draft_rows=report["income_statement"],
            dsl_values=values).to_dict()

    # 现金流窗口与底稿拼装同参数；确认分类-only 的 DSL 金额与底稿同源。
    cf_payload = {}
    for column in columns:
        start, end = is_windows[column]
        sn = LedgerSnapshot(db, account_id, bs_cutoff=start,
                            period_start=start, period_end=end_of_day(end))
        values = cash_flow_values(sn)
        cf_payload[column] = reconcile_draft_lines(
            report_type="cwbb_xqykjzz.cash_flow_statement", column=column,
            lines=CWBB_CASH_FLOW_LINES, draft_rows=report["cash_flow_statement"],
            dsl_values=values,
            self_evident=True,
            self_evident_reason=(
                "底稿现金流量表行与比对列都由 ReportEngine 按确认分类执行 CASH_FLOW 得出，"
                "两侧同源：本列比对只能发现展示层映射错与精度差，不能发现口径错"),
        ).to_dict()

    return {
        "balance_sheet": bs_payload,
        "income_statement": is_payload,
        "cash_flow_statement": cf_payload,
    }
