"""收件业务用途值集的出处一致性（#331）。

schemas.intake_business 的 purpose 校验走 enums.IntakeBusinessPurpose 全域，
services 的分支校验走四个 INTAKE_*_PURPOSE_VALUES 子集——两处必须同一值域：
全域少一个成员时，分支校验放行、schema 校验拒绝，同一次保存被两层判据打架。
"""
import enums
from enums import INTAKE_BUSINESS_PURPOSE_VALUES


def test_全域类成员等于四分支子集的并集():
    derived = tuple(dict.fromkeys(
        enums.PURCHASE_PURPOSE_VALUES
        + enums.INTAKE_SALE_PURPOSE_VALUES
        + enums.INTAKE_FIXED_ASSET_PURPOSE_VALUES
        + enums.INTAKE_EXPENSE_PURPOSE_VALUES))
    assert INTAKE_BUSINESS_PURPOSE_VALUES == derived, (
        f"IntakeBusinessPurpose 全域 {INTAKE_BUSINESS_PURPOSE_VALUES} 与分支子集并集 "
        f"{derived} 漂移；改值集先改分支子集，全域类跟着改")


def test_全域类成员与_purchase_purpose_采购支同源():
    # purchase 支不另立出处：全域的 materials/resale 与 PurchasePurpose 同值
    assert {"materials", "resale"} <= set(INTAKE_BUSINESS_PURPOSE_VALUES)
    assert set(enums.PURCHASE_PURPOSE_VALUES) <= set(INTAKE_BUSINESS_PURPOSE_VALUES)


def test_expense成员与实体类型同值():
    from operation_result import EntityType
    assert enums.IntakeBusinessPurpose.EXPENSE == EntityType.EXPENSE.value
