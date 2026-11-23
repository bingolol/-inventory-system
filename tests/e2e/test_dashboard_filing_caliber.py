"""专项测试：看板金额取数键与申报口径利润表响应对照（#169）

原始故障：看板读 /api/reports/profit 的 `total_revenue`，后端实际返回
`total_sale_amount` / `total_revenue_l1`。不存在的键被前端折算成 0，收入恒为 0，
毛利和净利跟着错，而成本和笔数是对的 —— 半对半错最难被发现。

本测试把「看板所读的每个响应键必须在该端点真实响应里存在」钉成断言，
并锁住看板对业务利润接口 /api/reports/profit 的零调用（#158 下线的前提）。
"""
import calendar
import re
from datetime import date
from pathlib import Path

FRONTEND_ROOT = Path(__file__).resolve().parents[2] / "frontend"
DASHBOARD_SOURCE = FRONTEND_ROOT / "src" / "composables" / "useDashboardData.js"
# 两个看板共用同一个取数模块（#355）：财务总览也在链上，形态封锁对两页同时生效。
DASHBOARD_CHAIN_FILES = (
    DASHBOARD_SOURCE,
    FRONTEND_ROOT / "src" / "views" / "Dashboard.vue",
    FRONTEND_ROOT / "src" / "views" / "FinancialOverview.vue",
)

# 票面归一表：看板字段 → 申报口径利润表响应键
EXPECTED_FIELD_KEYS = {
    "total_revenue": "revenue",
    "total_cost": "cost_of_goods_sold",
    "total_expenses": "total_operating_expenses",
    "gross_profit": "gross_profit",
    "net_profit": "net_profit",
}

_MAPPING_RE = re.compile(
    r"export const DASHBOARD_PROFIT_FIELD_KEYS\s*=\s*\{(?P<body>.*?)\n\}", re.S
)
_ENTRY_RE = re.compile(r"(?P<field>[\w]+)\s*:\s*['\"](?P<key>[^'\"]+)['\"]")


def _month_range(today=None):
    """复刻前端 getMonthRange()：本月 1 号到本月最后一天"""
    today = today or date.today()
    last_day = calendar.monthrange(today.year, today.month)[1]
    return today.replace(day=1).isoformat(), today.replace(day=last_day).isoformat()


def _dashboard_profit_field_keys():
    source = DASHBOARD_SOURCE.read_text(encoding="utf-8")
    match = _MAPPING_RE.search(source)
    assert match, (
        "看板取数映射 DASHBOARD_PROFIT_FIELD_KEYS 不在了：改看板金额来源时"
        "必须同步维护这张表，否则字段名漂移又会静默折算成 0"
    )
    return {m.group("field"): m.group("key") for m in _ENTRY_RE.finditer(match.group("body"))}


def test_dashboard_profit_mapping_matches_filing_caliber():
    """看板金额字段映射逐字段等于票面归一表（申报口径利润表键）"""
    assert _dashboard_profit_field_keys() == EXPECTED_FIELD_KEYS


def test_dashboard_keys_exist_in_income_statement_response(client):
    """键对照：看板实际所读的每个键都在利润表真实响应里，缺一个就红"""
    start_date, end_date = _month_range()
    response = client.get(
        "/api/financial-reports/income-statement",
        params={"start_date": start_date, "end_date": end_date},
    )
    assert response.status_code == 200, response.text
    payload = response.json()

    read_keys = set(_dashboard_profit_field_keys().values())
    missing = sorted(read_keys - set(payload))
    assert not missing, (
        f"看板取数键 {missing} 不在利润表响应里；实际返回键：{sorted(payload)}"
    )
    # 业务口径的旧键不应再出现在申报口径响应里（防止两套口径混用）
    for legacy_key in ("total_sale_amount", "total_revenue_l1", "sale_count"):
        assert legacy_key not in payload

    for key in read_keys:
        assert isinstance(payload[key], (int, float)), (
            f"看板所读的利润表键 {key} 不是数值：{payload[key]!r}"
        )


def test_dashboard_sale_count_comes_from_order_list(client):
    """笔数保留业务来源：/api/sales 的分页响应必须带 total（看板读的就是这个键）"""
    start_date, end_date = _month_range()
    response = client.get(
        "/api/sales",
        params={
            "start_date": start_date,
            "end_date": end_date,
            "status": "completed",
            "page": 1,
            "page_size": 1,
        },
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert "total" in payload and "items" in payload


def test_dashboard_no_longer_calls_business_profit_report():
    """看板链路上零调用 /api/reports/profit（#158 下线该接口的前提）"""
    for path in DASHBOARD_CHAIN_FILES:
        source = path.read_text(encoding="utf-8")
        assert "getProfitReport" not in source, f"{path.name} 仍在调用业务利润接口"
        assert "reports/profit" not in source, f"{path.name} 仍指向 /api/reports/profit"
