"""Single posting engine: apply an already derived voucher layout in the caller's transaction."""
from __future__ import annotations

from datetime import datetime, date
from decimal import Decimal
from sqlalchemy.orm import Session
from models_finance import AccountMove, AccountMoveLine, LedgerAccount, generate_voucher_number
from accounting_engine import AccountingError, AccountingErrorCode
from engine_ledger import LedgerEngine
from rules import enforce_rules, enforce_journal_rules
from errors import BusinessError, ErrorCode
from utils.price import MONEY_TOLERANCE, zero_if_absent
from enums import AccountMoveState
from account_codes import CASH_ON_HAND
from services.journal_layout import JournalLayoutBuilder
from operation_result import EntityType
from services.period_voucher_source import PERIOD_POST_SOURCES, require_period_voucher_source
from services.tax_voucher_source import (
    TAX_VOUCHER_SOURCES,
    active_tax_move,
    require_tax_original_ancestor,
    require_tax_voucher_source,
    verify_declaration_voucher_lines,
)


class JournalEngine:
    """Post voucher, persist lines, update balances and reconcile atomically."""

    def __init__(self, db: Session):
        self.db = db
        self.ledger_engine = LedgerEngine(db)
        self.layout = JournalLayoutBuilder(db)

    def _source_error(self, detail):
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR, data={"details": detail})

    def _validate_reversal_origin(self, ledger_id, move_type, source):
        reverse = move_type == EntityType.REVERSE_ENTRY.value
        original_id = source.get("original_move_id")
        linked_id = source.get("reversed_entry_id")
        flag = source.get("is_reversal", False)
        if not reverse:
            if flag is not False or linked_id is not None or original_id is not None:
                self._source_error("正向凭证不能携带反向标记或原凭证引用")
            return None
        if flag is not True or type(original_id) is not int or original_id <= 0 or type(linked_id) is not int or linked_id != original_id:
            self._source_error("冲红必须明确同一张真实原凭证，布局原ID与落库冲红链接必须一致")
        original = self.db.get(AccountMove, original_id)
        if (original is None or original.ledger_id != ledger_id
                or original.state != AccountMoveState.POSTED or original.is_reversal is not False
                or not original.source_type or original.source_type != source.get("source_model")
                or original.source_id is None or original.source_id != source.get("source_id")):
            self._source_error("冲红的真实原凭证须为同总账、同来源类型及来源键的已过账正向凭证")
        if self.db.query(AccountMove.id).filter_by(reversed_entry_id=original_id).first() is not None:
            self._source_error("原凭证已存在冲红链接，不可再次冲红")
        # A genuine header alone does not authorize remapping foreign lines
        # onto an identically named account in this ledger.
        if (not original.line_ids or self.db.query(AccountMoveLine.id).join(
                LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id
        ).filter(AccountMoveLine.move_id == original_id, LedgerAccount.ledger_id == ledger_id).count() != len(original.line_ids)):
            self._source_error("原凭证明细与真实总账归属不一致")
        return original

    def _validate_source(self, ledger_id, move_type, source):
        # Restrict by actual source AND layout type. On reversal use the real
        # immutable original, never a caller's label or a different line source.
        original = self._validate_reversal_origin(ledger_id, move_type, source)
        source_kind = source.get("source_model")
        declaration_id = source.get("tax_declaration_id")
        period_id = source.get("account_period_id")
        protected = PERIOD_POST_SOURCES | TAX_VOUCHER_SOURCES.keys()
        if ((move_type in protected and source_kind != move_type)
                or (source_kind in protected and original is None and move_type != source_kind)
                or (original is not None and original.move_type in protected and original.move_type != source_kind)):
            self._source_error("税务/期间凭证的实际业务类型与明确来源不一致")
        if source_kind in protected and declaration_id is None and period_id is None:
            self._source_error("税务/期间凭证必须关联明确的真实申报版本或合法会计期间")
        if original is not None and (original.tax_declaration_id is not None or original.account_period_id is not None) and source_kind not in protected:
            self._source_error("明确税务或期间原凭证不能冒充其他业务冲红")
        if (period_id is not None or declaration_id is not None) and source.get("date") is None:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                data={"details": "凭证日期不可为空，请确保源单据有业务日期"})
        if period_id is not None:
            if declaration_id is not None:
                self._source_error("会计期间计提与正式申报凭证不可混用来源")
            require_period_voucher_source(self.db, ledger_id, source_kind, source.get("source_id"), period_id,
                                          source.get("date"), original_id=original.id if original is not None else None)
        if declaration_id is None:
            return original, None
        revision = require_tax_voucher_source(self.db, ledger_id, source_kind, source.get("source_id"),
                                              declaration_id, source.get("date"))
        if revision.is_current is not True:
            self._source_error("税凭证必须关联实际当前申报版本")
        active = active_tax_move(self.db, revision.account_id, source_kind, revision.period)
        if original is None:
            if active is not None:
                self._source_error("已有生效税凭证，须先完成明确原凭证的正式更正")
            return None, revision
        if active is None or active.id != original.id:
            self._source_error("税冲红必须针对真实当前有效原凭证")
        # The date, type, ledger, exact ancestor, and accounting-period VAT
        # special case already have a shared authoritative implementation.
        old = require_tax_original_ancestor(self.db, revision, original)
        return original, old

    def post(self, ledger_id: int, move_type: str, source: dict) -> AccountMove:
        original, tax_fact = self._validate_source(ledger_id, move_type, source)
        lines, journal_code, validation = self.layout.build(move_type, source)
        if tax_fact is not None:
            verify_declaration_voucher_lines(tax_fact, lines, reversal=original is not None)
        if any(line["account_code"] == CASH_ON_HAND
               and (zero_if_absent(line.get("debit")) or zero_if_absent(line.get("credit")))
               for line in lines):
            from services.manual_cash_policy import require_manual_cash_writes_enabled
            require_manual_cash_writes_enabled()

        self._validate(lines, validation)

        date_val = source.get("date")
        if date_val is None:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                data={"details": "凭证日期不可为空，请确保源单据有业务日期"})
        if isinstance(date_val, date) and not isinstance(date_val, str):
            date_str = date_val.isoformat()
        else:
            date_str = str(date_val)

        # 来源引用必须成对且非空：来源单据类型缺失/为空拒绝过账，
        # 不允许写 source_type 为 NULL 的凭证（NULL 行会让对账两路径语义相反，#277）
        source_model = source.get("source_model")
        if source_model is None or not str(source_model).strip():
            raise BusinessError(
                code=ErrorCode.JOURNAL_SOURCE_MODEL_REQUIRED,
                data={"move_type": move_type},
            )

        declaration_id = source.get("tax_declaration_id")
        account_period_id = source.get("account_period_id")

        move_name = source.get("move_name")
        name = move_name if move_name else generate_voucher_number(self.db, ledger_id, journal_code, date_str)
        move_date = date_val if isinstance(date_val, date) else datetime.strptime(date_str, "%Y-%m-%d").date()

        move = AccountMove(
            ledger_id=ledger_id,
            name=name,
            move_type=move_type,
            date_l1=move_date,
            state=AccountMoveState.DRAFT,
            source_type=source_model,
            source_id=source.get("source_id"),
            tax_declaration_id=declaration_id,
            account_period_id=account_period_id,
            # 补账凭证携带采购单引用（#331），供部分唯一索引在 DB 层拦「一单一补账」；
            # 其他凭证 source 不带该键 → NULL，不受索引约束
            purchase_order_ref=source.get("purchase_order_ref"),
            amount_total_l2=sum(Decimal(str(l["debit"])) for l in lines),
            is_reversal=source.get("is_reversal", False),
            reversed_entry_id=source.get("reversed_entry_id"),
        )
        self.db.add(move)
        self.db.flush()

        for line_data in lines:
            debit_val = Decimal(str(line_data.get("debit", 0)))
            credit_val = Decimal(str(line_data.get("credit", 0)))
            residual = debit_val or credit_val

            line = AccountMoveLine(
                move_id=move.id,
                ledger_account_id=self.layout.account_id(ledger_id, line_data["account_code"]),
                debit_l2=debit_val,
                credit_l2=credit_val,
                partner_id=line_data.get("partner_id"),
                partner_type=line_data.get("partner_type"),
                amount_residual_l2=residual,
            )
            self.db.add(line)
            # update_balance 只读行的 ledger_account_id/debit_l2/credit_l2 属性，
            # 不依赖行已落库（engine_ledger.update_balance），逐行 flush 改为循环后一次
            self.ledger_engine.update_balance(line)

        self.db.flush()

        # 封存前先写完明细，封存后只允许推进核销状态。整个过程共用调用方事务。
        move.state = AccountMoveState.POSTED
        self.db.flush()

        # AS-01 借贷平衡后写校验(纵深防御:即使 _validate 漏检,DB 层兜底)
        enforce_rules(self.db, ["AS-01"], {"move_id": move.id})

        # JR-01 凭证科目结构校验（补充 AS-01 盲区：科目是否正确）
        enforce_journal_rules(self.db, move.id)

        self._auto_reconcile(move)

        return move

    def _auto_reconcile(self, move: AccountMove):
        """应收应付自动核销：关联单据优先，其余按业务日期先发生先核销。"""
        from engine_receivable import ReceivableEngine

        ReceivableEngine(self.db).auto_reconcile(move)

    def _validate(self, lines: list, validation: dict):
        if validation.get("balance_check"):
            total_debit = sum(l["debit"] for l in lines)
            total_credit = sum(l["credit"] for l in lines)
            if abs(total_debit - total_credit) > MONEY_TOLERANCE:
                raise AccountingError(AccountingErrorCode.BALANCE_NOT_EQUAL,
                    f"借贷不平衡: 借={total_debit}, 贷={total_credit}")
