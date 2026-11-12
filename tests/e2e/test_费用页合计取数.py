"""专项测试：费用页「本月费用/筛选合计」不再对已加载分页求和（#174）

原始故障：`Expenses.vue` 的「本月费用」用 `useMonthTotal`、「筛选合计」用
`reduce`，两者都只在**已加载的那一页**上算钱。而 `Pagination` 的默认
`page_size` 是 20（`backend/dependencies.py`），页面又从不传 `page_size`
—— 所以不是票面猜的 1000 条截断，是 20 条就截断了，且「记录数」直接写
`expenses.length`，超过 20 笔的费用账看起来只有 20 笔。

口径（bigboss 拍板）：
- 本月费用 → 读申报口径利润表的 `total_operating_expenses`（总账费用科目借方发生额），
  与首页看板「费用」同一端点同一区间；冲红已被反向凭证抵掉，天然净额。
- 筛选合计与记录数 → 由 `/api/expenses` 按整个筛选集返回 `amount_total` 与 `total`。
"""
import re
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

FRONTEND_ROOT = Path(__file__).resolve().parents[2] / "frontend"
EXPENSES_VIEW = FRONTEND_ROOT / "src" / "views" / "Expenses.vue"

# 每笔 11.11，造 25 笔 > 默认 page_size=20，让「本页之和 ≠ 全量之和」必然成立
EXPENSE_AMOUNT = Decimal("11.11")
EXPENSE_COUNT = 25
# 本月费用增量用单独一笔，金额够独特以免与并发数据混淆
SINGLE_EXPENSE = Decimal("777.77")

Q2 = Decimal("0.01")


def _month_range(today=None):
    """复刻前端 getMonthRange()：本月 1 号到本月最后一天"""
    today = today or date.today()
    import calendar
    last_day = calendar.monthrange(today.year, today.month)[1]
    return today.replace(day=1).isoformat(), today.replace(day=last_day).isoformat()


def _create_expense(client, amount, label):
    response = client.post("/api/expenses", json={
        "payment_method": 'company', "payment_status": 'unpaid',
        "category": "办公用品", "functional_category": "管理费用",
        "amount": float(amount), "expense_date": date.today().isoformat(),
        "description": f"{label}-{amount}",
    })
    assert response.status_code in (200, 201), response.text
    from helpers import get_entity_id
    return get_entity_id(response.json())


def _list_summary(client, year, page_size):
    response = client.get(
        "/api/expenses", params={"year": year, "page": 1, "page_size": page_size}
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert "amount_total" in payload, f"/api/expenses 未返回 amount_total；实际键：{sorted(payload)}"
    return {
        "total": payload["total"],
        "amount_total": Decimal(str(payload["amount_total"])),
        "items": payload["items"],
    }


def _is_operating_expenses(client, start_date, end_date):
    response = client.get(
        "/api/financial-reports/income-statement",
        params={"start_date": start_date, "end_date": end_date},
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert "total_operating_expenses" in payload, (
        f"费用页所读的利润表键不在响应里；实际键：{sorted(payload)}"
    )
    return Decimal(str(payload["total_operating_expenses"]))


def test_expense_amount_total_covers_whole_filter_not_the_page(client):
    """截断判据：page_size=1 时本页只有 1 行，但 amount_total 覆盖整个筛选集"""
    year = date.today().year
    before = _list_summary(client, year, page_size=1)

    for index in range(EXPENSE_COUNT):
        _create_expense(client, EXPENSE_AMOUNT, f"截断场景-{index}")

    after = _list_summary(client, year, page_size=1)
    expected_delta = (EXPENSE_AMOUNT * EXPENSE_COUNT).quantize(Q2)

    assert after["total"] == before["total"] + EXPENSE_COUNT, (
        f"记录数应含全部 {EXPENSE_COUNT} 笔：{before['total']} → {after['total']}"
    )
    assert len(after["items"]) == 1, "分页本身应只返回 1 行，否则这个截断场景没成立"
    assert (after["amount_total"] - before["amount_total"]).quantize(Q2) == expected_delta, (
        f"后端合计应加 {expected_delta}，实际加 "
        f"{(after['amount_total'] - before['amount_total']).quantize(Q2)}"
    )

    # 旧写法的产物：对 items reduce 只会得到这一行的钱
    page_sum = sum((Decimal(str(i["amount"])) for i in after["items"]), Decimal("0"))
    assert page_sum != after["amount_total"], (
        "本页之和恰好等于全量之和，说明数据量没超过分页，判据退化成永真"
    )


def test_expense_amount_total_excludes_reversed(client):
    """冲红费用仍在列表里（审计可追溯），但不能继续算进合计"""
    year = date.today().year
    expense_id = _create_expense(client, SINGLE_EXPENSE, "冲红判据")

    before = _list_summary(client, year, page_size=1)
    assert before["amount_total"] >= SINGLE_EXPENSE

    reverse = client.post(f"/api/expenses/{expense_id}/reverse")
    assert reverse.status_code == 200, reverse.text

    after = _list_summary(client, year, page_size=1)
    assert (before["amount_total"] - after["amount_total"]).quantize(Q2) == SINGLE_EXPENSE, (
        "冲红后合计未净额化：已冲红的费用仍被算进「筛选合计」"
    )
    assert after["total"] == before["total"], (
        "冲红记录应留在列表里保留审计轨迹，不应从计数里消失"
    )


def test_expense_page_month_total_equals_income_statement_line(client):
    """费用页「本月费用」的来源就是利润表费用行：本月新增一笔，两处同增"""
    start_date, end_date = _month_range()
    before_is = _is_operating_expenses(client, start_date, end_date)

    _create_expense(client, SINGLE_EXPENSE, "本月费用判据")

    after_is = _is_operating_expenses(client, start_date, end_date)
    assert (after_is - before_is).quantize(Q2) == SINGLE_EXPENSE, (
        f"利润表费用行未随费用单据增加：{before_is} → {after_is}"
    )


def test_expenses_view_has_no_frontend_aggregation():
    """形态封锁：费用页不得再对列表数据算钱，也不得复用分页求和的 composable"""
    source = EXPENSES_VIEW.read_text(encoding="utf-8")
    assert ".reduce(" not in source, "Expenses.vue 仍在对列表数据 reduce 求金额合计"
    assert "useMonthTotal" not in source, (
        "Expenses.vue 仍在用 useMonthTotal —— 它对已加载分页 filter+reduce，"
        "本月合计必须由利润表或后端聚合返回"
    )
    assert "total_operating_expenses" in source, "Expenses.vue 不再读利润表费用行"
    assert "amount_total" in source, "Expenses.vue 不再读后端筛选合计"
    assert "expenses.length" not in source, (
        "Expenses.vue 的记录数仍在数已加载行数，超过一页就会少报"
    )


def test_record_count_comes_from_backend_total(client):
    """记录数走后端 total 字段，不是当前页条数"""
    source = EXPENSES_VIEW.read_text(encoding="utf-8")
    match = re.search(r"\{\s*label:\s*'记录数'.*?\}", source, re.S)
    assert match, "费用页「记录数」卡片不见了，改动前先确认是否有意"
    assert "pagination.total.value" in match.group(0), (
        f"「记录数」应读后端 total，实际：{match.group(0)}"
    )
