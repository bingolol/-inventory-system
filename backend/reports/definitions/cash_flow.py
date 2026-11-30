"""现金流量表定义 — 会小企03表

项目码、行次与官方名称的唯一真相源是 `reports/cash_flow_lines.py`；本文件只声明
「每个项目码怎么取数」：明细行按项目码逐个声明 SUM_CLASSIFIED，各活动段的
流入/流出/净额与期初/期末行用 SUM_FIELDS 引用明细行。

流入/流出的分界来自命名表里的 `display_negate`（官方表样支出项正数列示），
不在这里另写一份「哪些是流出」的清单——那份清单错一处，现金流净额就会静默错。
"""
from __future__ import annotations

from reports.cash_flow_lines import CASH_FLOW_ITEMS, CF_ACTIVITY_CODES
from reports.dsl import (
    Field, Bucket,
    SUM_FIELDS, SUM_CLASSIFIED, OPENING,
)

ACTIVITY_LABELS = (
    ("operating", "经营活动"),
    ("investing", "投资活动"),
    ("financing", "筹资活动"),
)


def _activity_inflow_codes(activity: str) -> list[str]:
    """一个活动段的流入项目码：官方表样未标 display_negate 的明细行。"""
    outflow = {item.code for item in CASH_FLOW_ITEMS if item.display_negate}
    return [code for code in CF_ACTIVITY_CODES[activity] if code not in outflow]


def _activity_outflow_codes(activity: str) -> list[str]:
    """一个活动段的流出项目码：官方表样标了 display_negate 的明细行。"""
    outflow = {item.code for item in CASH_FLOW_ITEMS if item.display_negate}
    return [code for code in CF_ACTIVITY_CODES[activity] if code in outflow]


def _build_fields() -> list[Field]:
    fields: list[Field] = []
    for activity, label in ACTIVITY_LABELS:
        fields.extend(
            Field(item.code, item.display_name,
                  source=SUM_CLASSIFIED([item.code]), visible=True)
            for item in CASH_FLOW_ITEMS
            if item.classifiable and item.activity == activity
        )
        fields.append(Field(f"{activity}_inflows", f"{label}现金流入",
                            source=SUM_FIELDS(_activity_inflow_codes(activity)),
                            visible=True))
        fields.append(Field(f"{activity}_outflows", f"{label}现金流出",
                            source=SUM_FIELDS(_activity_outflow_codes(activity)),
                            visible=True))
        fields.append(Field(f"net_{activity}", f"{label}现金流量净额",
                            source=SUM_FIELDS([f"{activity}_inflows",
                                               f"{activity}_outflows"]),
                            visible=True))

    fields.append(Field("net_cash_flow", "现金净增加额",
                        source=SUM_FIELDS(["net_operating", "net_investing",
                                           "net_financing"]),
                        visible=True))
    fields.append(Field("_beg_cash", None, source=OPENING("cash_balance"), visible=True))
    fields.append(Field("_beg_bank", None, source=OPENING("bank_balance"), visible=True))
    fields.append(Field("beginning_cash", "期初现金及现金等价物余额",
                        source=SUM_FIELDS(["_beg_cash", "_beg_bank"]), visible=True))
    fields.append(Field("ending_cash", "期末现金及现金等价物余额",
                        source=SUM_FIELDS(["beginning_cash", "net_cash_flow"]),
                        visible=True))
    return fields


CASH_FLOW = _build_fields()
