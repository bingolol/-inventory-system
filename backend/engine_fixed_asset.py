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
from enums import FlowBusinessKind
from finance_integration import post_journal
from cost_engine import straight_line_depreciation
from utils.price import quantize
from lineage import writes, derives, reads
from rules import enforce_rules
from engine_asset_base import BaseAssetEngine
from account_codes import ACCUMULATED_DEPRECIATION, FIXED_ASSETS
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

    def _clear_invoice_links(self, asset_id: int) -> None:
        """清空关联发票对本资产的引用（related_order_id/type 置空，发票保留）"""
        invoices = self.db.query(models.Invoice).filter(
            models.Invoice.related_order_id == asset_id,
            models.Invoice.related_order_type == EntityType.FIXED_ASSET.value,
            models.Invoice.account_id == self.account_id,
        ).all()
        for inv in invoices:
            inv.related_order_id = None
            inv.related_order_type = None

    # 折旧起始期间由资产启用日期决定
    @reads(FixedAsset.start_date_l1)
    def _date_rule_ok(self, asset, period: str) -> bool:
        if not asset.start_date_l1:
            return True
        dep_year, dep_month = map(int, period.split("-"))
        return not (dep_year < asset.start_date_l1.year or (
            dep_year == asset.start_date_l1.year and dep_month <= asset.start_date_l1.month
        ))

    @derives(FixedAsset.accumulated_depreciation_l4, from_fields=[FixedAssetDepreciation.amount_l2])
    def record_disposal(self, asset_id: int, disposal_price: Optional[Decimal] = None,
                        disposal_date: Optional[date] = None,
                        bank_account_id: Optional[int] = None) -> None:
        """处置（报废/出售）固定资产

        1. 更新资产状态为"报废"
        2. 生成处置凭证（冲销账面价值 + 处置损益）
        3. 清空关联发票对本资产的引用（发票本身保留可查）
        4. 处置价格 > 0 且提供 bank_account_id 时：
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
        if disposal_price is None:
            raise BusinessError(
                code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                data={"field_label": "固定资产处置价格（无偿处置请显式传 0）"},
            )
        asset = self.db.query(models.FixedAsset).filter(
            models.FixedAsset.id == asset_id,
            models.FixedAsset.account_id == self.account_id,
        ).first()
        if not asset:
            raise BusinessError(code=ErrorCode.FIXED_ASSET_NOT_FOUND,
                                data={"asset_id": asset_id})
        if asset.status == "报废":
            return

        asset.status = "报废"
        self.db.flush()

        # 处置即清开发票关联：资产退出后原引用悬空，引用清空、发票保留可查。
        # 处置是资产退出的唯一入口，清关联只在这里发生。
        self._clear_invoice_links(asset_id)

        original = Decimal(str(asset.original_value_l1))
        accumulated = Decimal(str(asset.accumulated_depreciation_l4))
        net_value = original - accumulated
        disposal_price = Decimal(str(disposal_price))
        diff = disposal_price - net_value

        # 修复 #7：强制要求 disposal_date，避免跨月补录时凭证日期为 today
        # 原代码 disposal_date or date.today() 导致跨月处置时 BS 不平。
        # 与 sale_date/return_date 一致，要求显式传入业务日期。
        if disposal_date is None:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": "处置日期不能为空，请提供业务发生日期"},
                ai_instruction="STOP_RETRYING. disposal_date 必填，请提供处置业务日期（如 2025-06-28）。"
            )
        source = {
            "original_value": original,
            "accumulated_depreciation": accumulated,
            "net_value": net_value,
            "disposal_price": disposal_price,
            "diff": diff,
            "source_model": EntityType.FIXED_ASSET_DISPOSAL.value,
            "source_id": asset_id,
            "date": disposal_date,
            "description": f"固定资产处置: {asset.name}",
            # 原值科目与备抵科目按被处置资产类型传入（固定资产 1601/1602），不在凭证层猜
            "asset_account_code": FIXED_ASSETS,
            "contra_account_code": ACCUMULATED_DEPRECIATION,
        }
        post_journal(self.db, self.account_id, EntityType.ASSET_DISPOSAL.value, source)

        # AS-07 处置凭证科目校验(必须用 6301/6701 营业外收支；禁止 6111；6711 仅用于税收滞纳金)
        enforce_rules(self.db, ["AS-07"], {"asset_id": asset_id})

        # 处置价格 > 0 → 银行收到处置款，同步创建银行流水（与 1002 总账科目保持一致）
        # 未提供 bank_account_id 时按原逻辑仅更新总账（向后兼容）
        if disposal_price > 0 and bank_account_id is not None:
            from engine_bank import BankEngine
            # 经 BankEngine.record_transaction 统一入口写入
            # 处置固定资产属于投资活动现金流（CAS 31），分类由引擎按业务事实派生（#216）
            BankEngine(self.db, self.account_id).record_transaction(
                bank_account_id=bank_account_id,
                transaction_type="inflow",
                amount=disposal_price,
                transaction_date=disposal_date,
                description=f"固定资产处置款: {asset.name}",
                business_kind=FlowBusinessKind.FIXED_ASSET_INTANGIBLE,
                source_type=EntityType.FIXED_ASSET_DISPOSAL.value,
                source_id=asset_id,
            )
