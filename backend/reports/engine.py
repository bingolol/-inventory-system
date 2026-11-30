"""ReportEngine — 声明式报表统一执行引擎

接收字段定义列表 + LedgerSnapshot，按拓扑顺序 resolve 每个字段，
返回结果字典。trace 模式下附带 contributions。
"""

from __future__ import annotations

from collections import deque
from decimal import Decimal
from typing import Any, Dict, List, Set

from sqlalchemy import case, or_
from sqlalchemy.orm import aliased

from .dsl import Field, Source, Formula, Bucket, SqlContext
from domain.ledger_sign import signed_by_side
from enums import InvoiceDirection, ReportSourceMode
from errors import BusinessError, ErrorCode
from operation_result import EntityType
from services.report_labels import source_type_label
from source_ref import SourceRef
from utils.price import RECONCILE_TOLERANCE


class ReportEngine:

    def __init__(self, *, confirmed_classification_only: bool = False):
        self._classified_cache = None
        self._aml_rows = None
        self._confirmed_classification_only = confirmed_classification_only

    def execute(self, fields: List[Field], snapshot, trace: bool = False,
                source_mode: str = ReportSourceMode.INVOICE) -> Dict[str, Any]:
        """执行报表定义

        source_mode 取 ReportSourceMode 成员值：INVOICE 走 DualSource.primary、
        LEDGER 走 secondary、BOTH 以 primary 为主并返回嵌套读数附 verification。
        """
        # ── 预扫描：如定义中有 CLASSIFIED_SUM，填充分类缓存 ──
        has_classified = any(
            f.source.formula == Formula.CLASSIFIED_SUM
            or (f.source.formula == Formula.DUAL_SOURCE
                and f.source.primary and f.source.primary.formula == Formula.CLASSIFIED_SUM)
            for f in fields
        )
        if has_classified:
            bank = snapshot.trace_bank_txns_classified(
                confirmed_only=self._confirmed_classification_only)
            cash = snapshot.trace_cash_txns_classified(
                confirmed_only=self._confirmed_classification_only)
            self._classified_cache = self._merge_classified(bank, cash)
        else:
            self._classified_cache = {}

        self._source_mode = source_mode

        ordered = self._topo_sort(fields)
        ctx: Dict[str, Any] = {}  # {key: (value, [ids_or_tuples], amounts|None)}

        for field in ordered:
            value, ids, amounts = self._resolve(field.source, snapshot, ctx)
            if field.transform:
                value, ids, amounts = self._apply_transform(field.transform, value, ids, amounts, snapshot, ctx)
            ctx[field.key] = (value, ids, amounts)

        # 组装结果
        if trace:
            result = {}
            for field in ordered:
                value, ids, amounts = ctx[field.key]
                entry = {"value": float(value), "contributions": self._format_contributions(ids, amounts, snapshot)}
                if self._source_mode == ReportSourceMode.BOTH:
                    self._attach_verification(field, entry, snapshot, ctx)
                result[field.key] = entry
            return result
        else:
            if self._source_mode == ReportSourceMode.BOTH:
                result = {}
                for field in ordered:
                    value, _ids, _amounts = ctx[field.key]
                    entry = {"value": float(value)}
                    self._attach_verification(field, entry, snapshot, ctx)
                    result[field.key] = entry
                return result
            return {field.key: float(ctx[field.key][0]) for field in ordered}

    def _attach_verification(self, field: Field, entry: dict, snapshot, ctx):
        """source_mode=both 时，为 DualSource 字段附加总账对账"""
        s = field.source
        if s.formula == Formula.DUAL_SOURCE and s.secondary:
            sec_val, _sec_ids, _sec_amounts = self._resolve(s.secondary, snapshot, ctx)
            prim_val = ctx.get(field.key, (Decimal("0"), [], None))[0]
            entry["verification"] = {
                "ledger_value": float(sec_val),
                "diff": round(float(prim_val - sec_val), 2),
                "matched": abs(prim_val - sec_val) < RECONCILE_TOLERANCE,
            }

    def _merge_classified(self, bank: dict, cash: dict) -> dict:
        """合并银行和现金分类结果 → {cf_code: (amount, [(source_type, id), ...])}"""
        merged = {}
        for src, data in [(EntityType.BANK_ENTRY.value, bank), (EntityType.CASH_FLOW.value, cash)]:
            for code, (amount, ids) in data.items():
                if code not in merged:
                    merged[code] = (Decimal("0"), [])
                prev_amount, prev_ids = merged[code]
                merged[code] = (prev_amount + amount, prev_ids + [(src, i) for _, i in ids])
        return merged

    # ── 实例追溯:单条贡献金额 ──

    def _aml_row_index(self, snapshot) -> dict:
        """{aml_id: TraceItem}——trace_*_dc 求和用的同批快照行,借/贷即每行分录事实。"""
        if self._aml_rows is None:
            index = {}
            for item in snapshot.iter_trace_rows():
                index[item.aml_id] = item
            self._aml_rows = index
        return self._aml_rows

    def _debit_net_amounts(self, snapshot, ids) -> dict:
        """按借向净额(借-贷)从快照行取每条分录对字段值的贡献。

        只给能在快照行里查到的分录;查不到的 id(如 StockMove)不进 dict,
        序列化时落 amount=null 的显式缺口,不折 0。
        """
        index = self._aml_row_index(snapshot)
        amounts = {}
        for aid in ids:
            if isinstance(aid, int):
                row = index.get(aid)
                if row is not None:
                    amounts[aid] = signed_by_side(row.debit_l2, row.credit_l2, 'debit')
        return amounts

    def _normalize_resolved(self, snapshot, resolved) -> tuple:
        """resolver 只回 (value, ids) 时按借向净额派生金额;自带第三元则尊重之。"""
        if len(resolved) == 3:
            return resolved
        value, ids = resolved
        return value, ids, self._debit_net_amounts(snapshot, ids)

    def _format_contributions(self, ids: list, amounts, snapshot) -> list:
        """统一格式化 contributions：支持 aml_id 和 (source_type, txn_id) 两种格式。

        amount 是该条对字段值的净贡献,与字段 value 同源(同一批快照行、同一套
        方向与符号);取不到的条目落 amount=null 的显式缺口,不折 0。

        biz_* 四字段是业务票面明细（行内下钻直接显示），来源链见 _biz_facts_index；
        每条贡献项都带这四个键，解析不到票面事实时显式 null，前端落缺口文本。
        """
        if not ids:
            return []
        result = []
        aml_set = set()
        txn_items = []
        for item in ids:
            if isinstance(item, tuple):
                known = amounts is not None and item in amounts
                txn_items.append({"source_type": item[0], "source_id": item[1],
                                  "amount": float(amounts[item]) if known else None,
                                  "biz_type_label": None, "biz_doc_no": None,
                                  "biz_counterparty": None, "biz_date": None})
            elif isinstance(item, int):
                aml_set.add(item)
        if aml_set:
            meta = snapshot.get_move_meta(aml_set)
            biz_facts = _biz_facts_index(snapshot, meta)
            for aid in sorted(aml_set):
                m = meta.get(aid, {})
                known = amounts is not None and aid in amounts
                source_model = str(m.get("source_model") or "")
                fact = biz_facts.get((source_model, m.get("source_id")), {})
                # 类型标签只依赖凭证来源类型（唯一表 enums.SOURCE_REF_TYPE_LABELS，
                # 表外取值兜底「来源」），与票面三事实是否解析得到无关；
                # 连来源类型都没有的裸 id 条目（INVOICE_TAX_NET 等）落 null。
                label = source_type_label(source_model) if source_model else None
                result.append({
                    "aml_id": aid,
                    "move_id": m.get("move_id"),
                    "move_name": m.get("move_name", ""),
                    "move_date": str(m.get("move_date", "")),
                    "source_model": m.get("source_model", ""),
                    "source_id": m.get("source_id", 0),
                    "amount": float(amounts[aid]) if known else None,
                    "biz_type_label": label,
                    "biz_doc_no": fact.get("biz_doc_no"),
                    "biz_counterparty": fact.get("biz_counterparty"),
                    "biz_date": fact.get("biz_date"),
                })
        result.extend(txn_items)
        return result

    # ── 拓扑排序 ──

    def _topo_sort(self, fields: List[Field]) -> List[Field]:
        """按依赖顺序排列：deps 引用的字段必须先 resolve"""
        key_map = {f.key: f for f in fields}
        in_degree: Dict[str, int] = {f.key: 0 for f in fields}
        children: Dict[str, List[str]] = {f.key: [] for f in fields}

        for f in fields:
            deps = self._collect_deps(f.source) or []
            for dep in deps:
                if dep in key_map and dep != f.key:
                    children.setdefault(dep, []).append(f.key)
                    in_degree[f.key] = in_degree.get(f.key, 0) + 1

        queue = deque([k for k, d in in_degree.items() if d == 0])
        sorted_keys: List[str] = []

        while queue:
            k = queue.popleft()
            sorted_keys.append(k)
            for child in children.get(k, []):
                in_degree[child] -= 1
                if in_degree[child] == 0:
                    queue.append(child)

        if len(sorted_keys) != len(fields):
            missing = set(f.key for f in fields) - set(sorted_keys)
            raise BusinessError(code=ErrorCode.RULE_VIOLATION, data={"details": f"循环依赖或缺失依赖: {missing}"})

        return [key_map[k] for k in sorted_keys]

    def _collect_deps(self, source: Source) -> List[str]:
        if source.formula == Formula.SUM_FIELDS:
            return list(source.deps)
        if source.formula == Formula.DUAL_SOURCE:
            deps = []
            if source.primary:
                deps.extend(self._collect_deps(source.primary))
            if source.secondary:
                deps.extend(self._collect_deps(source.secondary))
            return deps
        if source.formula == Formula.POSITIVE_PART or source.formula == Formula.NEGATIVE_PART:
            return list(source.deps)
        return []

    # ── 字段 resolve ──

    def _resolve(self, source: Source, snapshot, ctx: dict) -> tuple:
        start = snapshot.window_start
        end = snapshot.window_end

        if source.formula == Formula.DUAL_SOURCE:
            if self._source_mode == ReportSourceMode.LEDGER and source.secondary:
                s = source.secondary
            elif self._source_mode == ReportSourceMode.BOTH:
                s = source.primary
            else:
                s = source.primary
            return self._resolve(s, snapshot, ctx)
        elif source.formula == Formula.CUM_BALANCE:
            return self._resolve_cum(source, snapshot, "bal")
        elif source.formula == Formula.CUM_CREDIT:
            return self._resolve_cum(source, snapshot, "crd")
        elif source.formula == Formula.PERIOD_NET:
            return self._resolve_cum(source, snapshot, "period")
        elif source.formula == Formula.COMPOSITE:
            return self._resolve_composite(source, snapshot, start, end)
        elif source.formula == Formula.SUM_FIELDS:
            return self._resolve_sum(source, ctx)
        elif source.formula == Formula.ESCAPE_HATCH:
            return self._normalize_resolved(snapshot, source.resolver(snapshot))
        elif source.formula == Formula.OPENING:
            ob = snapshot.opening_balance
            val = getattr(ob, source.key, Decimal("0")) if ob else Decimal("0")
            return _d(val), [], {}
        elif source.formula == Formula.INVOICE_TAX_NET:
            return self._normalize_resolved(snapshot, self._resolve_invoice_tax_net(snapshot))
        elif source.formula == Formula.STOCK_MOVES:
            from reports.inventory import stock_value
            return self._normalize_resolved(snapshot, stock_value(snapshot))
        elif source.formula == Formula.BANK_TXNS:
            return self._normalize_resolved(snapshot, self._resolve_bank_txns(snapshot))
        elif source.formula == Formula.CASH_TXNS:
            return self._normalize_resolved(snapshot, self._resolve_cash_txns(snapshot))
        elif source.formula == Formula.CLASSIFIED_SUM:
            return self._resolve_classified_sum(source)
        elif source.formula == Formula.EXPENSE_CATEGORY:
            return self._resolve_expense_category(source, snapshot)
        elif source.formula == Formula.BANK_FINANCIAL:
            return self._resolve_bank_financial(source, snapshot)
        elif source.formula == Formula.SQL_SOURCE:
            return self._resolve_sql_source(source, snapshot)
        else:
            import logging
            logging.getLogger("inventory").warning(
                f"ReportEngine._resolve: unknown formula {source.formula}, returning 0"
            )
            return Decimal("0"), [], {}

    def _resolve_cum(self, source: Source, snapshot, mode: str) -> tuple:
        """按 Bucket 选择 trace_biz_dc / trace_pnl_dc （期间模式） 或 trace_bal / trace_crd"""
        bucket = source.bucket
        start = snapshot.window_start
        end = snapshot.window_end

        d_total = Decimal("0")
        c_total = Decimal("0")
        all_ids: List[int] = []
        # 单条贡献方向与字段值同向:余额/期间净额按借向,贷向余额按贷向,定号走唯一入口
        side = 'credit' if mode == "crd" else 'debit'
        amounts: Dict[int, Decimal] = {}
        index = self._aml_row_index(snapshot)

        # 前缀聚合（#248 D2）：父编码直接引用而分录记在 4-2-2 子科目上时，
        # 精确匹配取到空、父行静默显示 0；前缀覆盖本科目及其全部子科目。
        prefix = getattr(source, "prefix_match", False)
        for code in source.codes:
            # 期间模式：PERIOD_NET 用 trace_pnl_dc
            # 累计模式：CUM_BALANCE/CUM_CREDIT 用 trace_bal/trace_crd（bs_cutoff 已在 snapshot 内）
            if mode == "period":
                if bucket == Bucket.PNL_EXCLUDED:
                    d, c, ids = (snapshot.trace_pnl_dc_prefix(code, start, end) if prefix
                                 else snapshot.trace_pnl_dc(code, start, end))
                elif bucket == Bucket.BUSINESS_ONLY:
                    d, c, ids = (snapshot.trace_biz_dc_prefix(code, start, end) if prefix
                                 else snapshot.trace_biz_dc(code, start, end))
                elif bucket == Bucket.INTERNAL_ONLY:
                    d, c, ids = (snapshot.trace_intl_dc_prefix(code, start, end) if prefix
                                 else snapshot.trace_intl_dc(code, start, end))
                else:
                    d, c, ids = (snapshot.trace_per_dc_prefix(code, start, end) if prefix
                                 else snapshot.trace_per_dc(code, start, end))
                d_total += d
                c_total += c
            else:
                d, c, ids = (snapshot.trace_cum_dc_prefix(code) if prefix
                             else snapshot.trace_cum_dc(code))
                d_total += d
                c_total += c
            all_ids.extend(ids)

        for aid in all_ids:
            row = index.get(aid)
            if row is not None:
                amounts[aid] = amounts.get(aid, Decimal("0")) + signed_by_side(row.debit_l2, row.credit_l2, side)

        if mode == "crd":
            return c_total - d_total, all_ids, amounts
        elif mode == "period":
            return d_total - c_total, all_ids, amounts
        else:  # bal
            return d_total - c_total, all_ids, amounts

    def _resolve_composite(self, source: Source, snapshot, start, end) -> tuple:
        """多科目多方向组合"""
        value = Decimal("0")
        all_ids: List[int] = []
        amounts: Dict[int, Decimal] = {}
        index = self._aml_row_index(snapshot)

        has_period = start is not None and end is not None

        for part in source.parts:
            for code in part.codes:
                if has_period:
                    if source.bucket == Bucket.PNL_EXCLUDED:
                        d, c, ids = snapshot.trace_pnl_dc(code, start, end)
                    elif source.bucket == Bucket.BUSINESS_ONLY:
                        d, c, ids = snapshot.trace_biz_dc(code, start, end)
                    else:
                        d, c, ids = snapshot.trace_per_dc(code, start, end)
                else:
                    # cumulative mode（BS 无 period_start/end）
                    # 注意：此分支忽略 source.bucket 声明（见 balance_sheet.py period_profit 注释）。
                    # period_profit 通过 bucket=ALL + trace_cum_dc 实现状态机：
                    # 未月结时 P&L 累计净值=利润；已月结后被 period_close 抵消=0，利润切换到 retained_earnings(crd 4103/4104)。
                    # 切勿让 bucket=PNL_EXCLUDED 在此分支生效，否则同一笔利润同时计入 period_profit 和 retained_earnings，双重计算。
                    if part.prefix_match:
                        d, c, ids = snapshot.trace_cum_dc_prefix(code)
                    else:
                        d, c, ids = snapshot.trace_cum_dc(code)

                if part.side == "debit":
                    value += d * part.sign
                elif part.side == "credit":
                    value += c * part.sign
                else:
                    value += (d - c) * part.sign

                # 单条贡献按同一 part 的方向与符号取,与该 part 对 value 的加法同源
                for aid in ids:
                    row = index.get(aid)
                    if row is None:
                        continue
                    if part.side == "debit":
                        take = row.debit_l2
                    elif part.side == "credit":
                        take = row.credit_l2
                    else:
                        take = signed_by_side(row.debit_l2, row.credit_l2, 'debit')
                    amounts[aid] = amounts.get(aid, Decimal("0")) + take * part.sign
                all_ids.extend(ids)

        return value, all_ids, amounts

    def _resolve_sum(self, source: Source, ctx: dict) -> tuple:
        """SUM_FIELDS：汇总子字段的 value，合并 contributions，支持 sign"""
        value = Decimal("0")
        all_ids: List[int] = []
        signs = source.signs or {}
        amounts = {}
        for dep in source.deps:
            if dep in ctx:
                v, ids, dep_amounts = ctx[dep]
                value += v * signs.get(dep, 1)
                all_ids.extend(ids)
                if dep_amounts is None:
                    # 任一子字段不可逐条分解,父字段也只落缺口,不拼一个对不上的数
                    amounts = None
                elif amounts is not None:
                    sign = signs.get(dep, 1)
                    for aid, amt in dep_amounts.items():
                        amounts[aid] = amounts.get(aid, Decimal("0")) + amt * sign
        return value, all_ids, amounts

    def _apply_transform(self, transform: Source, value, aml_ids, amounts, snapshot, ctx: dict):
        if transform.formula == Formula.POSITIVE_PART:
            v = max(value, Decimal("0"))
            if value < Decimal("0"):
                # 总额被截断,逐条贡献对不上截断后的值,落缺口而不是编一个能对上的数
                amounts = None
            return v, aml_ids, amounts
        elif transform.formula == Formula.NEGATIVE_PART:
            if value > Decimal("0"):
                return max(-value, Decimal("0")), aml_ids, None
            negated = None if amounts is None else {k: -v for k, v in amounts.items()}
            return max(-value, Decimal("0")), aml_ids, negated
        elif transform.formula == Formula.OPENING_FALLBACK:
            if value == Decimal("0") and snapshot.opening_balance:
                ob = snapshot.opening_balance
                fallback = _d(getattr(ob, transform.opening_key, Decimal("0")))
                if fallback != Decimal("0"):
                    # 值来自期初余额而非这些分录行,逐条贡献落缺口
                    return fallback, aml_ids, None
                return value, aml_ids, amounts
            return value, aml_ids, amounts
        elif transform.formula == Formula.SUBACCOUNT_FALLBACK:
            if value == Decimal("0") and transform.subaccount_codes:
                sub_value = Decimal("0")
                sub_ids = []
                sub_amounts = {}
                index = self._aml_row_index(snapshot)
                start = snapshot.window_start
                end = snapshot.window_end
                for sub_code in transform.subaccount_codes:
                    d, c, ids = snapshot.trace_pnl_dc(sub_code, start, end)
                    sub_value += d - c
                    sub_ids.extend(ids)
                for aid in sub_ids:
                    row = index.get(aid)
                    if row is not None:
                        sub_amounts[aid] = sub_amounts.get(aid, Decimal("0")) + signed_by_side(row.debit_l2, row.credit_l2, 'debit')
                return sub_value, sub_ids, sub_amounts
            return value, aml_ids, amounts
        elif transform.formula == Formula.NEGATE:
            negated = None if amounts is None else {k: -v for k, v in amounts.items()}
            return -value, aml_ids, negated
        return value, aml_ids, amounts

    # ── 非总账数据源 ──

    def _resolve_invoice_tax_net(self, snapshot) -> tuple:
        """发票表：销项税额 - 进项税额。返回 (value, [invoice_ids])"""
        from enums import InvoiceDirection, InvoiceType, CertificationStatus

        output_tax_l1 = Decimal("0")
        input_tax_l1 = Decimal("0")
        invoice_ids = []

        for inv in snapshot.invoices():
            is_red = inv.is_red_invoice
            if is_red and inv.booked_date_l1 is None:
                continue
            if inv.direction == InvoiceDirection.OUT:
                output_tax_l1 += _d(inv.tax_amount_l1)
                invoice_ids.append(inv.id)
            elif (inv.direction == InvoiceDirection.IN
                  and inv.invoice_type == InvoiceType.SPECIAL
                  and inv.certification_status_l3 == CertificationStatus.CERTIFIED):
                input_tax_l1 += _d(inv.tax_amount_l1)
                invoice_ids.append(inv.id)

        return output_tax_l1 - input_tax_l1, invoice_ids

    def _resolve_bank_txns(self, snapshot) -> tuple:
        txns = snapshot.bank_transactions()
        value = Decimal("0")
        ids = []
        for t in txns:
            if t.transaction_type == 'inflow':
                value += _d(t.amount_l1)
            else:
                value -= _d(t.amount_l1)
            ids.append(t.id)
        return value, ids

    def _resolve_cash_txns(self, snapshot) -> tuple:
        txns = snapshot.cash_flow_transactions()
        value = Decimal("0")
        ids = []
        for t in txns:
            if t.type == 'inflow':
                value += _d(t.amount_l1)
            else:
                value -= _d(t.amount_l1)
            ids.append(t.id)
        return value, ids

    def _resolve_classified_sum(self, source: Source) -> tuple:
        """从 _classified_cache 按 cf_code 取数求和。

        分类缓存只有每码净额与交易 id,没有单笔金额,逐条贡献落显式缺口,
        不在引擎侧重跑分类去凑数。
        """
        cache = self._classified_cache or {}
        value = Decimal("0")
        ids = []
        for code in source.codes:
            if code in cache:
                amount, code_ids = cache[code]
                value += amount
                ids.extend(code_ids)
        return value, ids, None

    def _resolve_expense_category(self, source: Source, snapshot) -> tuple:
        """按费用单类别取数：科目范围 × 来源费用单的 category 精确匹配集。

        「广告费 / 业务招待费 / 研究费用 / 开办费 / 商品维修费」五个利润表明细行
        都记在 6601 或 6602 下，靠费用单上用户明确选的类别区分，不靠科目编码。
        与 legacy `_confirmed_expense_details` 同一份口径：只统计 posted、
        非内部结转、来源是费用单且类别命中给定集合的凭证行。

        逐行贡献按凭证行 id 返回，进对账的 contributions 与下钻的来源回查。
        """
        from models import Expense
        from models_finance import AccountMove, AccountMoveLine, LedgerAccount

        start = snapshot.window_start
        end = snapshot.window_end
        categories = set(source.expense_categories or ())
        if not categories or not source.codes or start is None or end is None:
            return Decimal("0"), [], {}
        db = snapshot.session
        ledger = snapshot.ledger
        if ledger is None:
            return Decimal("0"), [], {}

        close_models = (EntityType.PERIOD_CLOSE.value, EntityType.YEAR_CLOSE.value)
        rows = db.query(
            AccountMoveLine.id, AccountMoveLine.debit_l2, AccountMoveLine.credit_l2,
            AccountMove.id,
        ).join(
            AccountMove, AccountMoveLine.move_id == AccountMove.id,
        ).join(
            LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id,
        ).join(
            Expense,
            (AccountMove.source_type == EntityType.EXPENSE.value)
            & (Expense.id == AccountMove.source_id),
        ).filter(
            AccountMove.ledger_id == ledger.id,
            LedgerAccount.ledger_id == ledger.id,
            Expense.account_id == snapshot.account_id,
            LedgerAccount.code.in_(list(source.codes)),
            AccountMove.date_l1 >= start.date(),
            AccountMove.date_l1 <= end.date(),
            AccountMove.state == "posted",
            Expense.category.in_(list(categories)),
            or_(AccountMove.source_type.is_(None), ~AccountMove.source_type.in_(close_models)),
        ).all()

        value = Decimal("0")
        ids: List[int] = []
        amounts: Dict[int, Decimal] = {}
        for aml_id, debit, credit, _move_id in rows:
            amount = signed_by_side(debit, credit, "debit")
            if not amount:
                continue
            value += amount
            ids.append(aml_id)
            amounts[aml_id] = amount
        return value, ids, amounts

    def _resolve_bank_financial(self, source: Source, snapshot) -> tuple:
        """财务费用里已由银行流水确认的利息：来源是银行流水且方向为 inflow。

        与 legacy `_bank_financial_details` 同一份口径：不从摘要或商品名称猜分类。
        红冲凭证要按原凭证的来源认（`is_reversal` 时取 `reversed_entry_id`），
        否则红冲会认不出它冲的是哪条银行流水，利息被重复计一次。
        """
        from models import BankTransaction
        from models_finance import AccountMove, AccountMoveLine, LedgerAccount

        start = snapshot.window_start
        end = snapshot.window_end
        if not source.codes or start is None or end is None:
            return Decimal("0"), [], {}
        db = snapshot.session
        ledger = snapshot.ledger
        if ledger is None:
            return Decimal("0"), [], {}

        origin = aliased(AccountMove)
        rows = db.query(
            AccountMoveLine.id, AccountMoveLine.debit_l2, AccountMoveLine.credit_l2,
        ).join(
            AccountMove, AccountMoveLine.move_id == AccountMove.id,
        ).join(
            LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id,
        ).join(
            origin,
            origin.id == case((AccountMove.is_reversal == True, AccountMove.reversed_entry_id),
                              else_=AccountMove.id),
        ).join(
            BankTransaction, BankTransaction.id == origin.source_id,
        ).filter(
            AccountMove.ledger_id == ledger.id,
            origin.ledger_id == ledger.id,
            LedgerAccount.ledger_id == ledger.id,
            LedgerAccount.code.in_(list(source.codes)),
            origin.source_type == EntityType.BANK_ENTRY.value,
            BankTransaction.account_id == snapshot.account_id,
            BankTransaction.transaction_type == 'inflow',
            AccountMove.date_l1 >= start.date(),
            AccountMove.date_l1 <= end.date(),
            AccountMove.state == "posted",
        ).all()

        value = Decimal("0")
        ids: List[int] = []
        amounts: Dict[int, Decimal] = {}
        for aml_id, debit, credit in rows:
            amount = signed_by_side(debit, credit, "debit")
            if not amount:
                continue
            value += amount
            ids.append(aml_id)
            amounts[aml_id] = amount
        return value, ids, amounts

    def _resolve_sql_source(self, source: Source, snapshot) -> tuple:
        """执行第二条独立取数路径：调声明里的具名查询函数，不在引擎侧解析语句文本。

        返回 None 表示这条直查没取到值，按缺值报错而不是折 0——空集求和为 0 由查询
        自身用 coalesce 写明，缺值顶 0 会让对账两侧同时「看起来平衡」。
        """
        ctx = SqlContext(
            session=snapshot.session,
            account_id=snapshot.account_id,
            period_start=snapshot.window_start,
            period_end=snapshot.window_end,
            bs_cutoff=snapshot.cutoff,
            opening_at=snapshot.opening_at,
        )
        value = source.resolver(ctx)
        if value is None:
            raise BusinessError(
                code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                data={"field": f"SQL_SOURCE:{source.sql_label}", "value": None},
            )
        return Decimal(str(value)), [], {}


def _biz_facts_index(snapshot, metas: dict) -> dict:
    """凭证来源 → 业务票面事实（行内下钻 biz_* 字段的唯一来源链）。

    来源链：trace 条目自带的 AccountMove.source_type + source_id（get_move_meta
    取回）→ SourceRef.of 校验类型与标识成对（类型须在来源引用词汇表内、标识
    非空）→ 按 EntityType 分派批量查业务原表。票面三事实的取值口径：
    - 单号：发票驱动订单优先取 auto_generated_from（写入时登记的关联发票号），
      否则取单据自身编号（销售/采购单号、银行流水号、垫付单号、发票号码）；
      费用单没有编号列（与 source_ref.SOURCE_DISPLAY_FIELDS 同一口径），落 null。
    - 往来方：销售单取客户名，无客户的散客单照系统语义显示「散客」；采购单
      取供应商名；个人垫付取垫付人；费用单与银行流水没有往来方列，落 null。
    - 票面日期：原表业务日期列（销售/采购/支出/交易/垫付/开票日期），与凭证
      date_l1 不同源时以票面日期为准；取不到落 null。
    单据类型标签不在这里取：它只依赖凭证来源类型（_format_contributions 经
    services.report_labels.source_type_label 走唯一表），与票面三事实是否
    解析得到无关。

    来源不在映射内（期初、结转、折旧、税计提等内部凭证）、原表查无此 id 或
    票面列为空的，一律显式 null——前端落缺口文本，不猜、不编造票号与往来方。
    """
    import models as m

    wanted: dict[str, set] = {}
    for meta in metas.values():
        ref = SourceRef.of(meta.get("source_model"), meta.get("source_id"))
        if ref is None or ref.normalized_id is None:
            continue
        wanted.setdefault(ref.source_type, set()).add(ref.normalized_id)

    facts: dict[tuple[str, int], dict] = {}
    db = snapshot.session
    account_id = snapshot.account_id

    sale_ids = wanted.get(EntityType.SALE_ORDER.value)
    if sale_ids:
        rows = db.query(m.SaleOrder.id, m.SaleOrder.auto_generated_from,
                        m.SaleOrder.order_no, m.SaleOrder.sale_date_l1,
                        m.Customer.name).outerjoin(
            m.Customer, m.SaleOrder.customer_id == m.Customer.id).filter(
            m.SaleOrder.account_id == account_id, m.SaleOrder.id.in_(sale_ids)).all()
        for _id, auto_invoice_no, order_no, sale_date, customer_name in rows:
            facts[(EntityType.SALE_ORDER.value, _id)] = {
                "biz_doc_no": (auto_invoice_no or "").strip() or order_no or None,
                # 散客是系统既有语义（customer_id 可空=散客），照用不翻译。
                "biz_counterparty": (customer_name or "").strip() or "散客",
                "biz_date": str(sale_date)[:10] if sale_date is not None else None,
            }

    purchase_ids = wanted.get(EntityType.PURCHASE_ORDER.value)
    if purchase_ids:
        rows = db.query(m.PurchaseOrder.id, m.PurchaseOrder.auto_generated_from,
                        m.PurchaseOrder.order_no, m.PurchaseOrder.purchase_date_l1,
                        m.Supplier.name).outerjoin(
            m.Supplier, m.PurchaseOrder.supplier_id == m.Supplier.id).filter(
            m.PurchaseOrder.account_id == account_id,
            m.PurchaseOrder.id.in_(purchase_ids)).all()
        for _id, auto_invoice_no, order_no, purchase_date, supplier_name in rows:
            facts[(EntityType.PURCHASE_ORDER.value, _id)] = {
                "biz_doc_no": (auto_invoice_no or "").strip() or order_no or None,
                # 供应商可空：无供应商落显式缺口，不编造往来方。
                "biz_counterparty": (supplier_name or "").strip() or None,
                "biz_date": str(purchase_date)[:10] if purchase_date is not None else None,
            }

    expense_ids = wanted.get(EntityType.EXPENSE.value)
    if expense_ids:
        rows = db.query(m.Expense.id, m.Expense.expense_date_l1).filter(
            m.Expense.account_id == account_id, m.Expense.id.in_(expense_ids)).all()
        for _id, expense_date in rows:
            # 费用单无编号列与往来方列：两个票面字段落显式缺口，不编造。
            facts[(EntityType.EXPENSE.value, _id)] = {
                "biz_doc_no": None, "biz_counterparty": None,
                "biz_date": str(expense_date)[:10] if expense_date is not None else None,
            }

    bank_ids = wanted.get(EntityType.BANK_ENTRY.value)
    if bank_ids:
        rows = db.query(m.BankTransaction.id, m.BankTransaction.reference_no,
                        m.BankTransaction.transaction_date_l1).filter(
            m.BankTransaction.account_id == account_id,
            m.BankTransaction.id.in_(bank_ids)).all()
        for _id, reference_no, txn_date in rows:
            facts[(EntityType.BANK_ENTRY.value, _id)] = {
                "biz_doc_no": (reference_no or "").strip() or None,
                "biz_counterparty": None,
                "biz_date": str(txn_date)[:10] if txn_date is not None else None,
            }

    advance_ids = wanted.get(EntityType.PERSONAL_ADVANCE.value)
    if advance_ids:
        rows = db.query(m.PersonalAdvance.id, m.PersonalAdvance.advance_no,
                        m.PersonalAdvance.advancer_name,
                        m.PersonalAdvance.advance_date_l1).filter(
            m.PersonalAdvance.account_id == account_id,
            m.PersonalAdvance.id.in_(advance_ids)).all()
        for _id, advance_no, advancer_name, advance_date in rows:
            facts[(EntityType.PERSONAL_ADVANCE.value, _id)] = {
                "biz_doc_no": (advance_no or "").strip() or None,
                "biz_counterparty": (advancer_name or "").strip() or None,
                "biz_date": str(advance_date)[:10] if advance_date is not None else None,
            }

    invoice_ids = wanted.get(EntityType.INVOICE.value)
    if invoice_ids:
        rows = db.query(m.Invoice.id, m.Invoice.invoice_no, m.Invoice.direction,
                        m.Invoice.buyer_name, m.Invoice.seller_name,
                        m.Invoice.counterparty_name,
                        m.Invoice.issue_date_l1).filter(
            m.Invoice.account_id == account_id,
            m.Invoice.id.in_(invoice_ids)).all()
        for _id, invoice_no, direction, buyer, seller, counterparty, issue_date in rows:
            # 往来方按方向取票面对方列：销项票取买方、进项票取销方，
            # 缺失回退 counterparty_name（红字级联凭证来源是红票本身）。
            counterparty_raw = (buyer if direction == InvoiceDirection.OUT else seller)
            counterparty_name = (counterparty_raw or counterparty or "").strip() or None
            facts[(EntityType.INVOICE.value, _id)] = {
                "biz_doc_no": (invoice_no or "").strip() or None,
                "biz_counterparty": counterparty_name,
                "biz_date": str(issue_date)[:10] if issue_date is not None else None,
            }

    return facts


def _d(v) -> Decimal:
    if v is None:
        return Decimal("0")
    return Decimal(str(v))
