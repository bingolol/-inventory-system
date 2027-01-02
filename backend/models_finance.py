"""财务模块 ORM 模型

所有新会计系统模型集中在此文件，不混入老 models.py。
"""

from datetime import datetime
from decimal import Decimal
from sqlalchemy import (
    Column, Integer, String, Numeric, Boolean, DateTime, Date, Text,
    ForeignKey, JSON, UniqueConstraint, Index, event, text
)
from sqlalchemy.orm import Session, relationship
from database import Base
from enums import AccountMoveState


class Ledger(Base):
    """账本（新会计系统，与旧 accounts 表并存）"""
    __tablename__ = "ledgers"

    id            = Column(Integer, primary_key=True)
    name          = Column(String(100), nullable=False)
    type          = Column(String(20), nullable=False)       # company / personal
    code          = Column(String(50), unique=True)
    account_uid   = Column(String(32), ForeignKey("accounts.ledger_uid"), nullable=True)
    taxpayer_type_l3 = Column(String(20), info={"source":"policy"}, comment="[L3-政策] 纳税人类型 small_scale / general")
    created_at    = Column(DateTime, default=datetime.now)


class LedgerAccount(Base):
    """会计科目（所有科目在此定义，余额仅叶子科目拥有）"""
    __tablename__ = "ledger_accounts"

    id            = Column(Integer, primary_key=True)
    ledger_id     = Column(Integer, ForeignKey("ledgers.id"), nullable=False, index=True)
    code          = Column(String(20), nullable=False)
    name          = Column(String(100), nullable=False)
    account_type  = Column(String(30), nullable=False)       # asset/liability/equity/income/expense
    parent_id     = Column(Integer, ForeignKey("ledger_accounts.id"))
    is_leaf       = Column(Boolean, default=True)
    is_active     = Column(Boolean, default=True)
    currency      = Column(String(10), default='CNY')

    created_at    = Column(DateTime, default=datetime.now)
    updated_at    = Column(DateTime, default=datetime.now, onupdate=datetime.now)

    __table_args__ = (
        UniqueConstraint("ledger_id", "code", name="uq_ledger_account_code"),
    )


class LedgerAccountBalance(Base):
    """科目余额（仅叶子科目 is_leaf=True 才有记录）"""
    __tablename__ = "ledger_account_balances"

    id                = Column(Integer, primary_key=True)
    ledger_account_id = Column(Integer, ForeignKey("ledger_accounts.id"),
                                nullable=False, unique=True, index=True)
    balance_l4        = Column(Numeric(14, 2), default=Decimal("0"), info={"source":"derived"}, comment="[L4-派生] 科目余额")
    debit_total_l4    = Column(Numeric(14, 2), default=Decimal("0"), info={"source":"derived"}, comment="[L4-派生] 借方累计")
    credit_total_l4   = Column(Numeric(14, 2), default=Decimal("0"), info={"source":"derived"}, comment="[L4-派生] 贷方累计")

    created_at        = Column(DateTime, default=datetime.now)
    updated_at        = Column(DateTime, default=datetime.now, onupdate=datetime.now)


class AccountJournal(Base):
    """日记账"""
    __tablename__ = "account_journals"

    id                 = Column(Integer, primary_key=True)
    ledger_id          = Column(Integer, ForeignKey("ledgers.id"), nullable=False, index=True)
    name               = Column(String(50), nullable=False)
    code               = Column(String(20), nullable=False)
    journal_type       = Column(String(20), nullable=False)
    default_account_id = Column(Integer, ForeignKey("ledger_accounts.id"))

    __table_args__ = (
        UniqueConstraint("ledger_id", "code", name="uq_journal_code"),
    )


class AccountMove(Base):
    """会计凭证"""
    __tablename__ = "account_moves"

    id              = Column(Integer, primary_key=True)
    ledger_id       = Column(Integer, ForeignKey("ledgers.id"), nullable=False, index=True)
    journal_id      = Column(Integer, ForeignKey("account_journals.id"))
    name            = Column(String(30))
    move_type       = Column(String(20), nullable=False)
    date_l1         = Column(Date, nullable=False, info={"source":"external"}, comment="[L1-外部] 凭证日期")
    state           = Column(String(10), default=AccountMoveState.DRAFT)
    ref             = Column(String(200))

    source_type     = Column(String(30), comment="来源单据类型（EntityType 成员值）；查询接口与 MCP 仍用 source_model 字段名；"
                                                 "30 位装不下 tax_income_prior_year_close_reversal（36 位），SQLite 不强制长度，宽度定案见 #211")
    source_id       = Column(Integer, comment="来源单据ID（与 source_type 成对）")
    tax_declaration_id = Column(Integer, nullable=True, comment="源类型明确的税申报版本ID；原period_hash不等于版本ID，旧NULL待核")
    account_period_id = Column(Integer, ForeignKey("account_periods.id"), nullable=True, index=True, comment="会计月结派生凭证的真实期间PK；旧NULL不猜")
    purchase_order_ref = Column(Integer, comment="补账凭证的采购单引用（#331）：purchase_invoice_supplement 凭证落采购单 ID，"
                                                 "供 (source_type, purchase_order_ref) 部分唯一索引把「一单一补账」"
                                                 "拦到 DB 层；其他凭证与冲红凭证为 NULL 不受约束")

    amount_total_l2   = Column(Numeric(14, 2), default=Decimal("0"), info={"source":"engine"}, comment="[L2-计算] 价税合计")
    amount_untaxed_l2 = Column(Numeric(14, 2), default=Decimal("0"), info={"source":"engine"}, comment="[L2-计算] 不含税金额")
    amount_tax_l2     = Column(Numeric(14, 2), default=Decimal("0"), info={"source":"engine"}, comment="[L2-计算] 税额")

    operator_id     = Column(Integer)
    posted_at       = Column(DateTime)

    reversed_entry_id = Column(Integer)
    is_reversal     = Column(Boolean, default=False)

    created_at      = Column(DateTime, default=datetime.now)
    updated_at      = Column(DateTime, default=datetime.now, onupdate=datetime.now)

    line_ids        = relationship("AccountMoveLine", back_populates="move",
                                   cascade="all, delete-orphan")

    __table_args__ = (
        Index("ix_move_date", "date_l1"),
        Index("ix_move_source", "source_type", "source_id"),
        Index("uq_account_moves_tax_declaration_effect", "ledger_id", "source_type", "tax_declaration_id", "is_reversal",
              unique=True, sqlite_where=text("tax_declaration_id IS NOT NULL")),
        # 一单一补账的 DB 层兜底（#331）：同一采购单至多一张正向补账凭证。
        # 只填 purchase_order_ref 的凭证受约束；冲红凭证（reverse_journal 自建 source，
        # 不带该键）恒为 NULL，天然不受限——「一经补账不再补」的口径由应用层守卫维持。
        Index("uq_account_moves_supplement_purchase", "source_type", "purchase_order_ref",
              unique=True, sqlite_where=text("purchase_order_ref IS NOT NULL")),
        # 「一流水一凭证」DB 层兜底（recognize）：利息/手续费凭证按银行流水唯一，
        # source_type='bank_entry'（来源是一条银行流水）+ source_id=流水id，与
        # CreateBankEntry 落的凭证同键同义。冲红凭证 is_reversal=1 不在索引内，
        # 可与原凭证同键共存（红冲双冲）；对账引擎凭证用 'bank_fee_entry'+调节项id，
        # 另一个键空间不受约束。
        Index("uq_account_moves_bank_entry_active", "source_type", "source_id",
              unique=True,
              sqlite_where=text("source_type = 'bank_entry' AND is_reversal = 0")),
    )


class AccountMoveLine(Base):
    """凭证分录行"""
    __tablename__ = "account_move_lines"

    id                = Column(Integer, primary_key=True)
    move_id           = Column(Integer, ForeignKey("account_moves.id"), nullable=False, index=True)
    ledger_account_id = Column(Integer, ForeignKey("ledger_accounts.id"), nullable=False, index=True)

    debit_l2          = Column(Numeric(14, 2), default=Decimal("0"), info={"source":"engine"}, comment="[L2-计算] 借方金额")
    credit_l2         = Column(Numeric(14, 2), default=Decimal("0"), info={"source":"engine"}, comment="[L2-计算] 贷方金额")

    amount_currency_l2 = Column(Numeric(14, 2), default=Decimal("0"), info={"source":"engine"}, comment="[L2-计算] 原币金额")
    currency_id       = Column(Integer)

    name              = Column(String(200))
    partner_id        = Column(Integer, index=True)
    partner_type      = Column(String(20))
    product_id        = Column(Integer)
    display_type      = Column(String(20))

    reconciled        = Column(Boolean, default=False)
    amount_residual_l2 = Column(Numeric(14, 2), default=Decimal("0"), info={"source":"engine"}, comment="[L2-计算] 未核销余额")

    move              = relationship("AccountMove", back_populates="line_ids")

    __table_args__ = (
        Index("ix_line_partner", "partner_id", "partner_type"),
    )


class AccountPartialReconcile(Base):
    """核销记录"""
    __tablename__ = "account_partial_reconciles"

    id              = Column(Integer, primary_key=True)
    ledger_id       = Column(Integer, ForeignKey("ledgers.id"), nullable=False)

    debit_move_id   = Column(Integer, ForeignKey("account_move_lines.id"), nullable=False)
    credit_move_id  = Column(Integer, ForeignKey("account_move_lines.id"), nullable=False)

    amount_l2          = Column(Numeric(14, 2), nullable=False, info={"source":"engine"},
                                comment="[L2-计算] 本笔核销金额：核销引擎按剩余应付/应收逐笔分配")
    amount_currency_l2 = Column(Numeric(14, 2), default=Decimal("0"), info={"source":"engine"},
                                comment="[L2-计算] 核销金额的原币口径")

    created_at      = Column(DateTime, default=datetime.now)


class AccountPeriod(Base):
    """会计期间"""
    __tablename__ = "account_periods"

    id              = Column(Integer, primary_key=True)
    ledger_id       = Column(Integer, ForeignKey("ledgers.id"), nullable=False)
    name            = Column(String(20))
    date_start      = Column(Date, nullable=False)
    date_end        = Column(Date, nullable=False)
    state           = Column(String(10), default='draft')

    cost_closed     = Column(Boolean, default=False)
    profit_closed   = Column(Boolean, default=False)
    depreciation_done = Column(Boolean, default=False)
    estimate_reversed = Column(Boolean, default=False)

    __table_args__ = (
        UniqueConstraint("ledger_id", "name", name="uq_period_name"),
    )


class VoucherSequence(Base):
    """凭证号序列"""
    __tablename__ = "voucher_sequences"

    id           = Column(Integer, primary_key=True)
    ledger_id    = Column(Integer, ForeignKey("ledgers.id"), nullable=False)
    journal_code = Column(String(20), nullable=False)
    year         = Column(Integer, nullable=False)
    last_number  = Column(Integer, default=0)

    __table_args__ = (
        UniqueConstraint("ledger_id", "journal_code", "year", name="uq_voucher_seq"),
    )


def generate_voucher_number(db: Session, ledger_id: int, journal_code: str, date_str: str) -> str:
    """原子性生成凭证号（悲观锁，允许断号）"""
    year = int(date_str[:4])

    seq = db.query(VoucherSequence).filter(
        VoucherSequence.ledger_id == ledger_id,
        VoucherSequence.journal_code == journal_code,
        VoucherSequence.year == year,
    ).with_for_update().first()

    if not seq:
        seq = VoucherSequence(
            ledger_id=ledger_id,
            journal_code=journal_code,
            year=year,
            last_number=0,
        )
        db.add(seq)
        db.flush()

    seq.last_number += 1
    return f"{journal_code}-{year}-{seq.last_number:04d}"


class SaleReturn(Base):
    """销售退货"""
    __tablename__ = "sale_returns"

    id                = Column(Integer, primary_key=True)
    ledger_id         = Column(Integer, ForeignKey("ledgers.id"), nullable=False)
    return_no         = Column(String(30), nullable=False)
    original_order_id = Column(Integer, ForeignKey("sale_orders.id"))
    customer_id       = Column(Integer, ForeignKey("customers.id"))
    total_with_tax_l1 = Column(Numeric(12, 2), nullable=False, info={"source":"external"},
                               comment="[L1-外部] 退货单含税合计：建单时按退货明细（数量×单价+税额）汇总的单据口径")
    return_date_l1    = Column(DateTime, nullable=False, info={"source":"external"},
                               comment="[L1-外部] 退货日期：建退货单时录入的业务日期")
    reason            = Column(Text)
    status            = Column(String(20), default='draft')
    refund_status     = Column(String(20), default='pending')
    receipt_id        = Column(Integer)
    move_id           = Column(Integer, ForeignKey("account_moves.id"))
    idempotency_key = Column(String(128), nullable=True, comment="真实用户原次退货尝试；旧NULL不猜")
    request_fingerprint = Column(String(64), nullable=True, comment="该原次退货输入不可变事实摘要")
    __table_args__ = (
        Index("uq_sale_returns_request", "ledger_id", "idempotency_key", unique=True,
              sqlite_where=text("idempotency_key IS NOT NULL")),
    )


    items             = relationship("SaleReturnItem", back_populates="return_order")


class SaleReturnItem(Base):
    """销售退货明细"""
    __tablename__ = "sale_return_items"

    id         = Column(Integer, primary_key=True)
    return_id  = Column(Integer, ForeignKey("sale_returns.id"), nullable=False)
    product_id = Column(Integer, ForeignKey("products.id"), nullable=False)
    quantity_l1 = Column(Integer, nullable=False, info={"source":"external"},
                         comment="[L1-外部] 退货数量")
    unit_price_l1 = Column(Numeric(12, 6), nullable=False, info={"source":"external"},
                           comment="[L1-外部] 退货行不含税单价")
    tax_rate_l1   = Column(Numeric(12, 2), nullable=False, info={"source":"external"},
                           comment="[L1-外部] 退货行税率：随单据录入，不取政策主数据现值")
    total_price_l1 = Column(Numeric(12, 2), nullable=False, info={"source":"external"},
                            comment="[L1-外部] 退货行不含税金额")

    return_order = relationship("SaleReturn", back_populates="items")


class PurchaseReturn(Base):
    """采购退货"""
    __tablename__ = "purchase_returns"

    id                = Column(Integer, primary_key=True)
    ledger_id         = Column(Integer, ForeignKey("ledgers.id"), nullable=False)
    return_no         = Column(String(30), nullable=False)
    original_order_id = Column(Integer, ForeignKey("purchase_orders.id"))
    supplier_id       = Column(Integer, ForeignKey("suppliers.id"))
    total_with_tax_l1 = Column(Numeric(12, 2), nullable=False, info={"source":"external"},
                               comment="[L1-外部] 退货单含税合计：建单时按退货明细（数量×单价+税额）汇总的单据口径")
    return_date_l1    = Column(DateTime, nullable=False, info={"source":"external"},
                               comment="[L1-外部] 退货日期：建退货单时录入的业务日期")
    reason            = Column(Text)
    status            = Column(String(20), default='draft')
    refund_status     = Column(String(20), default='pending')
    payment_id        = Column(Integer)
    move_id           = Column(Integer, ForeignKey("account_moves.id"))
    idempotency_key = Column(String(128), nullable=True, comment="真实用户原次退货尝试；旧NULL不猜")
    request_fingerprint = Column(String(64), nullable=True, comment="该原次退货输入不可变事实摘要")
    __table_args__ = (
        Index("uq_purchase_returns_request", "ledger_id", "idempotency_key", unique=True,
              sqlite_where=text("idempotency_key IS NOT NULL")),
    )



class BadDebt(Base):
    """坏账记录"""
    __tablename__ = "bad_debts"

    id                = Column(Integer, primary_key=True)
    ledger_id         = Column(Integer, ForeignKey("ledgers.id"), nullable=False)
    partner_id        = Column(Integer, nullable=False)
    partner_type      = Column(String(20), nullable=False)
    original_amount_l1 = Column(Numeric(14, 2), nullable=False, info={"source":"external"},
                                comment="[L1-外部] 坏账对应的原始应收/应付金额")
    bad_amount_l1      = Column(Numeric(14, 2), nullable=False, info={"source":"external"},
                                comment="[L1-外部] 认定并核销的坏账金额")
    reason            = Column(Text, nullable=False)
    status            = Column(String(20), default='pending')

    # 小企业准则不计提坏账准备,只有 writeoff 核销凭证
    writeoff_move_id  = Column(Integer, ForeignKey("account_moves.id"))

    created_at        = Column(DateTime, default=datetime.now)


class PurchaseEstimate(Base):
    """暂估入库"""
    __tablename__ = "purchase_estimates"

    id              = Column(Integer, primary_key=True)
    ledger_id       = Column(Integer, ForeignKey("ledgers.id"), nullable=False)
    supplier_id     = Column(Integer, ForeignKey("suppliers.id"), nullable=False)
    estimate_no     = Column(String(30), nullable=False)
    estimate_date_l1 = Column(Date, nullable=False, info={"source":"external"},
                              comment="[L1-外部] 暂估入库日期")
    total_amount_l1  = Column(Numeric(12, 2), nullable=False, info={"source":"external"},
                              comment="[L1-外部] 暂估金额合计（不含税）：建暂估单时按明细汇总")
    status          = Column(String(20), default='estimated')

    estimate_move_id = Column(Integer, ForeignKey("account_moves.id"))
    reverse_move_id  = Column(Integer, ForeignKey("account_moves.id"))
    invoice_id      = Column(Integer)

    items           = relationship("PurchaseEstimateItem", back_populates="estimate")


class PurchaseEstimateItem(Base):
    """暂估入库明细"""
    __tablename__ = "purchase_estimate_items"

    id         = Column(Integer, primary_key=True)
    estimate_id = Column(Integer, ForeignKey("purchase_estimates.id"), nullable=False)
    product_id = Column(Integer, ForeignKey("products.id"), nullable=False)
    quantity_l1 = Column(Integer, nullable=False, info={"source":"external"},
                         comment="[L1-外部] 暂估数量")
    unit_price_l1 = Column(Numeric(12, 6), nullable=False, info={"source":"external"},
                           comment="[L1-外部] 暂估不含税单价")
    total_price_l1 = Column(Numeric(12, 2), nullable=False, info={"source":"external"},
                            comment="[L1-外部] 暂估行不含税金额")

    estimate   = relationship("PurchaseEstimate", back_populates="items")


# ═══════════════════════════════════════════════════════════
# 税务申报声明（L1 外部输入）
# ═══════════════════════════════════════════════════════════

OUTPUT_TAX_SEMANTICS_INVOICE_TAX_TOTAL = "invoice_tax_total"


class VATDeclaration(Base):
    """增值税申报声明（L1）— 用户提交时锁定快照"""
    __tablename__ = "vat_declarations"

    id                  = Column(Integer, primary_key=True)
    account_id          = Column(Integer, nullable=False, index=True)
    period              = Column(String(10), nullable=False)
    taxpayer_type       = Column(String(20), nullable=False)
    # DeclareVAT supplies all calculated amounts explicitly. A missing
    # historical amount remains unknown, not a fabricated zero.
    total_revenue_l1    = Column(Numeric(14, 2), info={"source":"external"},
                                 comment="[L1-外部] 本期销售额：DeclareVAT 申报时按政策计算结果固化的申报表口径")
    output_tax_l1       = Column(Numeric(14, 2), info={"source":"external"},
                                 comment="[L1-外部] 销项税额：本期销项发票票面税额合计，DeclareVAT 申报时固化")
    output_tax_special_l1 = Column(Numeric(14, 2), nullable=True,
                                   comment="[L1-外部] 专票票面税额合计：小规模销项核对基数；一般纳税人与存量快照为 NULL")
    output_tax_semantics = Column(String(20), nullable=True,
                                  comment="output_tax_l1 口径：invoice_tax_total=票面税额合计；NULL=旧口径待回填")
    input_tax_l1        = Column(Numeric(14, 2), info={"source":"external"},
                                 comment="[L1-外部] 进项税额：本期已认证增值税专用发票的可抵扣税额合计，DeclareVAT 申报时固化")
    vat_payable_l1      = Column(Numeric(14, 2), info={"source":"external"},
                                 comment="[L1-外部] 计算建议应纳增值税：DeclareVAT 按政策与发票汇总算出，缺申报证时作缴款基准回落")
    declared_vat_l1     = Column(Numeric(14, 2), nullable=True,
                                 comment="[L1-外部] 实际申报应缴数（申报表口径）；NULL=缺证，缴款基准回落计算建议 vat_payable_l1")
    carry_forward_l1    = Column(Numeric(14, 2), info={"source":"external"},
                                 comment="[L1-外部] 期末留抵税额：由 compute_carry_forward 算出，DeclareVAT 申报时固化")
    period_start        = Column(Date, nullable=False)
    period_end          = Column(Date, nullable=False)
    declared_at         = Column(DateTime, nullable=True,
                                 comment="实际申报日期；缺证时为 NULL，录入时间由 created_at/snapshot_at 承担")
    source_evidence     = Column(Text, default="", comment="申报查询页/回执等来源证据")
    form_version        = Column(String(10), nullable=True,
                                 comment="申报表版本：2026=旧表（税款所属期 < 2027-01-01）；"
                                         "2027=公告 2026 年第 24 号新表；NULL=本列上线前的存量快照，版本未记录")
    verification_status = Column(String(20), nullable=False,
                                 comment="证据核实状态：verified=已核实 / pending=待核（按 declared_vat_l1 有无判定）")
    snapshot_at         = Column(DateTime, default=datetime.now)
    created_at          = Column(DateTime, default=datetime.now)

    # Historical facts remain immutable. Legacy records retain their known content,
    # with no invented previous version or correction basis.
    is_current = Column(Boolean, nullable=False, default=True, server_default=text("1"))
    supersedes_id = Column(Integer, ForeignKey("vat_declarations.id"), nullable=True)
    revision_reason = Column(Text, nullable=True)
    revision_request_digest = Column(String(64), nullable=True)

    __table_args__ = (
        UniqueConstraint("supersedes_id", name="uq_vat_declaration_period_previous"),
        Index("uq_vat_declaration_period_active", "account_id", "period", unique=True, sqlite_where=text("is_current = 1")),
    )


class VatBusinessInfo(Base):
    """增值税申报表业务信息表（公告 2026 年第 24 号，2027-01-01 起）

    采集纳税人对自身业务的**自述标签**（101～107 七组），驱动税局端的简化定制服务。
    本系统不做动态表单生成，标签用于两件事：
    (a) 判断某栏次是否适用——如 107 勾了「加计抵减」而本系统无该事实，缺口原因要据此改写；
    (b) 给缺口标注更准确的原因，而不是笼统说「本账套无此业务」。

    **红线：所有标签列都可空且无默认值。** 未采集就是 NULL，不默认「非汇总纳税」
    「内销业务」——默认值会让缺口看起来像已确认的事实（单一真相源原则 §2.9、G-40）。

    唯一例外：`taxpayer_qualification` 可从 TaxpayerTypeHistory 按属期推导，
    推导时 `taxpayer_qualification_source` 记来源（`derived:taxpayer_type_history`），
    人工确认后改为 `manual`。不得出现「推导值冒充人工确认」。
    """
    __tablename__ = "vat_business_info"

    id                      = Column(Integer, primary_key=True)
    account_id              = Column(Integer, nullable=False, index=True)
    period                  = Column(String(10), nullable=False, comment="税款所属期，如 2027-Q1")

    # 101 办理事项
    filing_item             = Column(String(30), nullable=True,
                                     comment="办理事项：vat_declaration / prepay；NULL=未采集")
    filing_frequency        = Column(String(20), nullable=True,
                                     comment="按期/按次纳税；NULL=未采集")

    # 102 申报类型
    declaration_type        = Column(String(30), nullable=True,
                                     comment="申报类型：normal / correction_full / ...；NULL=未采集")

    # 103 汇总纳税情况
    consolidation           = Column(String(40), nullable=True,
                                     comment="增值税汇总纳税情况；NULL=未采集（不默认「非汇总纳税」）")

    # 104 纳税人资格（可从身份历史推导，推导时记来源）
    taxpayer_qualification  = Column(String(20), nullable=True,
                                     comment="一般纳税人 / 小规模纳税人；NULL=未采集")
    taxpayer_qualification_effective_from = Column(Date, nullable=True,
                                                   comment="一般纳税人有效期起")
    taxpayer_qualification_source = Column(String(40), nullable=True,
                                           comment="来源：manual=人工确认 / "
                                                   "derived:taxpayer_type_history=按属期从身份历史推导")

    # 105 业务类型（可多选，JSON 数组）
    business_types          = Column(JSON, nullable=True,
                                     comment="业务类型多选，存值列表；NULL=未采集（不默认「内销业务」）")

    # 106 特殊纳税人类型（可多选）
    special_taxpayer_types  = Column(JSON, nullable=True,
                                     comment="特殊纳税人类型多选；NULL=未采集")

    # 107 适用政策类型（可多选）
    policy_types            = Column(JSON, nullable=True,
                                     comment="适用政策类型多选；NULL=未采集")

    notes                   = Column(Text, default="")
    created_at              = Column(DateTime, default=datetime.now)
    updated_at              = Column(DateTime, default=datetime.now, onupdate=datetime.now)

    __table_args__ = (
        UniqueConstraint("account_id", "period", name="uq_vat_business_info_period"),
    )


class SurchargeDeclaration(Base):
    """附加税申报声明（L1）— 用户录入的实际值，录入即过账"""
    __tablename__ = "surcharge_declarations"

    id                        = Column(Integer, primary_key=True)
    account_id                = Column(Integer, nullable=False, index=True)
    period                    = Column(String(10), nullable=False)
    vat_declaration_id        = Column(Integer, nullable=False)
    # The declaration command supplies the source and every component.
    # Do not turn absent external evidence into a zero-valued tax fact.
    vat_payable_l1               = Column(Numeric(14, 2), info={"source":"external"},
                                          comment="[L1-外部] 计税依据：附加税申报时取增值税申报的应纳/实缴增值税额")
    urban_construction_tax_l1    = Column(Numeric(14, 2), info={"source":"external"},
                                          comment="[L1-外部] 城市维护建设税：申报表口径的实缴金额，录入时固化")
    education_surcharge_l1       = Column(Numeric(14, 2), info={"source":"external"},
                                          comment="[L1-外部] 教育费附加：申报表口径的实缴金额，录入时固化")
    local_education_surcharge_l1 = Column(Numeric(14, 2), info={"source":"external"},
                                          comment="[L1-外部] 地方教育附加：申报表口径的实缴金额，录入时固化")
    total_l1                     = Column(Numeric(14, 2), info={"source":"external"},
                                          comment="[L1-外部] 附加税合计：三项附加相加的申报单口径，录入时固化")
    declared_at               = Column(DateTime, nullable=True,
                                        comment="实际申报日期；缺证时为 NULL 并标待核，录入时间由 created_at 承担")
    source_evidence           = Column(Text, default="", comment="申报查询页/回执等来源证据")
    verification_status       = Column(String(20), nullable=False,
                                        comment="证据核实状态：verified=已核实 / pending=待核")
    notes                     = Column(Text, default="")
    status                    = Column(String(20), default="posted")
    created_at                = Column(DateTime, default=datetime.now)

    # Historical facts remain immutable. Legacy records retain their known content,
    # with no invented previous version or correction basis.
    is_current = Column(Boolean, nullable=False, default=True, server_default=text("1"))
    supersedes_id = Column(Integer, ForeignKey("surcharge_declarations.id"), nullable=True)
    revision_reason = Column(Text, nullable=True)
    revision_request_digest = Column(String(64), nullable=True)

    __table_args__ = (
        UniqueConstraint("supersedes_id", name="uq_surcharge_declaration_period_previous"),
        Index("uq_surcharge_declaration_period_active", "account_id", "period", unique=True, sqlite_where=text("is_current = 1")),
    )


class IncomeTaxDeclaration(Base):
    """企业所得税预缴申报声明 — 外部申报事实 + 系统测算对照字段

    官方申报字段（实际应纳、累计应纳、累计已预缴、减免、应补退、特定业务预缴）
    传入即原样保存为外部申报事实；未录入的官方列保持 NULL（缺项待核），
    不得用系统测算值或 0 顶替。fact_source 区分官方事实行与旧口径行。
    收入/成本/利润/税率等系统测算字段属于申报表录入侧的对照槽位（层级看列名后缀 _l1，
    来源标注 info source=engine 说明值由引擎填充），只作差异对照，
    不冒充外部申报值。实际缴款额由 Payment(tax_type='income_tax') 单独记录。
    A200000 口径：第30行为本年累计已预缴所得税额，第32行为本期应补（退）所得税额。
    """
    __tablename__ = "income_tax_declarations"

    id                              = Column(Integer, primary_key=True)
    account_id                      = Column(Integer, nullable=False, index=True)
    period                          = Column(String(10), nullable=False, comment="YYYY-Qn 季度预缴 或 YYYY 年度汇算清缴")
    period_start                    = Column(Date, nullable=False)
    period_end                      = Column(Date, nullable=False)
    income_type                     = Column(String(20), nullable=False)
    operating_revenue_l1            = Column(Numeric(14, 2), default=Decimal("0"), info={"source":"engine"},
                                             comment="[L1-外部] 申报表录入侧对照槽位，值由系统测算填充，不冒充外部申报值")
    operating_cost_l1               = Column(Numeric(14, 2), default=Decimal("0"), info={"source":"engine"},
                                             comment="[L1-外部] 申报表录入侧对照槽位，值由系统测算填充，不冒充外部申报值")
    tax_and_surcharge_l1            = Column(Numeric(14, 2), default=Decimal("0"), info={"source":"engine"},
                                             comment="[L1-外部] 申报表录入侧对照槽位，值由系统测算填充，不冒充外部申报值")
    operating_expenses_l1           = Column(Numeric(14, 2), default=Decimal("0"), info={"source":"engine"},
                                             comment="[L1-外部] 申报表录入侧对照槽位，值由系统测算填充，不冒充外部申报值")
    actual_profit_l1                = Column(Numeric(14, 2), default=Decimal("0"), info={"source":"engine"},
                                             comment="[L1-外部] 申报表录入侧对照槽位，值由系统测算填充，不冒充外部申报值")
    tax_rate_l1                     = Column(Numeric(8, 4), default=Decimal("0"), info={"source":"engine"},
                                             comment="[L1-外部] 申报表录入侧对照槽位，值由系统测算填充，不冒充外部申报值")
    tax_payable_l1                  = Column(Numeric(14, 2), info={"source":"external"},
                                             comment="[L1-外部] 申报口径应纳税额（A200000 第27行/A100000 第30行）＝官方实际应纳+官方减免；"
                                                     "两官方成分齐备时为官方和，任一缺失为空")
    reduction_amount_l1             = Column(Numeric(14, 2), info={"source":"external"},
                                             comment="[L1-外部] 减免所得税额（A200000 第28行/A100000 第31行）官方申报事实；"
                                                     "未录入为空，不取系统测算减免顶替")
    actual_tax_payable_l1           = Column(Numeric(14, 2), info={"source":"external"},
                                             comment="[L1-外部] 实际应纳所得税额（A200000 第27−28行/A100000 第36行，本年累计口径）"
                                                     "官方申报事实；未录入为空，不取系统测算值顶替")
    cumulative_actual_tax_payable_l1 = Column(Numeric(14, 2), nullable=True, info={"source":"external"},
                                             comment="[L1-外部] 本年累计实际应纳所得税额（1月1日至属期末累计口径）；"
                                                     "新口径存官方实际应纳同值，未录入官方时为空；旧快照由系统推定落库（GT-D12），标旧口径待核")
    declared_prepaid_cumulative_l1  = Column(Numeric(14, 2), info={"source":"external"},
                                             comment="[L1-外部] 本年累计已预缴所得税额（A200000 第30行/A100000 第37行）官方申报事实；未录入为空")
    special_business_prepaid_l1     = Column(Numeric(14, 2), default=Decimal("0"), info={"source":"external"},
                                             comment="[L1-外部] 特定业务预缴（征）所得税额（A200000 第31行；A100000 无此行填 0）")
    tax_supplement_l1               = Column(Numeric(14, 2), info={"source":"external"},
                                             comment="[L1-外部] 应补（退）所得税额（A200000 第32行/A100000 第38行）官方申报事实；"
                                                     "未录入为空并标缺项待核；负数为多缴/退税语义")
    fact_source                     = Column(String(20), nullable=True,
                                             comment="申报事实来源状态：official=官方申报录入口径（非空官方列按官方事实读，空列缺项待核）；"
                                                     "NULL=旧口径快照（官方列来自系统推定或旧订正，来源不明，读侧标旧口径待核）")
    form_version                    = Column(String(50), default="", comment="申报表版本/表单编号")
    source_evidence                 = Column(Text, default="", comment="申报表/回执等来源证据")
    notes                           = Column(Text, default="")
    declared_at                     = Column(DateTime, nullable=True,
                                             comment="实际申报日期；缺证为空，不写录入时间冒充")
    snapshot_at                     = Column(DateTime, default=datetime.now)
    created_at                      = Column(DateTime, default=datetime.now)

    # Historical facts remain immutable. Legacy records retain their known content,
    # with no invented previous version or correction basis.
    is_current = Column(Boolean, nullable=False, default=True, server_default=text("1"))
    supersedes_id = Column(Integer, ForeignKey("income_tax_declarations.id"), nullable=True)
    revision_reason = Column(Text, nullable=True)
    revision_request_digest = Column(String(64), nullable=True)

    __table_args__ = (
        UniqueConstraint("supersedes_id", name="uq_income_tax_declaration_period_previous"),
        Index("uq_income_tax_declaration_period_active", "account_id", "period", unique=True, sqlite_where=text("is_current = 1")),
    )


class TaxPaymentRegistration(Base):
    """税款缴款登记（L1）— 外部缴款事实先登记，登记≠过账

    与三张申报表同形：account_id 隔离 + verification_status 派生惯例
    （清单空=verified、非空=pending）。实缴与申报是两个口径：金额、来源证据、
    日期各自分列保留，不互相覆盖；字段级缺证走 unverified_fields（字段名清单）。
    本表不生成凭证、不写 Payment；转付款由 T2 命令填 payment_id 并置 status=converted。
    """
    __tablename__ = "tax_payment_registrations"

    id                          = Column(Integer, primary_key=True, index=True)
    account_id                  = Column(Integer, nullable=False, index=True, comment="所属账本")
    tax_type                    = Column(String(20), nullable=False,
                                         comment="缴款税种: vat/surcharge/income_tax/iit")
    tax_period                  = Column(String(10), nullable=False,
                                         comment="缴款属期: YYYY-MM / YYYY-Qn / YYYY(所得税年度)")
    declaration_id = Column(Integer, nullable=True, comment="明确的原税种申报版本；旧NULL待核，不按金额或期间猜")
    amount_l1                   = Column(Numeric(12, 2), nullable=False,
                                         comment="[L1-外部] 实缴金额", info={"source":"external"})
    declared_amount_l1          = Column(Numeric(14, 2), nullable=True,
                                         comment="[L1-外部] 登记时手录的申报表口径金额；NULL=缺证待核",
                                         info={"source":"external"})
    tax_office_query_date_l1    = Column(Date, nullable=True,
                                         comment="[L1-外部] 税务查询日期：电子税务局查得的缴款日", info={"source":"external"})
    personal_payment_date_l1    = Column(Date, nullable=True,
                                         comment="[L1-外部] 个人付款日期：与税务查询日并存，不覆盖任何一方", info={"source":"external"})
    payer_name_l1               = Column(String(100), nullable=True,
                                         comment="[L1-外部] 实际付款人姓名（自由填写）", info={"source":"external"})
    source_evidence             = Column(Text, default="", comment="实缴来源证据：缴款书/电子税务局回执等")
    declared_source_evidence    = Column(Text, default="", comment="申报来源证据：申报查询页/回执等")
    declared_date               = Column(Date, nullable=True,
                                         comment="申报日期：申报表口径金额对应的申报日；缺证为空")
    date_relation_note          = Column(Text, nullable=True,
                                         comment="日期关系确认说明：双日期不同时人工确认两者各自真实的核对依据；空=未确认")
    unverified_fields           = Column(JSON, nullable=False,
                                         comment="待核字段名清单（字段级待核）；空=整行 verified；写入端必赋值，不设列默认值")
    verification_status         = Column(String(20), nullable=False,
                                         comment="证据核实状态：verified=unverified_fields 空 / pending=非空；由清单派生，不独立维护")
    registration_request_digest = Column(String(64), nullable=True, comment="原请求摘要；旧NULL未知、补录不改变初次请求")
    idempotency_key             = Column(String(120), nullable=True,
                                         comment="业务幂等键；同账本唯一，重复提交返回原登记")
    status                      = Column(String(20), nullable=False,
                                         comment="登记状态: registered=已登记 / converted=已转付款；写入端必赋值，不设列默认值")
    payment_id                  = Column(Integer, nullable=True,
                                         comment="转付款后的 Payment.id；T2 填语义，本票只建列")
    created_at                  = Column(DateTime, default=datetime.now)
    updated_at                  = Column(DateTime, default=datetime.now, onupdate=datetime.now)

    __table_args__ = (
        Index("uq_tax_payment_registrations_account_idempotency", "account_id", "idempotency_key",
              unique=True, sqlite_where=text("idempotency_key IS NOT NULL")),
    )

    @property
    def date_relation_status(self) -> str:
        """双日期关系派生（唯一真相源，各消费方共用）：字段齐全≠关系已核实。

        不同且未确认=pending；不同且已填写确认说明=confirmed；相同=consistent；
        任一日期缺证=incomplete（由字段级 unverified_fields 覆盖，不重复提示）。
        """
        if self.tax_office_query_date_l1 is None or self.personal_payment_date_l1 is None:
            return "incomplete"
        if self.tax_office_query_date_l1 == self.personal_payment_date_l1:
            return "consistent"
        if self.date_relation_note and self.date_relation_note.strip():
            return "confirmed"
        return "pending"


# ═══════════════════════════════════════════════════════════
# 小微资格期间事实（L1 外部输入）
# ═══════════════════════════════════════════════════════════


class EntityQualificationFact(Base):
    """小型微利资格期间事实 — 按所属期保存小微资格资料（L1 外部输入）

    与 Account.employee_count_l3/total_assets_l3（账本当前参考值）分工：本表按
    「口径 + 年度（+季度）」逐期保存申报表里的资格事实，当前配置覆盖不了历史。
    取数唯一入口在 policy/qualification.py 的 resolve_qualification（口径选择、
    冲突降级都在那边），接口、前端与 AI 助手共用，不各自判优惠。

    录入口径（对齐 a0f9595f 官方申报事实）：原表字段原样保存，缺项保持 NULL
    标待核，不用 0 或推算值顶替（G-40：0 是金额值不是空值）。资产金额录入必须
    值 + 单位（元/万元）成对显式传入，落库统一换算成元，asset_input_text 保留
    原表表述（如「0.18万元」）。原表「已申报小微」勾选是申报事实，原样保留；
    能否用于账内计提由 verify_status 决定。同口径同所属期冲突行都保留（各自
    带来源），由 resolver 降级待核，不由程序任选一条。
    """
    __tablename__ = "entity_qualification_facts"

    id                   = Column(Integer, primary_key=True)
    account_id           = Column(Integer, ForeignKey("accounts.id"), nullable=False, index=True,
                                  comment="所属账本")
    caliber              = Column(String(20), nullable=False,
                                  comment="期间口径: prepayment(季度预缴) / annual(年度汇算清缴)")
    year                 = Column(Integer, nullable=False, comment="所属年度")
    quarter              = Column(Integer, nullable=True,
                                  comment="季度 1-4；annual 行为 NULL（年度口径不分季）")
    employee_count       = Column(Integer, nullable=True,
                                  comment="[L1-外部] 从业人数（人，含劳务派遣）；未采集为 NULL，不代填 0",
                                  info={"source": "external"})
    total_assets_yuan    = Column(Numeric(18, 2), nullable=True,
                                  comment="[L1-外部] 资产总额（元，统一落库单位）；未采集为 NULL",
                                  info={"source": "external"})
    asset_input_text     = Column(String(50), nullable=True,
                                  comment="[L1-外部] 原表资产原样表述（如「0.18万元」），换算凭据")
    asset_input_unit     = Column(String(10), nullable=True,
                                  comment="[L1-外部] 录入时显式申报的资产单位: 元/万元（万元→元换算凭据）")
    industry_restricted  = Column(Boolean, nullable=True,
                                  comment="[L1-外部] 行业是否属限制或禁止行业：True=限制禁止 / False=非限制禁止 / NULL=未核实")
    industry_source      = Column(String(200), nullable=True,
                                  comment="[L1-外部] 行业判定依据出处（如「A000000 第3页」）")
    small_micro_declared = Column(Boolean, nullable=True,
                                  comment="[L1-外部] 原表「已申报小微」勾选：申报事实原样保留，可独立于核实状态")
    source_file          = Column(String(200), nullable=True,
                                  comment="[L1-外部] 来源文件（如「2025年度企业所得税申报表」）")
    source_location      = Column(String(200), nullable=True,
                                  comment="[L1-外部] 来源位置（如「A000000 第3页」）")
    verify_status        = Column(String(20), nullable=False,
                                  comment="核实状态三态: qualified(已核实符合) / disqualified(已核实不符合) / "
                                          "pending_review(资料待核)；缺值/冲突都是 pending_review，不当不符合")
    verify_note          = Column(Text, nullable=True,
                                  comment="核实说明（如「Q4 表与年度表冲突」「人工核实行业受限」）")
    created_at           = Column(DateTime, default=datetime.now)
    updated_at           = Column(DateTime, default=datetime.now, onupdate=datetime.now)

    __table_args__ = (
        # 同口径同所属期唯一（重复录入明确报错，不静默覆盖）。SQLite 对 NULL 不去重：
        # 普通 UniqueConstraint 拦不住 annual 行（quarter=NULL）的重复，按 ccf61297
        # 「一流水一凭证」的表达式部分索引做法拆两条：季度行与年度行各一条 DB 层兜底，
        # 服务层另有先查后插的友好报错。
        Index("uq_qualification_fact_quarter", "account_id", "caliber", "year", "quarter",
              unique=True, sqlite_where=text("quarter IS NOT NULL")),
        Index("uq_qualification_fact_annual", "account_id", "caliber", "year",
              unique=True, sqlite_where=text("quarter IS NULL")),
    )


# ═══════════════════════════════════════════════════════════
# before_update 事件：会计凭证真相源禁止 UPDATE
# ═══════════════════════════════════════════════════════════

@event.listens_for(AccountMove, 'before_update')
def prevent_account_move_update(mapper, connection, target):
    from sqlalchemy import inspect
    from errors import BusinessError, ErrorCode

    attrs = inspect(target).attrs
    changed = {attr.key for attr in attrs if attr.history.has_changes()}
    if (changed == {"state"} and attrs.state.history.deleted == ["draft"]
            and target.state == "posted"):
        return
    raise BusinessError(
        code=ErrorCode.DATA_INTEGRITY_ERROR,
        data={"details": "AccountMove 是会计凭证真相源，一经生成严禁修改"}
    )


# AccountMoveLine 需核销时更新 amount_residual/reconciled，不做全拦
