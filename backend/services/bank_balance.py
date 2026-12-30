"""银行流水逐笔余额的读侧唯一计算入口。

余额由「带来源的银行余额依据 + 该账户账内全部流水」正算/倒算得出：
- 不读 balance_after_l4（那是录入顺序缓存，补录历史流水时与银行该时点余额不符）；
- 不拿 BankAccount.balance_l4 倒推期初，再把倒推值冒充银行原文；
- 没有依据就显式标未知，不回退缓存、不折成 0（0 是金额值不是空值）。

排序口径：主排序按交易时间；同一时点定不了先后时按录入时间 created_at 兜底，
再按账内 ID。这是账内计算顺序，不是银行原文序号，界面必须按此口径标注。

冲红口径：资金事件视图——原笔与反向镜像各算一次，各按自己的业务日期。
只过滤 is_reversed 会留下镜像单边，造成重复扣减。

累计范围：先取该账户全部流水算完逐笔余额，调用方才做筛选与分页，
所以同一笔的计算余额不随页码、页大小或筛选条件变化。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Optional

from sqlalchemy.orm import Session

from enums import (
    BankBalanceStatus,
    EVIDENCE_SOURCE_TYPE_LABELS,
    TransactionType,
)
from lineage import reads
from models import BankTransaction
from models_bank import BankStatement, BankStatementLine
from utils import Q2, to_decimal
from utils.price import ROUND_HALF_UP

# 排序依据的人话口径：随每个计算结果一起发出，界面不另抄一份说明
ORDER_BASIS_NOTE = (
    "按交易时间排序；同一时点按录入时间先后，再按账内编号。"
    "这是账内计算顺序，不是银行原文的交易序号。"
)

# 依据生效边界的两种口径：期末=该日日终（当日流水之后），期初=该日日初（当日流水之前）
BASIS_KIND_CLOSING = "closing"
BASIS_KIND_OPENING = "opening"


@dataclass(frozen=True)
class BalanceBasis:
    """一个有来源的银行余额观察点。"""
    statement_id: int
    kind: str
    boundary_date: date
    amount: Decimal
    source_type: str
    source_detail: str

    @property
    def source_label(self) -> str:
        return EVIDENCE_SOURCE_TYPE_LABELS[self.source_type]

    def to_dict(self) -> dict:
        return {
            "statement_id": self.statement_id,
            "kind": self.kind,
            "boundary_date": self.boundary_date.isoformat(),
            "amount": str(self.amount),
            "source_type": self.source_type,
            "source_label": self.source_label,
            "source_detail": self.source_detail,
        }


@dataclass(frozen=True)
class BankBalanceView:
    """一个银行账户的逐笔余额计算结果；未知时 balances 为空且带原因。"""
    status: str
    reason: str
    balances: dict[int, Decimal]
    basis: Optional[BalanceBasis]

    def row_fields(self, transaction_id: int) -> dict:
        """装配单条流水响应里的余额四字段；未知就是 None，不是 0。

        COMPUTED 状态下每一条账内流水都在 balances 里（先算全量再分页）；
        取不到值只发生在未知状态，此时给空而不是折成 0（0 是金额值不是空值）。
        """
        return {
            "balance_after": self.balances.get(transaction_id),
            "balance_status": self.status,
            "balance_basis": self.basis.to_dict() if self.basis is not None else None,
            "balance_order_basis": ORDER_BASIS_NOTE,
        }


def _signed_amount(tx: BankTransaction) -> Decimal:
    """资金事件视图下的带符号发生额：流入为正、流出为负，镜像按它自己的方向算。"""
    amount = to_decimal(tx.amount_l1).quantize(Q2, rounding=ROUND_HALF_UP)
    return amount if tx.transaction_type == TransactionType.INFLOW else -amount


def _order_key(tx: BankTransaction):
    # created_at 为空的存量行没有录入时间可依，退回账内编号（同为插入顺序）
    return (tx.transaction_date_l1, tx.created_at or datetime.min, tx.id)


def _usable(statement: BankStatement) -> bool:
    """依据齐全且已确认才算观察点；存量无依据行不当锚点，也不编造依据。"""
    return (
        statement.basis_source_type in EVIDENCE_SOURCE_TYPE_LABELS
        and bool((statement.basis_source_detail or "").strip())
        and statement.basis_confirmed is True
        and (statement.opening_balance_l1 is not None
             or statement.closing_balance_l1 is not None)
    )


def _self_consistent(db: Session, statement: BankStatement) -> bool:
    """对账单自身平不平：两端都给了且录了逐行时，期初+Σ发生额必须等于期末。

    只有对账单自己的行参与这个恒等式；账内流水与对账单的差额是未达账项，
    由银行调节表回答，不在这里当缺陷。
    """
    if statement.opening_balance_l1 is None or statement.closing_balance_l1 is None:
        return True
    lines = db.query(BankStatementLine.amount_l1).filter(
        BankStatementLine.statement_id == statement.id,
    ).all()
    if not lines:
        return True
    total = to_decimal(statement.opening_balance_l1)
    for (amount,) in lines:
        total += to_decimal(amount)
    return total.quantize(Q2, rounding=ROUND_HALF_UP) == to_decimal(
        statement.closing_balance_l1).quantize(Q2, rounding=ROUND_HALF_UP)


def _prior_count(txs: list[BankTransaction], basis: BalanceBasis) -> int:
    """观察点之前有多少笔流水：期末含当日，期初不含当日。"""
    if basis.kind == BASIS_KIND_CLOSING:
        return sum(1 for tx in txs if tx.transaction_date_l1.date() <= basis.boundary_date)
    return sum(1 for tx in txs if tx.transaction_date_l1.date() < basis.boundary_date)


def _running_from(txs: list[BankTransaction], basis: BalanceBasis) -> dict[int, Decimal]:
    """从观察点向两侧累计：之后逐笔加，之前逐笔减，得到每一笔的交易后余额。"""
    signed = [_signed_amount(tx) for tx in txs]
    anchor = _prior_count(txs, basis) - 1
    balances: dict[int, Decimal] = {}
    if anchor >= 0:
        balances[txs[anchor].id] = basis.amount
    running = basis.amount
    for i in range(anchor + 1, len(txs)):
        running = (running + signed[i]).quantize(Q2, rounding=ROUND_HALF_UP)
        balances[txs[i].id] = running
    running = basis.amount
    for i in range(anchor - 1, -1, -1):
        running = (running - signed[i + 1]).quantize(Q2, rounding=ROUND_HALF_UP)
        balances[txs[i].id] = running
    return balances


def _unknown(status: str, reason: str) -> BankBalanceView:
    return BankBalanceView(status=status, reason=reason, balances={}, basis=None)


# 余额四字段由计算结果填，其余字段按 schema 自己的别名从流水行取，不在这里手抄第二份映射
_BALANCE_FIELDS = frozenset({
    "balance_after", "balance_status", "balance_basis", "balance_order_basis",
})


def transaction_payload(db: Session, account_id: int, tx: BankTransaction,
                        view: Optional[BankBalanceView] = None,
                        authority: Optional[dict] = None) -> dict:
    """银行流水响应载荷的唯一装配入口：列表与创建后共用，余额不透传录入顺序缓存。

    传入 view 可复用整页一次算好的结果；不传就按该流水所属账户现算。
    最终的 schema 校验留在出口层（routers/commands），序列化失败仍走语义化出口。
    """
    from schemas.bank import BankTransactionOut

    if view is None:
        view = compute_bank_balances(db, account_id, tx.bank_account_id)
    data = {name: getattr(tx, field.validation_alias or name)
            for name, field in BankTransactionOut.model_fields.items()
            if name not in _BALANCE_FIELDS and name != "source_authority"}
    data.update(view.row_fields(tx.id))
    if authority is None:
        from services.bank_source import resolve_bank_sources
        authority = resolve_bank_sources(db, account_id, [tx])[tx.id]
    data["source_authority"] = authority
    return data


@reads(BankTransaction.amount_l1)
@reads(BankTransaction.transaction_date_l1)
@reads(BankStatement.opening_balance_l1)
@reads(BankStatement.closing_balance_l1)
@reads(BankStatementLine.amount_l1)
def compute_bank_balances(db: Session, account_id: int, bank_account_id: int) -> BankBalanceView:
    """算出一个银行账户全部流水的逐笔余额；算不出就显式说清为什么。

    按账套与银行账户双隔离，多账户不共用公司期初，也不互相串数。
    """
    txs = sorted(
        db.query(BankTransaction).filter(
            BankTransaction.account_id == account_id,
            BankTransaction.bank_account_id == bank_account_id,
        ).all(),
        key=_order_key,
    )

    statements = db.query(BankStatement).filter(
        BankStatement.account_id == account_id,
        BankStatement.bank_account_id == bank_account_id,
    ).order_by(BankStatement.period_end.desc(), BankStatement.id.desc()).all()
    candidates = [s for s in statements if _usable(s)]
    if not candidates:
        return _unknown(
            BankBalanceStatus.NO_BASIS,
            "该银行账户没有带来源且已核对确认的余额依据，逐笔余额未核实；"
            "请先导入银行对账单并写明依据（原件路径与指纹、观察时点）。",
        )

    bases: list[BalanceBasis] = []
    for statement in candidates:
        if not _self_consistent(db, statement):
            return _unknown(
                BankBalanceStatus.BASIS_INCONSISTENT,
                f"对账单 #{statement.id} 自身不平：期初余额加逐行发生额不等于期末余额，"
                "该依据不可用于计算，请核对银行原文后重新导入。",
            )
        # 同一张对账单的两端由它自己的逐行发生额相连，不是两个独立观察点：
        # 只取一个锚点（有期末取期末，否则取期初），避免把未达账项当成依据冲突。
        if statement.closing_balance_l1 is not None:
            kind, amount, boundary = (
                BASIS_KIND_CLOSING, statement.closing_balance_l1, statement.period_end)
        else:
            kind, amount, boundary = (
                BASIS_KIND_OPENING, statement.opening_balance_l1, statement.period_start)
        bases.append(BalanceBasis(
            statement_id=statement.id, kind=kind, boundary_date=boundary,
            amount=to_decimal(amount).quantize(Q2, rounding=ROUND_HALF_UP),
            source_type=statement.basis_source_type,
            source_detail=statement.basis_source_detail,
        ))

    computed = [(basis, _running_from(txs, basis)) for basis in bases]
    first = computed[0][1]
    for basis, balances in computed[1:]:
        if balances != first:
            return _unknown(
                BankBalanceStatus.BASIS_CONFLICT,
                f"多个余额依据算出不同的逐笔余额（对账单 #{computed[0][0].statement_id} "
                f"与 #{basis.statement_id}），待核对；系统不自动选一个、也不调平。",
            )
    return BankBalanceView(
        status=BankBalanceStatus.COMPUTED,
        reason="按带来源的银行余额依据与账内全部流水累计得出。",
        balances=first,
        basis=computed[0][0],
    )