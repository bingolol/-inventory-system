"""资产引擎基类 — 固定资产/无形资产共享

消除 FixedAssetEngine 与 IntangibleAssetEngine 的镜像代码。
子类通过类属性配置模型、科目、状态规则等差异。
"""

from decimal import Decimal

from sqlalchemy.orm import Session



from finance_integration import post_journal
from rules import enforce_rules
from utils.period import period_end_date
from account_codes import ADMINISTRATIVE_EXPENSES
from operation_result import EntityType


class BaseAssetEngine:
    """资产引擎基类，子类配置模型与业务规则差异"""

    # 子类必须覆盖
    asset_model = None
    depreciation_model = None
    accumulated_attr: str = ""
    contra_account_code: str = ""
    depreciation_source_model: str = ""
    depreciation_move_name: str = "折旧/摊销"
    expense_account_code: str = ADMINISTRATIVE_EXPENSES

    def __init__(self, db: Session, account_id: int):
        self.db = db
        self.account_id = account_id

    def _raise_asset_not_found(self, asset_id: int):
        """子类必须覆写：按各自实体的正确错误码抛出（固定资产/无形资产语义不同）"""
        raise NotImplementedError(
            f"{type(self).__name__} 必须覆写 _raise_asset_not_found"
        )

    def _is_eligible(self, asset, period: str) -> bool:
        """资产当前是否应计提折旧/摊销"""
        return asset.status == "在用"

    def _date_rule_ok(self, asset, period: str) -> bool:
        """开始日期与计提期间的规则"""
        return True

    def _rule_param(self, asset_id: int) -> dict:
        """传给 enforce_rules 的参数"""
        return {"asset_id": asset_id}

    def calculate_monthly(self, asset) -> Decimal:
        raise NotImplementedError

    def prepare_depreciation(self, asset_id: int, period: str):
        """同一资产资格、原次及金额事实的只读解析。"""
        asset = self.db.query(self.asset_model).filter(
            self.asset_model.id == asset_id,
            self.asset_model.account_id == self.account_id,
        ).first()
        if not asset:
            self._raise_asset_not_found(asset_id)

        if not self._is_eligible(asset, period):
            return asset, None, Decimal("0")

        if not self._date_rule_ok(asset, period):
            return asset, None, Decimal("0")

        existing = self.db.query(self.depreciation_model).filter(
            self.depreciation_model.asset_id == asset_id,
            self.depreciation_model.period == period,
        ).first()
        if existing:
            return asset, existing, existing.amount_l2

        monthly = self.calculate_monthly(asset)
        if monthly <= 0:
            return asset, None, Decimal("0")

        return asset, None, monthly

    def depreciation_source(self, asset, period, amount, source_id=None):
        """同源构建凭证参数；规划时来源ID由实际落库结果槽绑定。"""
        return {"amount": amount, "expense_account_code": self.expense_account_code,
                "contra_account_code": self.contra_account_code,
                "source_model": self.depreciation_source_model, "source_id": source_id,
                "date": period_end_date(period),
                "description": f"{self.depreciation_move_name}: {asset.name} {period}"}

    def _record_depreciation(self, asset_id: int, period: str):
        """计提单个资产的月折旧/摊销"""
        asset, existing, monthly = self.prepare_depreciation(asset_id, period)
        if existing is not None:
            return existing
        if monthly <= 0:
            return None

        accumulated_before = Decimal(str(getattr(asset, self.accumulated_attr) or 0))
        accumulated_after = accumulated_before + monthly

        dep = self.depreciation_model(
            asset_id=asset_id,
            account_id=self.account_id,
            period=period,
            amount_l2=monthly,
            accumulated_before_l2=accumulated_before,
            accumulated_after_l2=accumulated_after,
        )
        self.db.add(dep)

        setattr(asset, self.accumulated_attr, accumulated_after)
        self.db.flush()

        source = self.depreciation_source(asset, period, monthly, dep.id)
        post_journal(self.db, self.account_id, EntityType.DEPRECIATION.value, source)

        enforce_rules(self.db, ["AS-05"], self._rule_param(asset_id))

        return dep

    def _batch_depreciate(self, period: str) -> list:
        """批量计提所有应计提资产"""
        assets = self.db.query(self.asset_model).filter(
            self.asset_model.account_id == self.account_id,
        ).all()
        results = []
        for asset in assets:
            dep = self._record_depreciation(asset.id, period)
            if dep:
                results.append(dep)
        return results
