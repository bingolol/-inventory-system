"""个人流水查询端点的合计字段契约（#201 补强）。

原始缺口：GET /api/personal 返回 sum_income/sum_expense/sum_balance 三个
合计字段，全仓（含 unit/golden/e2e）没有任何测试读过它们——只有
tests/unit/test_api_response_keys.py 的键注册表登记过 key 存在性。
半年业务模拟里的三条用例只断言"能创建 + 有 items 键"，金额从不核对。

这里钉住 router（backend/routers/personal.py:66-75）与 crud
（backend/crud/personal.py:18-37）的真实契约：
- sum_balance 恒等于 sum_income - sum_expense（router 里的减法）
- 空结果集合计为 0，而不是 None/字段缺失（crud 的 None→0 兜底）
- type/日期过滤同时作用于列表与合计（crud 复用同一 query 链）

纪律（测试规范 #171 同口径）：每条用例的数据由它自己或本类 fixture 造，
不依赖上一条用例留下的数据。单条跑与整文件跑必须同结果。
"""
from decimal import Decimal

import pytest

from helpers import make_headers

HEADERS = make_headers("user")

# 本文件的唯一种子口径：8000 收入 - 1500 支出 = 6500
INCOME_SEED = {"type": "income", "category": "工资", "amount": 8000.00,
               "description": "本月工资", "date": "2026-06-25"}
EXPENSE_SEED = {"type": "expense", "category": "餐饮", "amount": 1500.00,
                "description": "餐饮支出", "date": "2026-06-20"}


def _post_personal(client, payload):
    resp = client.post("/api/personal", json=payload, headers=HEADERS)
    assert resp.status_code in (200, 201), f"创建个人流水失败: {resp.text}"
    return resp.json()


@pytest.fixture(scope="class", autouse=True)
def _seed_personal(client):
    """本类共用的两笔种子流水（在 class 级建库之后、每条用例之前只造一次）。

    conftest 的 _reset_db 也是 class 级 autouse；conftest 定义先于本模块，
    因此建库在前、造数在后。若哪天顺序变了，本 fixture 会因表不存在而红，
    不会静默降级成空库假绿。
    """
    _post_personal(client, INCOME_SEED)
    _post_personal(client, EXPENSE_SEED)
    yield


class TestPersonalListSums:
    """合计字段与过滤的一致性。"""

    def test_sums_match_seeded_amounts(self, client):
        """种子 8000 收入 + 1500 支出 → 三项合计必须是精确值与精确差值。"""
        body = client.get("/api/personal", headers=HEADERS).json()

        assert Decimal(str(body["sum_income"])) == Decimal("8000.00")
        assert Decimal(str(body["sum_expense"])) == Decimal("1500.00")
        assert Decimal(str(body["sum_balance"])) == Decimal("6500.00")
        assert body["total"] == 2

    def test_balance_identity_holds_under_type_filter(self, client):
        """sum_balance 恒等于 sum_income - sum_expense（router 减法契约）。"""
        for f in ("income", "expense"):
            body = client.get(
                "/api/personal", params={"type": f}, headers=HEADERS
            ).json()
            balance = Decimal(str(body["sum_balance"]))
            expected = Decimal(str(body["sum_income"])) - Decimal(str(body["sum_expense"]))
            assert balance == expected, f"type={f}: sum_balance={balance} != {expected}"

    def test_type_filter_excludes_other_side(self, client):
        """type 过滤生效：只看收入时不该出现支出合计，条数也只剩 1。"""
        only_income = client.get(
            "/api/personal", params={"type": "income"}, headers=HEADERS
        ).json()
        assert only_income["total"] == 1
        assert Decimal(str(only_income["sum_income"])) == Decimal("8000.00")
        assert Decimal(str(only_income["sum_expense"])) == Decimal("0.00")

    def test_date_filter_applies_to_sums(self, client):
        """日期区间过滤同时作用于合计（crud 复用同一 query，不是列表另算）。"""
        body = client.get(
            "/api/personal",
            params={"start_date": "2026-06-21", "end_date": "2026-06-30"},
            headers=HEADERS,
        ).json()
        assert body["total"] == 1
        assert Decimal(str(body["sum_income"])) == Decimal("8000.00")
        assert Decimal(str(body["sum_expense"])) == Decimal("0.00")
        assert Decimal(str(body["sum_balance"])) == Decimal("8000.00")


class TestPersonalSumsEmptyResult:
    """空结果集的合计形态（无种子依赖，单跑即绿）。"""

    def test_empty_range_sums_are_zero(self, client):
        """区间内无数据时合计为 0，不是 None、也不是字段缺失。"""
        body = client.get(
            "/api/personal",
            params={"start_date": "2020-01-01", "end_date": "2020-01-31"},
            headers=HEADERS,
        ).json()
        assert body["total"] == 0
        for key in ("sum_income", "sum_expense", "sum_balance"):
            assert Decimal(str(body[key])) == Decimal("0"), f"{key} 应为 0，实际 {body[key]!r}"
