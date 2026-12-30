"""固定资产引擎 — 折旧计提/处置的唯一入口

FixedAssetDepreciation 是折旧事实的真相源，
FixedAsset.accumulated_depreciation 仅为缓存。
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Optional, List


import models
from models import FixedAsset, FixedAssetDepreciation
from errors import BusinessError, ErrorCode
from enums import ACTIVE_ASSET_STATUSES, FlowBusinessKind, TransactionType
from finance_integration import get_existing_ledger_id, post_journal
from domain.fixed_asset_disposal import parse_disposal_date, validate_disposal_funding
from cost_engine import straight_line_depreciation
from utils.price import quantize
from lineage import writes, derives, reads
from rules import enforce_rules
from engine_asset_base import BaseAssetEngine
from account_codes import ACCUMULATED_DEPRECIATION, BANK_DEPOSITS, FIXED_ASSETS
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from operation_result import EntityType


class FixedAssetEngine(BaseAssetEngine):

    asset_model = models.FixedAsset
    depreciation_model = models.FixedAssetDepreciation
    accumulated_attr = "accumulated_depreciation_l4"
    contra_account_code = ACCUMULATED_DEPRECIATION
    depreciation_source_model = EntityType.FIXED_ASSET_DEPRECIATION.value
    depreciation_move_name = "固定资产折旧"

    @reads(FixedAsset.salvage_rate_l3)
    @reads(FixedAsset.useful_life_l3)
    @reads(FixedAsset.original_value_l1)
    def calculate_monthly(self, asset: models.FixedAsset) -> Decimal:
        original = Decimal(str(asset.original_value_l1))
        salvage_rate = Decimal(str(asset.salvage_rate_l3))
        useful_life = int(asset.useful_life_l3)
        accumulated = Decimal(str(asset.accumulated_depreciation_l4))
        monthly = straight_line_depreciation(original, useful_life, accumulated, salvage_rate)
        # 原月额向下取分时，最后一期也要结清尾差，不增加第 N+1 期。
        # 只有同账本既有流水期数与累计额均匹配正常进度，才认定为最后一期；
        # 不因日历跨度、期初余额或缺少明细而提前提足。
        if monthly > 0 and accumulated == monthly * (useful_life - 1):
            remaining = quantize(original * (Decimal("1") - salvage_rate)) - accumulated
            if remaining > monthly:
                recorded = self.db.query(FixedAssetDepreciation).filter_by(
                    account_id=self.account_id, asset_id=asset.id,
                ).count()
                if recorded == useful_life - 1:
                    return remaining
        return monthly

    @writes(FixedAssetDepreciation.amount_l2)
    @writes(FixedAssetDepreciation.accumulated_before_l2)
    @writes(FixedAssetDepreciation.accumulated_after_l2)
    @derives(FixedAsset.accumulated_depreciation_l4, from_fields=[FixedAssetDepreciation.amount_l2])
    def record_depreciation(self, asset_id: int, period: str
                            ) -> Optional[models.FixedAssetDepreciation]:
        return self._record_depreciation(asset_id, period)

    def batch_depreciate(self, period: str
                         ) -> List[models.FixedAssetDepreciation]:
        return self._batch_depreciate(period)

    def preview_batch_depreciate(self, period: str) -> list[dict]:
        """按正式写入同一资格、日期、幂等与金额规则预览，不写任何事实。"""
        assets = self.db.query(models.FixedAsset).filter(
            models.FixedAsset.account_id == self.account_id,
        ).all()
        preview = []
        for asset in assets:
            if not self._is_eligible(asset, period) or not self._date_rule_ok(asset, period):
                continue
            existing = self.db.query(models.FixedAssetDepreciation).filter(
                models.FixedAssetDepreciation.asset_id == asset.id,
                models.FixedAssetDepreciation.period == period,
            ).first()
            if existing:
                amount = existing.amount_l2
                replayed = True
            else:
                amount = self.calculate_monthly(asset)
                replayed = False
            preview.append({
                "asset_id": asset.id,
                "name": asset.name,
                "original_value": asset.original_value_l1,
                "amount": amount,
                "replayed": replayed,
            })
        return preview

    def _raise_asset_not_found(self, asset_id: int):
        raise BusinessError(code=ErrorCode.FIXED_ASSET_NOT_FOUND,
                            data={"asset_id": asset_id})

    # 折旧起始期间由资产启用日期决定
    @reads(FixedAsset.start_date_l1)
    def _date_rule_ok(self, asset, period: str) -> bool:
        if not asset.start_date_l1:
            return True
        dep_year, dep_month = map(int, period.split("-"))
        return not (dep_year < asset.start_date_l1.year or (
            dep_year == asset.start_date_l1.year and dep_month <= asset.start_date_l1.month
        ))

    @reads(AccountMoveLine.debit_l2)
    @reads(AccountMoveLine.credit_l2)
    @reads(models.BankTransaction.amount_l1)
    @reads(models.BankTransaction.transaction_date_l1)
    def _existing_disposal_receipt(self, asset_id, amount, disposal_date, bank_account_id):
        ledger_id = get_existing_ledger_id(self.db, self.account_id)
        if ledger_id is None:
            return None
        moves = self.db.query(AccountMove).filter(
            AccountMove.ledger_id == ledger_id,
            AccountMove.source_type == EntityType.FIXED_ASSET_DISPOSAL.value,
            AccountMove.source_id == asset_id,
            AccountMove.is_reversal.is_(False), AccountMove.state == "posted",
        ).all()
        if len(moves) != 1 or moves[0].date_l1 != disposal_date:
            return None
        move = moves[0]
        if self.db.query(AccountMove.id).filter(
            AccountMove.ledger_id == ledger_id, AccountMove.reversed_entry_id == move.id,
            AccountMove.is_reversal.is_(True), AccountMove.state == "posted",
        ).first() is not None:
            return None
        lines = self.db.query(AccountMoveLine).join(
            LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id,
        ).filter(AccountMoveLine.move_id == move.id, LedgerAccount.ledger_id == ledger_id,
                 LedgerAccount.code == BANK_DEPOSITS).all()
        if sum((row.debit_l2 - row.credit_l2 for row in lines), Decimal("0")) != amount:
            return None
        txs = self.db.query(models.BankTransaction).filter(
            models.BankTransaction.account_id == self.account_id,
            models.BankTransaction.source_type == EntityType.FIXED_ASSET_DISPOSAL.value,
            models.BankTransaction.source_id == asset_id,
            models.BankTransaction.is_reversed.is_(False),
        ).all()
        if amount == 0:
            if txs:
                return None
            bank_tx_id = None
        else:
            if not (len(txs) == 1 and txs[0].bank_account_id == bank_account_id
                    and txs[0].transaction_type == TransactionType.INFLOW
                    and txs[0].amount_l1 == amount
                    and txs[0].transaction_date_l1.date() == disposal_date):
                return None
            bank_tx_id = txs[0].id
        return {"asset_id": asset_id, "voucher_id": move.id,
                "bank_transaction_id": bank_tx_id, "replayed": True}

    def prepare_disposal(self, asset_id, disposal_price, disposal_date, bank_account_id, *, lock=False):
        """One canonical precondition and original-source check; preview has no writes."""
        disposal_date = parse_disposal_date(disposal_date)
        disposal_price = validate_disposal_funding(disposal_price, bank_account_id)
        asset = self.db.query(models.FixedAsset).filter(
            models.FixedAsset.id == asset_id,
            models.FixedAsset.account_id == self.account_id,
        ).first()
        if not asset:
            raise BusinessError(code=ErrorCode.FIXED_ASSET_NOT_FOUND,
                                data={"asset_id": asset_id})
        if asset.start_date_l1 is None:
            raise BusinessError(code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                                data={"field_label": "固定资产启用日期"})
        if disposal_date < asset.start_date_l1:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                data={"details": "处置日期不得早于固定资产启用日期"})
        from engine_bank import BankEngine
        if disposal_price > 0:
            BankEngine(self.db, self.account_id).require_account(bank_account_id, lock=lock)
        if asset.status == "报废":
            previous = self._existing_disposal_receipt(asset_id, disposal_price, disposal_date, bank_account_id)
            if previous is not None:
                return asset, disposal_price, disposal_date, previous
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                data={"details": "固定资产已处置，原日期、金额或到账账户不一致或原凭证待核；请查询原凭证。"})
        if asset.status not in ACTIVE_ASSET_STATUSES:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                data={"details": "固定资产当前状态不允许处置，请核对原资产。"})
        # 卡片仍在用却有处置历史：不能让旧凭证幂等回执和新银行款混成一笔。
        ledger_id = get_existing_ledger_id(self.db, self.account_id)
        if ledger_id is None:
            raise BusinessError(code=ErrorCode.LEDGER_OWNERSHIP_UNRESOLVED)
        if (self.db.query(AccountMove.id).filter(
                AccountMove.ledger_id == ledger_id,
                AccountMove.source_type == EntityType.FIXED_ASSET_DISPOSAL.value,
                AccountMove.source_id == asset_id,
            ).first() is not None
            or self.db.query(models.BankTransaction.id).filter(
                models.BankTransaction.account_id == self.account_id,
                models.BankTransaction.source_type == EntityType.FIXED_ASSET_DISPOSAL.value,
                models.BankTransaction.source_id == asset_id,
            ).first() is not None):
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                data={"details": "资产状态与已有处置来源不一致或存在待核的冲红历史，请先核对原处置记录。"})
        return asset, disposal_price, disposal_date, None

    @reads(FixedAssetDepreciation.amount_l2)
    @reads(FixedAssetDepreciation.accumulated_before_l2)
    @reads(FixedAssetDepreciation.accumulated_after_l2)
    def current_depreciation_basis(self, asset, as_of=None):
        """Actual depreciation chain and related posted journal, never card cache."""
        from rules.runtime_checks import require_fixed_asset_cache_matches
        from domain.ledger_sign import signed_by_side
        from utils.period import period_end_date
        from datetime import date
        ledger_id = get_existing_ledger_id(self.db, self.account_id)
        if asset.account_id != self.account_id or ledger_id is None:
            raise BusinessError(code=ErrorCode.LEDGER_OWNERSHIP_UNRESOLVED)
        rows = self.db.query(FixedAssetDepreciation).filter_by(asset_id=asset.id).order_by(
            FixedAssetDepreciation.id).all()
        accumulated = Decimal("0")
        for row in rows:
            def bad():
                return BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR, data={
                    "details": f"固定资产 #{asset.id} 折旧流水 #{row.id} 原归属、日期、累计或凭证链不完整，需先核对真实原件"})
            if row.account_id != self.account_id or row.amount_l2 is None or row.amount_l2 <= 0:
                raise bad()
            if row.accumulated_before_l2 != accumulated or row.accumulated_after_l2 != accumulated + row.amount_l2:
                raise bad()
            end = period_end_date(row.period)
            if as_of is not None and end > as_of:
                raise bad()
            original = self.db.query(AccountMove).filter_by(ledger_id=ledger_id,
                source_type=self.depreciation_source_model, source_id=row.id,
                state="posted", is_reversal=False).all()
            if len(original) != 1 or original[0].date_l1 != end or not isinstance(end,date):
                raise bad()
            move=original[0]
            if self.db.query(AccountMove.id).filter_by(reversed_entry_id=move.id, state="posted", is_reversal=True).first():
                raise bad()
            lines = self.db.query(AccountMoveLine, LedgerAccount).join(
                LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id).filter(
                AccountMoveLine.move_id == move.id, LedgerAccount.ledger_id == ledger_id).all()
            if (len(lines) != len(move.line_ids) or not lines
                    or any(line.debit_l2 is None or line.credit_l2 is None for line,_ in lines)
                    or sum(signed_by_side(line.debit_l2,line.credit_l2,"credit_net") for line,account in lines
                           if account.code == self.contra_account_code) != row.amount_l2
                    or sum(signed_by_side(line.debit_l2,line.credit_l2,"net") for line,_ in lines) != 0):
                raise bad()
            accumulated = row.accumulated_after_l2
        require_fixed_asset_cache_matches(asset, accumulated)
        return accumulated

    def disposal_source(self, asset, disposal_price, disposal_date):
        """Same actual L2 source facts for planning and posting."""
        original = Decimal(str(asset.original_value_l1))
        accumulated = self.current_depreciation_basis(asset, as_of=disposal_date)
        net_value = original - accumulated
        disposal_price = Decimal(str(disposal_price))
        diff = disposal_price - net_value

        return {
            "original_value": original,
            "accumulated_depreciation": accumulated,
            "net_value": net_value,
            "disposal_price": disposal_price,
            "diff": diff,
            "source_model": EntityType.FIXED_ASSET_DISPOSAL.value,
            "source_id": asset.id,
            "date": disposal_date,
            "description": f"固定资产处置: {asset.name}",
            # 原值科目与备抵科目按被处置资产类型传入（固定资产 1601/1602），不在凭证层猜
            "asset_account_code": FIXED_ASSETS,
            "contra_account_code": ACCUMULATED_DEPRECIATION,
        }

    @derives(FixedAsset.accumulated_depreciation_l4, from_fields=[FixedAssetDepreciation.amount_l2])
    def record_disposal(self, asset_id: int, disposal_price: Optional[Decimal] = None,
                        disposal_date: Optional[date] = None,
                        bank_account_id: Optional[int] = None) -> dict:
        """处置（报废/出售）固定资产

        1. 更新资产状态为"报废"
        2. 生成处置凭证（冲销账面价值 + 处置损益）
        3. 保留关联原购入发票及历史凭证
        4. 处置价格 > 0 必须提供实际到账 bank_account_id：
           - 创建 BankTransaction（inflow，投资活动现金流）
           - 同步银行账户余额（与 1002 总账科目保持一致）

        小企业会计准则：固定资产处置损益一律计入营业外收支，不使用"资产处置损益"科目。
        处置价格 > 账面净值 → 营业外收入（6301）
        处置价格 < 账面净值 → 营业外支出（6701）
        处置价格 = 账面净值 → 无损益

        D-8 / BR-21: disposal_date 必填，不允许 date.today() 兜底（见下方校验），
        避免 BS 按 cutoff 过滤时资产处置凭证被排除（与 reverse_journal 同类问题）。

        disposal_price 必填：省略不等于 0。无偿处置/报废请显式传 Decimal("0")。
        缺值当 0 会让 diff = 0 - net_value，整笔资产按全损记账（G-54）。
        """
        asset, disposal_price, disposal_date, previous = self.prepare_disposal(
            asset_id, disposal_price, disposal_date, bank_account_id, lock=True)
        if previous is not None:
            return previous
        from engine_bank import BankEngine
        asset.status = "报废"
        self.db.flush()

        # 处置保留原始购入发票的资产关联，历史仍可按原单回查。
        source = self.disposal_source(asset, disposal_price, disposal_date)
        move = post_journal(self.db, self.account_id, EntityType.ASSET_DISPOSAL.value, source)

        # AS-07 处置凭证科目校验(必须用 6301/6701 营业外收支；禁止 6111；6711 仅用于税收滞纳金)
        enforce_rules(self.db, ["AS-07"], {"asset_id": asset_id})

        # 正价只代表已核实实际到账，银行流水与处置凭证同一事务。
        bank_tx_id = None
        if disposal_price > 0:
            # 经 BankEngine.record_transaction 统一入口写入
            # 处置固定资产属于投资活动现金流（CAS 31），分类由引擎按业务事实派生（#216）
            bank_tx = BankEngine(self.db, self.account_id).record_transaction(
                bank_account_id=bank_account_id,
                transaction_type="inflow",
                amount=disposal_price,
                transaction_date=disposal_date,
                description=f"固定资产处置款: {asset.name}",
                business_kind=FlowBusinessKind.FIXED_ASSET_INTANGIBLE,
                source_type=EntityType.FIXED_ASSET_DISPOSAL.value,
                source_id=asset_id,
            )
            bank_tx_id = bank_tx.id
        return {"asset_id": asset_id, "voucher_id": move.id,
                "bank_transaction_id": bank_tx_id, "replayed": False}
