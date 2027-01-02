"""LedgerSnapshot — 一次性加载账本财务数据的 deep module。

替代 _ledger_helpers.py 中逐科目逐个查询的模式（约 20-40 次独立 SQL），
用一条 SQL 加载全部 AccountMoveLine，在内存中按 code 分组，按需计算。

接口：
  cum_dc(code) -> (debit, credit)            替代 _l（累计到 bs_cutoff）
  per_dc(code, start, end, exclude) -> (d,c)  替代 _lp（任意区间）
  pnl_dc(code, start, end) -> (d,c)           替代 pnl_lp
  biz_dc(code, start, end) -> (d,c)           替代 business_lp
  intl_dc(code, start, end, source_models) -> (d,c)  替代 internal_lp
  bal(code) -> Decimal                        替代 _bal
  crd(code) -> Decimal                        替代 _crd
  stock_moves() -> list                       替代 _stock_moves_as_of
  bank_transactions() -> list                 替代 CF 中 BankTransaction 查询
  cash_flow_transactions() -> list            替代 CF 中 CashFlowTransaction 查询
  opening_balance -> OpeningBalance           替代 get_latest_opening_balance

实例追溯（trace_* 系列）：
  trace_cum_dc(code) -> (debit, credit, [aml_ids])
  trace_cum_dc_prefix(code) -> (debit, credit, [aml_ids])
  trace_per_dc(code, start, end, exclude) -> (debit, credit, [aml_ids])
  trace_per_dc_prefix(code, start, end, exclude/include) -> (debit, credit, [aml_ids])
  trace_pnl_dc_prefix / trace_biz_dc_prefix / trace_intl_dc_prefix -> 同上按桶过滤
  trace_pnl_dc(code, start, end) -> (debit, credit, [aml_ids])
  trace_biz_dc(code, start, end) -> (debit, credit, [aml_ids])
  trace_intl_dc(code, start, end, source_models) -> (debit, credit, [aml_ids])
  trace_bal(code) -> (balance, [aml_ids])
  trace_crd(code) -> (balance, [aml_ids])
  trace_bal_at(code, cutoff) -> (balance, [aml_ids])
  trace_crd_at(code, cutoff) -> (balance, [aml_ids])
  get_move_meta(aml_ids) -> {aml_id: {move_id, move_name, move_date, source_type, source_id}}
"""

from __future__ import annotations

from collections import defaultdict
from copy import copy
from functools import cached_property
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Dict, FrozenSet, List, Set, Tuple

from sqlalchemy import or_
from sqlalchemy.orm import Session

import models
from account_codes import ACCOUNT_NAME_BY_CODE
from domain.ledger_sign import signed_by_side
from utils import _d
from models_finance import LedgerAccount, AccountMove, AccountMoveLine
from errors import BusinessError, ErrorCode
from operation_result import EntityType

from domain.opening_entries import opening_ledger_entries
from .opening_balances import get_latest_opening_balance
from ._ledger_helpers import PNL_CLOSE_MODELS, INTERNAL_TRANSFER_MODELS


DataRow = Tuple[str, str, datetime, Decimal, Decimal]
"""一行：(code, source_type, date_l1, debit_l2, credit_l2)"""


@dataclass
class TraceItem:
    """分录行追溯项：含 AML.id + AccountMove 元数据"""
    aml_id: int
    code: str
    source_type: str
    source_id: int
    date_l1: datetime
    debit_l2: Decimal
    credit_l2: Decimal
    move_id: int
    move_name: str


class LedgerSnapshot:

    @property
    def cutoff(self) -> datetime:
        """本快照的资产负债截止日期。"""
        return self._bs_cutoff

    # ── 口径（外部模块唯一该读的东西）──
    # 这五个属性是「这条报表数字在什么窗口里算出来的」的全部答案。
    # 外部不该再读 _bs_cutoff / _period_start / _period_end / _opening_at / _ledger：
    # 那些是实现细节，读它们等于把窗口算法复制到调用方（reconcile 曾整包复制五个字段）。

    @property
    def window_start(self) -> datetime | None:
        """期间口径起点；只有资产负债表口径时为 None。"""
        return self._period_start

    @property
    def window_end(self) -> datetime | None:
        """期间口径终点；只有资产负债表口径时为 None。"""
        return self._period_end

    @property
    def opening_at(self) -> datetime | None:
        """年初口径：该时点及之后的日常业务不计入（期初余额只认当日正式期初凭证）。"""
        return self._opening_at

    @property
    def account_id(self) -> int:
        """本快照所属账套。"""
        return self._account_id

    @property
    def session(self) -> Session:
        """本快照加载所用的会话；供定义文件里少数必须直查的场景复用同一连接。"""
        return self._db

    @property
    def trace_row_count(self) -> int:
        """快照内凭证行总数（按科目桶计）；0 表示没有任何已过账凭证。"""
        return sum(len(rows) for rows in self._trace_rows_by_code.values())

    def trace_account_codes(self) -> set[str]:
        """快照内出现过凭证行的科目编码集合（只读副本）。"""
        return set(self._trace_rows_by_code)

    @cached_property
    def opening_view(self):
        """本期期初含期初凭证，不含起始日业务。同一窗口由底稿和现金流表共享。"""
        start = self.window_start
        if start is None:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                data={"details": "计算期初余额需要明确的期间起点"})
        return LedgerSnapshot(self.session, self.account_id, bs_cutoff=start, opening_at=start)

    def balance_sheet_view(self):
        """复用已加载数据，按累计口径计算资产负债表，不重新查询。"""
        view = copy(self)
        view._period_start = None
        view._period_end = None
        return view

    def iter_trace_rows(self):
        """遍历快照内全部 TraceItem（逐行，不分科目桶）。

        报表引擎建 aml_id 索引时用；调用方只读，不应持有返回的列表。
        """
        for items in self._trace_rows_by_code.values():
            yield from items

    @property
    def has_ledger(self) -> bool:
        """账套是否已建总账；False 时取数恒为 0，调用方需要区分「没有账本」与「有账本无凭证」。"""
        return self._ledger is not None

    def daily_rows_exist(self) -> bool:
        """快照内是否有任何凭证行（含期初）。用于区分「有账本但空」与「没有账本」。"""
        return bool(self._trace_rows_by_code)

    def as_of_filters(self, column) -> list:
        """为旧业务来源生成相同的截止条件，年初排除当天日常业务。"""
        if self._opening_at is not None:
            return [column < self._opening_at]
        return [column <= self._bs_cutoff] if self._bs_cutoff is not None else []

    def source_account_codes(self, source_type: str, source_id: int) -> set[str]:
        """返回当前账簿快照内原业务的正式科目，不从摘要推定分类。"""
        return {code for code, rows in self._trace_rows_by_code.items()
                if any(row.source_type == source_type and row.source_id == source_id for row in rows)}

    def __init__(
        self,
        db: Session,
        account_id: int,
        bs_cutoff: datetime = None,
        period_start: datetime = None,
        period_end: datetime = None,
        opening_at: datetime = None,
        only_source_types=None,
    ):
        self._db = db
        self._account_id = account_id
        self._bs_cutoff = bs_cutoff
        self._period_start = period_start
        self._period_end = period_end
        self._opening_at = opening_at
        # 只保留指定来源的凭证（如报表解释期初只认期初源凭证，不含期初日前其他业务）
        self._only_source_types = (
            frozenset(only_source_types) if only_source_types else None
        )

        acct = db.query(models.Account).filter(models.Account.id == account_id).first()
        if not acct:
            raise BusinessError(code=ErrorCode.ACCOUNT_NOT_FOUND)

        from finance_integration import get_existing_ledger
        ledger = get_existing_ledger(db, acct.id)
        self._ledger = ledger

        # ── 确定最大日期以加载全部会计数据 ──
        max_date = None
        for d in [bs_cutoff, period_end]:
            if d is not None and (max_date is None or d > max_date):
                max_date = d

        # ── 预计算：累计到 bs_cutoff ──
        self._cum: Dict[str, Tuple[Decimal, Decimal]] = {}
        """{code: (debit_sum, credit_sum)} 累计到 bs_cutoff"""

        # ── 全部行数据：按 code 分桶 ──
        self._rows: Dict[str, List[DataRow]] = defaultdict(list)
        """{code: [(sm, date, debit, credit), ...]} 全部期间行"""

        # ── 实例追溯：按 code 分桶的 TraceItem ──
        self._trace_rows_by_code: Dict[str, List[TraceItem]] = defaultdict(list)
        """{code: [TraceItem, ...]} 含 AML.id + AccountMove 元数据"""

        if ledger and max_date is not None:
            self._load(db, ledger, bs_cutoff, max_date)

        # ── 库存 / 银行 / 现金流 / 发票 懒加载缓存 ──
        self._stock_moves_cache = None
        self._bank_tx_cache = None
        self._cf_tx_cache = None
        self._invoice_cache = None

        # ── 期初余额 ──
        bs_date_str = None
        if bs_cutoff is not None:
            bs_date_str = bs_cutoff.strftime("%Y-%m-%d") if hasattr(bs_cutoff, "strftime") else str(bs_cutoff)
        self._opening_balance = get_latest_opening_balance(db, account_id, bs_date_str) if bs_date_str else None

    def _load(self, db, ledger, bs_cutoff, max_date):
        # The selected ledger is already resolved through its permanent owner.
        # A legacy line may point to a voucher and chart account in different
        # ledgers even though both foreign keys exist. Detect either direction
        # before summing; merely dropping such rows would hide missing money.
        inconsistent = db.query(AccountMoveLine.id).join(
            LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id,
        ).join(
            AccountMove, AccountMoveLine.move_id == AccountMove.id,
        ).filter(
            or_(AccountMove.ledger_id == ledger.id, LedgerAccount.ledger_id == ledger.id),
            AccountMove.ledger_id != LedgerAccount.ledger_id,
            AccountMove.state == "posted", AccountMove.date_l1 <= max_date,
        ).first()
        if inconsistent is not None:
            raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR, data={
                "details": "已过账凭证与分录科目所属总账不一致，报表金额无法可靠核对；"
                           "请核对原凭证，不自动排除金额或改写原记录"})
        rows = db.query(
            LedgerAccount.code,
            AccountMove.source_type,
            AccountMove.date_l1,
            AccountMoveLine.debit_l2,
            AccountMoveLine.credit_l2,
            AccountMoveLine.id,
            AccountMove.id,
            AccountMove.name,
            AccountMove.source_id,
        ).join(
            LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id
        ).join(
            AccountMove, AccountMoveLine.move_id == AccountMove.id
        ).filter(
            LedgerAccount.ledger_id == ledger.id,
            AccountMove.ledger_id == ledger.id,
            AccountMove.state == "posted",
            AccountMove.date_l1 <= max_date,
        ).all()

        for code, sm, date_raw, debit_raw, credit_raw, aml_id, move_id, move_name, source_id in rows:
            sm_norm = (sm or "").strip()
            if self._only_source_types is not None and sm_norm not in self._only_source_types:
                continue
            # 年初余额包含当日正式期初凭证，排除当日及之后的日常业务。
            if self._opening_at and self._date_ge(date_raw, self._opening_at) and sm != 'opening_balance':
                continue
            d = _d(debit_raw)
            c = _d(credit_raw)
            row = (code, sm_norm, date_raw, d, c)

            self._rows[code].append(row)

            if bs_cutoff is not None and date_raw is not None and self._date_le(date_raw, bs_cutoff):
                prev = self._cum.get(code, (Decimal("0"), Decimal("0")))
                self._cum[code] = (prev[0] + d, prev[1] + c)

            # ── 实例追溯：完整 TraceItem ──
            self._trace_rows_by_code[code].append(TraceItem(
                aml_id=aml_id,
                code=code,
                source_type=sm_norm,
                source_id=source_id or 0,
                date_l1=date_raw,
                debit_l2=d,
                credit_l2=c,
                move_id=move_id,
                move_name=(move_name or "").strip(),
            ))

    # ── 日期工具 ──
    @staticmethod
    def _date_le(date_val, cutoff) -> bool:
        if hasattr(date_val, "hour"):
            return date_val <= cutoff
        return datetime.combine(date_val, datetime.min.time()) <= cutoff

    @staticmethod
    def _date_ge(date_val, start) -> bool:
        if hasattr(date_val, "hour"):
            return date_val >= start
        return datetime.combine(date_val, datetime.min.time()) >= start

    @staticmethod
    def _in_range(date_val, start, end) -> bool:
        if start is None or end is None:
            return False
        return LedgerSnapshot._date_ge(date_val, start) and LedgerSnapshot._date_le(date_val, end)

    # ── 公开查询方法 ──

    def cum_dc(self, code: str) -> Tuple[Decimal, Decimal]:
        """累计 (debit, credit) 截止 bs_cutoff。替代 _l()"""
        return self._cum.get(code, (Decimal("0"), Decimal("0")))

    def per_dc(self, code: str, start: datetime, end: datetime,
               exclude: FrozenSet[str] = None) -> Tuple[Decimal, Decimal]:
        """期间 (debit, credit) [start, end]，可选排除 source_model。替代 _lp()"""
        d = Decimal("0")
        c = Decimal("0")
        for _, sm, date_raw, debit, credit in self._rows.get(code, []):
            if self._in_range(date_raw, start, end):
                if exclude and sm in exclude:
                    continue
                d += debit
                c += credit
        return d, c

    def pnl_dc(self, code: str, start: datetime, end: datetime) -> Tuple[Decimal, Decimal]:
        """利润表发生额：排除 period_close/year_close。替代 pnl_lp()"""
        return self.per_dc(code, start, end, exclude=PNL_CLOSE_MODELS)

    def pnl_dc_prefix(self, code: str, start: datetime, end: datetime) -> Tuple[Decimal, Decimal]:
        """利润表发生额前缀匹配：覆盖父科目与全部子科目，排除 period_close/year_close。"""
        return self.per_dc_prefix(code, start, end, exclude=PNL_CLOSE_MODELS)

    def biz_dc(self, code: str, start: datetime, end: datetime) -> Tuple[Decimal, Decimal]:
        """业务发生额：排除所有内部结转。替代 business_lp()"""
        return self.per_dc(code, start, end, exclude=INTERNAL_TRANSFER_MODELS)

    def intl_dc(self, code: str, start: datetime, end: datetime,
                source_models: List[str] = None) -> Tuple[Decimal, Decimal]:
        """内部结转发生额。替代 internal_lp()"""
        include = frozenset(source_models) if source_models is not None else INTERNAL_TRANSFER_MODELS
        d = Decimal("0")
        c = Decimal("0")
        for _, sm, date_raw, debit, credit in self._rows.get(code, []):
            if self._in_range(date_raw, start, end) and sm in include:
                d += debit
                c += credit
        return d, c

    def cum_dc_at(self, code: str, cutoff: datetime) -> Tuple[Decimal, Decimal]:
        """任意截止日的累计 (debit, credit)。替代 _l() 的 cutoff 参数。"""
        d = Decimal("0")
        c = Decimal("0")
        for _, _, date_raw, debit, credit in self._rows.get(code, []):
            if date_raw is not None and self._date_le(date_raw, cutoff):
                d += debit
                c += credit
        return d, c

    def per_dc_prefix(self, code: str, start: datetime, end: datetime,
                      exclude: FrozenSet[str] = None) -> Tuple[Decimal, Decimal]:
        """前缀匹配期间 (debit, credit)：code 及其全部子科目，可选排除 source_model。

        底稿存货其中行的 exclude_opening 覆盖取数用这条（#248 D2）：与引擎的
        前缀聚合同口径，分录记在 4-2-2 子科目上时父行不得静默归零。
        """
        d = Decimal("0")
        c = Decimal("0")
        for full_code, rows in self._rows.items():
            if full_code != code and not full_code.startswith(code):
                continue
            for _, sm, date_raw, debit, credit in rows:
                if self._in_range(date_raw, start, end):
                    if exclude and sm in exclude:
                        continue
                    d += debit
                    c += credit
        return d, c

    def bal(self, code: str) -> Decimal:
        """资产/费用余额: 借-贷。替代 _bal()"""
        d, c = self.cum_dc(code)
        return signed_by_side(d, c, 'debit')

    def bal_at(self, code: str, cutoff: datetime) -> Decimal:
        """资产/费用余额在任意截止日。替代 _bal(db, ledger, code, cutoff)。"""
        d, c = self.cum_dc_at(code, cutoff)
        return signed_by_side(d, c, 'debit')

    def crd(self, code: str) -> Decimal:
        """负债/权益/收入余额: 贷-借。替代 _crd()"""
        d, c = self.cum_dc(code)
        return signed_by_side(d, c, 'credit')

    def crd_at(self, code: str, cutoff: datetime) -> Decimal:
        """负债/权益/收入余额在任意截止日。替代 _crd(db, ledger, code, cutoff)。"""
        d, c = self.cum_dc_at(code, cutoff)
        return signed_by_side(d, c, 'credit')

    def crd_prefix(self, code: str) -> Decimal:
        """负债前缀余额（贷-借）：总科目本身及其全部子科目累计到 bs_cutoff。"""
        total = Decimal("0")
        for full_code, (debit, credit) in self._cum.items():
            if full_code == code or full_code.startswith(code):
                total += signed_by_side(debit, credit, 'credit')
        return total

    # ── 实例追溯方法 ──

    def trace_cum_dc(self, code: str) -> Tuple[Decimal, Decimal, List[int]]:
        """累计 (debit, credit, [aml_ids]) 截止 bs_cutoff。"""
        d = Decimal("0")
        c = Decimal("0")
        ids: List[int] = []
        cutoff = self._bs_cutoff
        for item in self._trace_rows_by_code.get(code, []):
            if cutoff is not None and item.date_l1 is not None and self._date_le(item.date_l1, cutoff):
                d += item.debit_l2
                c += item.credit_l2
                ids.append(item.aml_id)
        return d, c, ids

    def trace_cum_dc_prefix(self, code: str) -> Tuple[Decimal, Decimal, List[int]]:
        """前缀匹配累计 (debit, credit, [aml_ids]) 截止 bs_cutoff。

        匹配 code 及其所有子科目（LIKE 'code%'）。用于 BS period_profit：
        P&L 主科目（如 6403 税金及附加）的明细写在子科目（640302 城建税/640303 教育费附加/640304 地方教育附加），
        精确查主科目会漏掉子科目余额。会计科目编码体系（4-2-2 结构）保证前缀匹配不会误伤。
        """
        d = Decimal("0")
        c = Decimal("0")
        ids: List[int] = []
        cutoff = self._bs_cutoff
        for full_code, items in self._trace_rows_by_code.items():
            if full_code == code or full_code.startswith(code):
                for item in items:
                    if cutoff is not None and item.date_l1 is not None and self._date_le(item.date_l1, cutoff):
                        d += item.debit_l2
                        c += item.credit_l2
                        ids.append(item.aml_id)
        return d, c, ids

    def trace_cum_dc_at(self, code: str, cutoff: datetime) -> Tuple[Decimal, Decimal, List[int]]:
        """任意截止日的累计 (debit, credit, [aml_ids])。"""
        d = Decimal("0")
        c = Decimal("0")
        ids: List[int] = []
        for item in self._trace_rows_by_code.get(code, []):
            if item.date_l1 is not None and self._date_le(item.date_l1, cutoff):
                d += item.debit_l2
                c += item.credit_l2
                ids.append(item.aml_id)
        return d, c, ids

    def trace_per_dc(self, code: str, start: datetime, end: datetime,
                     exclude: FrozenSet[str] = None) -> Tuple[Decimal, Decimal, List[int]]:
        """期间 (debit, credit, [aml_ids]) [start, end]，可选排除 source_model。"""
        d = Decimal("0")
        c = Decimal("0")
        ids: List[int] = []
        for item in self._trace_rows_by_code.get(code, []):
            if self._in_range(item.date_l1, start, end):
                if exclude and item.source_type in exclude:
                    continue
                d += item.debit_l2
                c += item.credit_l2
                ids.append(item.aml_id)
        return d, c, ids

    def trace_per_dc_prefix(self, code: str, start: datetime, end: datetime,
                            exclude: FrozenSet[str] = None,
                            include: FrozenSet[str] = None) -> Tuple[Decimal, Decimal, List[int]]:
        """前缀匹配期间发生额：code 及其全部子科目（匹配语义与 trace_cum_dc_prefix 相同）。"""
        d = Decimal("0")
        c = Decimal("0")
        ids: List[int] = []
        for full_code, items in self._trace_rows_by_code.items():
            if full_code != code and not full_code.startswith(code):
                continue
            for item in items:
                if not self._in_range(item.date_l1, start, end):
                    continue
                if exclude and item.source_type in exclude:
                    continue
                if include and item.source_type not in include:
                    continue
                d += item.debit_l2
                c += item.credit_l2
                ids.append(item.aml_id)
        return d, c, ids

    def trace_pnl_dc_prefix(self, code: str, start: datetime, end: datetime) -> Tuple[Decimal, Decimal, List[int]]:
        """前缀匹配利润表发生额：排除 period_close/year_close，覆盖子科目。"""
        return self.trace_per_dc_prefix(code, start, end, exclude=PNL_CLOSE_MODELS)

    def trace_biz_dc_prefix(self, code: str, start: datetime, end: datetime) -> Tuple[Decimal, Decimal, List[int]]:
        """前缀匹配业务发生额：排除所有内部结转，覆盖子科目。"""
        return self.trace_per_dc_prefix(code, start, end, exclude=INTERNAL_TRANSFER_MODELS)

    def trace_intl_dc_prefix(self, code: str, start: datetime, end: datetime,
                             source_models: List[str] = None) -> Tuple[Decimal, Decimal, List[int]]:
        """前缀匹配内部结转发生额（带 AML ids），覆盖子科目。"""
        include = frozenset(source_models) if source_models is not None else INTERNAL_TRANSFER_MODELS
        return self.trace_per_dc_prefix(code, start, end, include=include)

    def trace_pnl_dc(self, code: str, start: datetime, end: datetime) -> Tuple[Decimal, Decimal, List[int]]:
        """利润表发生额：排除 period_close/year_close。"""
        return self.trace_per_dc(code, start, end, exclude=PNL_CLOSE_MODELS)

    def trace_biz_dc(self, code: str, start: datetime, end: datetime) -> Tuple[Decimal, Decimal, List[int]]:
        """业务发生额：排除所有内部结转。"""
        return self.trace_per_dc(code, start, end, exclude=INTERNAL_TRANSFER_MODELS)

    def trace_intl_dc(self, code: str, start: datetime, end: datetime,
                      source_models: List[str] = None) -> Tuple[Decimal, Decimal, List[int]]:
        """内部结转发生额（带 AML ids）。"""
        include = frozenset(source_models) if source_models is not None else INTERNAL_TRANSFER_MODELS
        d = Decimal("0")
        c = Decimal("0")
        ids: List[int] = []
        for item in self._trace_rows_by_code.get(code, []):
            if self._in_range(item.date_l1, start, end) and item.source_type in include:
                d += item.debit_l2
                c += item.credit_l2
                ids.append(item.aml_id)
        return d, c, ids

    def trace_bal(self, code: str) -> Tuple[Decimal, List[int]]:
        """资产/费用余额 + AML ids: 借-贷。"""
        d, c, ids = self.trace_cum_dc(code)
        return signed_by_side(d, c, 'debit'), ids

    def trace_bal_at(self, code: str, cutoff: datetime) -> Tuple[Decimal, List[int]]:
        """资产/费用余额在任意截止日 + AML ids。"""
        d, c, ids = self.trace_cum_dc_at(code, cutoff)
        return signed_by_side(d, c, 'debit'), ids

    def trace_crd(self, code: str) -> Tuple[Decimal, List[int]]:
        """负债/权益/收入余额 + AML ids: 贷-借。"""
        d, c, ids = self.trace_cum_dc(code)
        return signed_by_side(d, c, 'credit'), ids

    def trace_crd_at(self, code: str, cutoff: datetime) -> Tuple[Decimal, List[int]]:
        """负债/权益/收入余额在任意截止日 + AML ids。"""
        d, c, ids = self.trace_cum_dc_at(code, cutoff)
        return signed_by_side(d, c, 'credit'), ids

    def get_move_meta(self, aml_ids: Set[int]) -> Dict[int, dict]:
        """按 AML.id 查回 AccountMove 元数据

        返回: {aml_id: {move_id, move_name, move_date, source_type, source_id}}
        """
        result: Dict[int, dict] = {}
        for items in self._trace_rows_by_code.values():
            for item in items:
                if item.aml_id in aml_ids and item.aml_id not in result:
                    result[item.aml_id] = {
                        "move_id": item.move_id,
                        "move_name": item.move_name,
                        "move_date": item.date_l1,
                        "source_model": item.source_type,
                        "source_id": item.source_id,
                    }
        return result

    # ── 库存 ──
    def stock_moves(self) -> List[models.StockMove]:
        if self._stock_moves_cache is not None:
            return self._stock_moves_cache
        moves = self._db.query(models.StockMove).filter(
            models.StockMove.account_id == self._account_id,
            models.StockMove.move_date_l1.isnot(None),
        ).all()
        result = []
        cutoff = self._bs_cutoff
        if cutoff is not None:
            for m in moves:
                biz_date = m.move_date_l1
                if (biz_date is not None and self._date_le(biz_date, cutoff)
                        and (self._opening_at is None or not self._date_ge(biz_date, self._opening_at))):
                    result.append(m)
        else:
            result = list(moves)
        self._stock_moves_cache = result
        return result

    # ── 银行流水 ──
    def bank_transactions(self) -> List[models.BankTransaction]:
        if self._bank_tx_cache is not None:
            return self._bank_tx_cache
        q = self._db.query(models.BankTransaction).filter(
            models.BankTransaction.account_id == self._account_id,
        )
        if self._period_start is not None:
            q = q.filter(models.BankTransaction.transaction_date_l1 >= self._period_start)
        if self._period_end is not None:
            q = q.filter(models.BankTransaction.transaction_date_l1 <= self._period_end)
        self._bank_tx_cache = q.all()
        return self._bank_tx_cache

    # ── 现金流交易 ──
    def cash_flow_transactions(self) -> List[models.CashFlowTransaction]:
        if self._cf_tx_cache is not None:
            return self._cf_tx_cache
        q = self._db.query(models.CashFlowTransaction).filter(
            models.CashFlowTransaction.account_id == self._account_id,
        )
        if self._period_start is not None:
            q = q.filter(models.CashFlowTransaction.transaction_date_l1 >= self._period_start)
        if self._period_end is not None:
            q = q.filter(models.CashFlowTransaction.transaction_date_l1 <= self._period_end)
        self._cf_tx_cache = q.all()
        return self._cf_tx_cache

    # ── 发票 ──
    def invoices(self) -> list:
        """懒加载发票列表"""
        if self._invoice_cache is not None:
            return self._invoice_cache
        q = self._db.query(models.Invoice).filter(
            models.Invoice.account_id == self._account_id,
        )
        cutoff = self._bs_cutoff
        if cutoff is not None:
            cutoff_date = cutoff.date() if hasattr(cutoff, "date") else cutoff
            q = q.filter(models.Invoice.issue_date_l1 <= cutoff_date)
        self._invoice_cache = q.all()
        return self._invoice_cache

    def move_exists(self, source_type: str, start: datetime, end: datetime) -> bool:
        """检查期间内是否存在指定 source_model 的 AccountMove"""
        for items in self._trace_rows_by_code.values():
            for item in items:
                if item.source_type == source_type and self._in_range(item.date_l1, start, end):
                    return True
        return False

    # ── 现金流分类追溯 ──

    def trace_bank_txns_classified(self, *, confirmed_only: bool = False) -> dict:
        """银行流水按 CF 项目分类聚合 → {cf_code: (net_amount, [(EntityType.BANK_ENTRY.value, id), ...])}"""
        from .cash_flow_classifier import classify_bank_transaction, classify_confirmed_bank_transaction, CF_LINE_MAP

        result = {code: (Decimal("0"), []) for code in CF_LINE_MAP}
        for txn in self.bank_transactions():
            code = (classify_confirmed_bank_transaction(self, txn)
                    if confirmed_only else classify_bank_transaction(self._db, txn))
            if code is None:
                continue
            if code not in result:
                result[code] = (Decimal("0"), [])
            sign = Decimal("1") if txn.transaction_type == "inflow" else Decimal("-1")
            amount, ids = result[code]
            result[code] = (amount + sign * _d(txn.amount_l1),
                            ids + [(EntityType.BANK_ENTRY.value, txn.id)])
        return result

    def trace_cash_txns_classified(self, *, confirmed_only: bool = False) -> dict:
        """现金流水按 CF 项目分类聚合 → {cf_code: (net_amount, [(EntityType.CASH_FLOW.value, id), ...])}"""
        from .cash_flow_classifier import classify_cash_flow_transaction, classify_confirmed_cash_flow, CF_LINE_MAP

        result = {code: (Decimal("0"), []) for code in CF_LINE_MAP}
        for txn in self.cash_flow_transactions():
            code = classify_confirmed_cash_flow(self, txn) if confirmed_only else classify_cash_flow_transaction(txn)
            if code is None:
                continue
            if code not in result:
                result[code] = (Decimal("0"), [])
            sign = Decimal("1") if txn.type == "inflow" else Decimal("-1")
            amount, ids = result[code]
            result[code] = (amount + sign * _d(txn.amount_l1),
                            ids + [(EntityType.CASH_FLOW.value, txn.id)])
        return result

    # ── 期初余额 ──
    def require_posted_opening(self) -> None:
        """非零期初必须有同一单据、同一天、对应方向的已过账分录。"""
        opening = self.opening_balance
        if opening is None:
            return
        missing = []
        for entry in opening_ledger_entries(opening, "_l1"):
            code = entry["account_code"]
            side = f"{entry['side']}_l2"
            if not any(
                row.source_type == EntityType.OPENING_BALANCE.value
                and row.source_id == opening.id and row.date_l1 == opening.date_l1
                and getattr(row, side) > 0
                for row in self._trace_rows_by_code.get(code, ())
            ):
                missing.append(f"{ACCOUNT_NAME_BY_CODE[code]}（{code}）")
        if missing:
            raise BusinessError(
                code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                data={"field": "opening_balance.posted_lines",
                      "field_label": f"{opening.date_l1} 期初余额中{'、'.join(missing)}的已过账分录",
                      "opening_balance_id": opening.id},
            )

    @property
    def opening_balance(self):
        return self._opening_balance

    @property
    def ledger(self):
        return self._ledger
