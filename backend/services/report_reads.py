"""读侧报表金额字段取数的唯一入口（#267）。

报表生成器输出缺键时不得折成 0：`0` 是金额值不是空值（AGENTS.md §4 兜底分支红线），
缺键一律按 `TRUTH_SOURCE_FIELD_MISSING`（ERROR_REGISTRY 模板）点名缺失字段：

- 写入/申报口径（如所得税报表字段落库）直接用 :func:`require_report_field` 抛错，
  阻断本次报表，不让负费用之类的假数进 `IncomeTaxReport`；
- 核对类函数（services/accounting_checks）先把缺口收拢成显式「无法判定」返回
  （见 :func:`missing_report_field_errors`），valid 保持 False、绝不为 True。

键名合法集与报表 DSL 的 Field.key 登记同源（backend/reports/definitions/*.py）；
护栏 G-40 读侧分支（dict_default_report_key_zero）也从该集合派生，不另抄清单。
"""
from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

import models
from errors import BusinessError, ErrorCode


def require_ledger_for_reports(db: Session, account_id: int) -> None:
    """报表族 HTTP 入口的账本缺口检查：账套存在但总账未初始化时显式报错（#284）。

    只挂在 BS / 利润表 / 现金流 / 汇总四个报表族端点；cwbb、precheck、税务核对、
    记账助手等消费者各有自己的显式缺口形态（ledger_missing issue / no_data），
    不走这里，LedgerSnapshot 构造器也不拦（写链懒建是既定设计）。
    """
    acct = db.query(models.Account).filter(models.Account.id == account_id).first()
    if acct is None:
        return  # 账套不存在由 LedgerSnapshot 构造器按 ACCOUNT_NOT_FOUND 处理
    from services.general_ledger_identity import get_existing_ledger
    if get_existing_ledger(db, account_id) is None:
        raise BusinessError(
            code=ErrorCode.LEDGER_NOT_INITIALIZED,
            data={"account_id": account_id, "account_code": acct.code, "account_name": acct.name},
        )


def report_field_missing_error(key: str, label: str) -> BusinessError:
    """构造（不抛出）缺字段业务错误，消息走 ERROR_REGISTRY 模板点名 {field_label}。"""
    return BusinessError(
        code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
        data={"field": key, "field_label": label},
    )


def require_report_field(data: dict[str, Any], key: str, label: str) -> Any:
    """键存在才取值；缺键即抛 TRUTH_SOURCE_FIELD_MISSING，绝不折 0。"""
    if key not in data or data[key] is None:
        raise report_field_missing_error(key, label)
    return data[key]


def missing_report_field_errors(
    data: dict[str, Any], fields: tuple[tuple[str, str], ...]
) -> list[BusinessError]:
    """按 fields 声明顺序收拢缺失键的错误清单；空列表 = 键全部在场。"""
    return [report_field_missing_error(key, label)
            for key, label in fields if key not in data or data[key] is None]


BALANCE_FIELDS = (
    ("total_assets", "资产负债表资产总计"),
    ("total_liabilities", "资产负债表负债合计"),
    ("total_equity", "资产负债表权益合计"),
)


def balance_difference(data):
    """同一张表内的恒等式，仅用于一致性检查。"""
    from decimal import Decimal

    def amount(key, label):
        raw = require_report_field(data, key, label)
        if isinstance(raw, dict):
            raw = require_report_field(raw, "value", label)
        return Decimal(str(raw))

    assets, liabilities, equity = (amount(*field) for field in BALANCE_FIELDS)
    combined = liabilities + equity
    diff = assets - combined
    if "total_liabilities_and_equity" in data:
        reported = amount("total_liabilities_and_equity", "资产负债表负债与权益合计")
        # 两项都必须成立，列报合计的尾差不能掩盖资产差额。
        return max(diff, reported - combined, key=abs)
    return diff


def income_tax_base(data):
    """申报、报表与向导共用的五个金额。营业费用单列时扣除已列示的税金。"""
    from utils import _d
    from utils.price import minus

    def amount(key, label):
        return _d(require_report_field(data, key, label))

    revenue = amount("revenue", "利润表营业收入")
    cost = amount("cost_of_goods_sold", "利润表营业成本")
    surcharge = amount("tax_surcharges", "利润表税金及附加")
    expenses = minus(amount("total_operating_expenses", "利润表营业费用合计"), surcharge)
    profit = amount("gross_profit_total", "利润表利润总额")
    return revenue, cost, surcharge, expenses, profit
