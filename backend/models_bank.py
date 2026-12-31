"""银行对账模型"""
from datetime import datetime
from decimal import Decimal
from sqlalchemy import Column, Integer, String, Numeric, Boolean, DateTime, Date, ForeignKey, JSON, Text
from database import Base


class BankStatement(Base):
    """银行对账单：银行原文给出的期初/期末余额与逐行发生额。

    期初/期末各自可空——银行只给了一个观察点时，另一个就是没依据，空着而不是 0。
    依据四列（来源类型/依据正文/已确认/操作人）在列上可空，只为容纳没有登记依据的
    存量行；导入命令层必填。读侧余额计算只认依据齐全且已确认的行作锚点，
    存量无依据行不当锚点，也不编造回填值。
    """
    __tablename__ = "bank_statements"
    id = Column(Integer, primary_key=True, index=True)
    bank_account_id = Column(Integer, ForeignKey("bank_accounts.id"), nullable=False)
    account_id = Column(Integer, ForeignKey("accounts.id"), nullable=False)
    period_start = Column(Date, nullable=False)
    period_end = Column(Date, nullable=False)
    opening_balance_l1 = Column(Numeric(14, 2), info={"source":"external"},
                                comment="[L1-外部] 对账单期初余额：银行给出的 period_start 日初数；没给就空着")
    closing_balance_l1 = Column(Numeric(14, 2), info={"source":"external"},
                                comment="[L1-外部] 对账单期末余额：银行给出的 period_end 日终数；没给就空着")
    # 依据来源类型说的是「这条余额是怎么录进来的」（录入方式），与 source_ref 的
    # 「来自哪张单」是两套词汇；取值唯一入口 enums.EvidenceSourceType
    basis_source_type = Column(String(30), comment="录入方式（非来源引用），取值见 enums.EvidenceSourceType")
    basis_source_detail = Column(Text, comment="依据正文：原件路径与指纹、观察时点、勾稽说明")
    basis_confirmed = Column(Boolean, comment="该余额依据是否已人工核对确认")
    operator = Column(String(50), comment="录入依据的操作者；由调用方带入")
    status = Column(String(20), default="draft")
    created_at = Column(DateTime, default=datetime.now)


class BankStatementLine(Base):
    __tablename__ = "bank_statement_lines"
    id = Column(Integer, primary_key=True, index=True)
    statement_id = Column(Integer, ForeignKey("bank_statements.id"), nullable=False, index=True)
    transaction_date_l1 = Column(Date, nullable=False, info={"source":"external"},
                                 comment="[L1-外部] 流水交易日期：对账单逐行的银行记账日")
    description = Column(String(200))
    amount_l1 = Column(Numeric(14, 2), nullable=False, info={"source":"external"},
                       comment="[L1-外部] 对账单单行发生额")  # 正=收入 负=支出
    is_fee = Column(Boolean, default=False)
    match_group_id = Column(Integer, nullable=True)
    matched_tx_ids = Column(JSON, nullable=True)


class BankReconciliation(Base):
    __tablename__ = "bank_reconciliations"
    id = Column(Integer, primary_key=True, index=True)
    bank_account_id = Column(Integer, ForeignKey("bank_accounts.id"), nullable=False)
    account_id = Column(Integer, ForeignKey("accounts.id"), nullable=False, index=True)
    # 新生成调节表永久绑定其银行原件。旧库NULL未核实，不填最近或第一条。
    statement_id = Column(Integer, ForeignKey("bank_statements.id"), nullable=True, index=True)
    supersedes_id = Column(Integer, nullable=True, comment="更正前的调节表ID")
    superseded_by_id = Column(Integer, nullable=True, comment="取代本历史表的新版本ID")
    correction_reason = Column(Text, nullable=True)
    correction_operator = Column(String(50), nullable=True)
    archived_matches = Column(JSON, nullable=True, comment="冻结原版本逐行匹配证据")
    seed_payload = Column(JSON, nullable=True, comment="调节输入版本、原次未达种子和当月账载明细摘要")
    seed_fingerprint = Column(String(64), nullable=True, comment="原次未达种子请求事实摘要；历史NULL未知")
    period = Column(String(7), nullable=False)  # YYYY-MM
    book_balance_l4 = Column(Numeric(14, 2), default=Decimal("0"), info={"source":"derived"},
                             comment="[L4-派生] 账载余额：_read_book_balance 按截止时点汇总总账银行存款科目")
    statement_balance_l1 = Column(Numeric(14, 2), default=Decimal("0"), info={"source":"external"},
                                  comment="[L1-外部] 对账单余额：建调节表时取对账单期末余额 closing_balance_l1")
    adjusted_book_l4 = Column(Numeric(14, 2), default=Decimal("0"), info={"source":"derived"},
                              comment="[L4-派生] 调节后账载余额：账载余额加减企业已记银行未记的未达账项")
    adjusted_statement_l4 = Column(Numeric(14, 2), default=Decimal("0"), info={"source":"derived"},
                                   comment="[L4-派生] 调节后对账单余额：对账单余额加减银行已记企业未记的未达账项")
    balanced = Column(Boolean, default=False)
    status = Column(String(20), default="draft")  # draft/matching/balanced/confirmed
    confirmed_at = Column(DateTime, nullable=True)
    confirmed_by = Column(String(50), nullable=True)
    created_at = Column(DateTime, default=datetime.now)


class ReconciliationItem(Base):
    __tablename__ = "reconciliation_items"
    id = Column(Integer, primary_key=True, index=True)
    reconciliation_id = Column(Integer, ForeignKey("bank_reconciliations.id"), nullable=False, index=True)
    item_type = Column(String(30), nullable=False)
    # bank_received_not_book | bank_paid_not_book
    # book_received_not_bank | book_paid_not_bank | adjustment | seed
    source_ids = Column(JSON, nullable=True)
    source_dates = Column(JSON, nullable=True)
    amount_l2 = Column(Numeric(14, 2), nullable=False, info={"source":"engine"},
                       comment="[L2-计算] 未达账项金额：对账引擎按账载与银行流水的差额分组算出")
    direction = Column(String(10), nullable=False)  # in / out
    match_group_id = Column(Integer, nullable=True)
    forced_match = Column(Boolean, default=False)
    resolved = Column(Boolean, default=False)
    resolved_in = Column(String(7), nullable=True)
    generated_move_id = Column(Integer, nullable=True)
    fee_kind = Column(String(30), nullable=True, comment="人工逐条确认的银行手续费/利息性质；旧关键词无证据")
    fee_basis = Column(Text, nullable=True, comment="人工确认逐条银行原件的依据")
    fee_confirmed_by = Column(String(50), nullable=True)
    action = Column(String(20), nullable=True)
    notes = Column(Text, nullable=True)
