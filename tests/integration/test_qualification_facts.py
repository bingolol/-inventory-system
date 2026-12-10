"""T2 期间资格数据层——按所属期取小微资格资料（P0-2 数据层）

口径：resolver 按 ref_date 选口径（12 月→annual，其余月份→所在季度预缴），
只取同口径同所属期的事实行；缺失/冲突一律 pending_review，缺值返回 None
不是 0，不用 Account 当前值或另一口径的值顶替（G-40）。

fixture 数值用 bigboss 已认可的核实依据原表数值：
- 2025 年度表（annual/2025）：从业 1 人、资产 0.18 万元（=1800.00 元）、非限制禁止行业、小微勾选"是"
- 2026 Q1/Q2 预缴表（prepayment/2026 Q1、Q2）：从业 1 人、小微勾选"是"
- 2025 Q4 表（prepayment/2025 Q4）：从业 2 人、资产 3.00 万元（=30000.00 元）——与年度表数值冲突但口径不同，两行都保留
"""
from datetime import date
from decimal import Decimal

import models_finance
import pytest
from helpers import make_headers, field

from enums import QualificationStatus
from policy.qualification import (
    QUALIFICATION_STATUS_DISQUALIFIED,
    QUALIFICATION_STATUS_PENDING_REVIEW,
    QUALIFICATION_STATUS_QUALIFIED,
    decide_qualification,
    resolve_caliber_for_date,
)

HEADERS = make_headers("user")
ACCOUNT_ID = 1
FACTS_URL = f"/api/accounts/{ACCOUNT_ID}/qualification-facts"
RESOLVE_URL = f"/api/accounts/{ACCOUNT_ID}/qualification"


@pytest.fixture(autouse=True)
def _clean_qualification_facts(db):
    """每条用例先清资格事实表：类级库在类内共享，避免用例间同键污染。"""
    db.query(models_finance.EntityQualificationFact).delete(synchronize_session="fetch")
    db.commit()
    yield


def _post_fact(client, **payload):
    return client.post(FACTS_URL, json=payload, headers=HEADERS)


def _annual_2025(**overrides):
    payload = {
        "caliber": "annual", "year": 2025,
        "employee_count": 1,
        "asset_input_value": "0.18", "asset_input_unit": "万元",
        "industry_restricted": False, "industry_source": "A000000 第3页",
        "small_micro_declared": True,
        "source_file": "2025年度企业所得税年度申报表", "source_location": "A000000 第3页",
        "verify_status": "qualified",
    }
    payload.update(overrides)
    return payload


def _prep_2025_q4(**overrides):
    payload = {
        "caliber": "prepayment", "year": 2025, "quarter": 4,
        "employee_count": 2,
        "asset_input_value": "3.00", "asset_input_unit": "万元",
        "source_file": "2025年四季度预缴申报表", "source_location": "A200000 第1页",
        "verify_status": "qualified",
    }
    payload.update(overrides)
    return payload


def _prep_2026_q(quarter, **overrides):
    payload = {
        "caliber": "prepayment", "year": 2026, "quarter": quarter,
        "employee_count": 1,
        "small_micro_declared": True,
        "source_file": f"2026年一季度预缴申报表(Q{quarter})", "source_location": "A200000 第1页",
        "verify_status": "qualified",
    }
    payload.update(overrides)
    return payload


def _seed_standard_facts(client, db):
    """bigboss 已认可的原表数值四行（清表由模块级 autouse 夹具负责）。"""
    for payload in (_annual_2025(), _prep_2025_q4(),
                    _prep_2026_q(1), _prep_2026_q(2)):
        resp = _post_fact(client, **payload)
        assert resp.status_code == 200, resp.text


def _resolve(client, ref_date):
    resp = client.get(RESOLVE_URL, params={"ref_date": ref_date}, headers=HEADERS)
    assert resp.status_code == 200, resp.text
    return resp.json()


class TestCaliberSelection:
    """口径选择：12 月→annual；其余月份→对应季度预缴。

    7 个日期覆盖四条季界与两类口径，每行独立变红。
    """

    @pytest.mark.parametrize("value, expected", [
        pytest.param(date(2025, 12, 31), ("annual", None), id="12-31-年度"),
        pytest.param(date(2025, 12, 1), ("annual", None), id="12-01-年度起"),
        pytest.param(date(2025, 11, 30), ("prepayment", 4), id="11-30-Q4"),
        pytest.param(date(2025, 9, 1), ("prepayment", 3), id="09-01-Q3起"),
        pytest.param(date(2025, 6, 30), ("prepayment", 2), id="06-30-Q2末"),
        pytest.param(date(2025, 3, 10), ("prepayment", 1), id="03-10-Q1"),
        pytest.param(date(2025, 1, 1), ("prepayment", 1), id="01-01-Q1起"),
    ])
    def test_caliber_selection(self, value, expected):
        assert resolve_caliber_for_date(value) == expected


class TestPeriodIsolation:
    """2025 与 2026 事实互不污染（回归#4）；同年度两口径并存各自成立。"""

    def test_2026_q1_reads_only_2026_rows(self, client, db):
        _seed_standard_facts(client, db)
        data = _resolve(client, "2026-03-15")
        # 2026 Q1 有行：人数取 2026 行的 1，不被 2025 年度行（1/1800）或 Q4 行（2）污染
        assert data["employee_count"] == 1
        assert data["caliber"] == "prepayment"
        assert data["sources"] and data["sources"][0]["year"] == 2026
        assert data["sources"][0]["quarter"] == 1

    def test_2025_q2_has_no_row_and_does_not_borrow_2026_or_annual(self, client, db):
        _seed_standard_facts(client, db)
        db.expire_all()
        data = _resolve(client, "2025-06-15")
        # 2025 Q2 预缴无行：待核；人数/资产 None（不拿 2026 行、也不拿 2025 年度行顶数）
        assert data["status"] == QUALIFICATION_STATUS_PENDING_REVIEW
        assert data["employee_count"] is None
        assert data["total_assets"] is None
        assert data["sources"] == []
        # 另一口径（2025 年度）有行 → 冲突说明里点名「口径不符不跨用」
        assert any("口径不符不跨用" in note for note in data["conflict_notes"])
        assert any("2025年度" in note for note in data["conflict_notes"])

    def test_q4_prepayment_and_annual_coexist(self, client, db):
        _seed_standard_facts(client, db)
        # Q4 预缴期取 Q4 行（2 人/30000 元）
        q4 = _resolve(client, "2025-11-15")
        assert q4["caliber"] == "prepayment"
        assert q4["employee_count"] == 2
        assert Decimal(str(q4["total_assets"])) == Decimal("30000.00")
        assert q4["sources"][0]["fact_id"] > 0
        assert q4["sources"][0]["quarter"] == 4
        # 年度汇算口径取 annual 行（1 人/1800 元），数值齐 → QUALIFIED
        annual = _resolve(client, "2025-12-15")
        assert annual["caliber"] == "annual"
        assert annual["employee_count"] == 1
        assert Decimal(str(annual["total_assets"])) == Decimal("1800.00")
        assert annual["status"] == QUALIFICATION_STATUS_QUALIFIED
        assert annual["small_micro_declared"] is True
        assert annual["industry_restricted"] is False


class TestConflict:
    """同口径同季两行不同值 → PENDING_REVIEW，conflict_notes 含两行来源。"""

    def test_same_caliber_same_quarter_conflict(self):
        """同口径同季两行不同值 → PENDING_REVIEW，conflict_notes 含两行来源与数值。

        该状态被 DB 部分唯一索引挡在库外（录入层明确报错，见
        TestFactCrudApi），只能由历史数据/直改库产生；决策分支用内存行
        直接驱动 decide_qualification 验证，不改库。
        """
        row_a = models_finance.EntityQualificationFact(
            id=11, account_id=ACCOUNT_ID, caliber="prepayment", year=2025, quarter=4,
            employee_count=2, total_assets_yuan=Decimal("30000.00"),
            source_file="2025年四季度预缴申报表", source_location="A200000 第1页",
            verify_status="qualified")
        row_b = models_finance.EntityQualificationFact(
            id=12, account_id=ACCOUNT_ID, caliber="prepayment", year=2025, quarter=4,
            employee_count=3, total_assets_yuan=Decimal("31000.00"),
            source_file="2025Q4 申报表（更正版）", source_location="A200000 第1页",
            verify_status="qualified")

        assessment = decide_qualification(date(2025, 11, 15), "prepayment",
                                          [row_a, row_b], other_rows=[])
        assert assessment.status == QUALIFICATION_STATUS_PENDING_REVIEW
        # 数值有歧义 → None，不任选一条
        assert assessment.employee_count is None
        assert assessment.total_assets is None
        # 两行来源与数值都保留
        notes = "\n".join(assessment.conflict_notes)
        assert "2025年四季度预缴申报表" in notes
        assert "2025Q4 申报表（更正版）" in notes
        assert "2" in notes and "3" in notes
        assert [s["fact_id"] for s in assessment.sources] == [11, 12]

    def test_same_caliber_same_quarter_identical_rows_qualify(self):
        """多行但数值一致（历史重复导入）→ 不算冲突，按同一事实集判定。"""
        common = dict(
            account_id=ACCOUNT_ID, caliber="annual", year=2025, quarter=None,
            employee_count=1, total_assets_yuan=Decimal("1800.00"),
            industry_restricted=False, small_micro_declared=True,
            verify_status="qualified")
        row_a = models_finance.EntityQualificationFact(
            id=21, source_file="年度表A", **common)
        row_b = models_finance.EntityQualificationFact(
            id=22, source_file="年度表B", **common)

        assessment = decide_qualification(date(2025, 12, 15), "annual",
                                          [row_a, row_b], other_rows=[])
        assert assessment.status == QUALIFICATION_STATUS_QUALIFIED
        assert assessment.employee_count == 1
        assert assessment.total_assets == Decimal("1800.00")
        assert assessment.conflict_notes == []
        assert len(assessment.sources) == 2

    def test_disqualified_wins_over_qualified_rows(self):
        """数值一致但一行 disqualified 一行 qualified → DISQUALIFIED
        （人核结论不推翻；数值冲突规则不触发，按票面规则顺序先判数值后判核实状态）。"""
        row_q = models_finance.EntityQualificationFact(
            id=31, account_id=ACCOUNT_ID, caliber="annual", year=2025, quarter=None,
            employee_count=1, total_assets_yuan=Decimal("1800.00"),
            industry_restricted=False, verify_status="qualified")
        row_d = models_finance.EntityQualificationFact(
            id=32, account_id=ACCOUNT_ID, caliber="annual", year=2025, quarter=None,
            employee_count=1, total_assets_yuan=Decimal("1800.00"),
            industry_restricted=False, verify_status="disqualified",
            verify_note="人工核实不符合")

        assessment = decide_qualification(date(2025, 12, 15), "annual",
                                          [row_q, row_d], other_rows=[])
        assert assessment.status == QUALIFICATION_STATUS_DISQUALIFIED
        assert assessment.reject_reason == "人工核实不符合"


class TestAssetUnitConversion:
    """万元→元显式换算；值与单位不成对 → 明确报错。"""

    def test_wan_yuan_converted_to_yuan_with_verbatim_text(self, client):
        resp = _post_fact(client, **_annual_2025())
        assert resp.status_code == 200, resp.text
        row = resp.json()
        assert Decimal(str(row["total_assets_yuan"])) == Decimal("1800.00")
        assert row["asset_input_text"] == "0.18万元"
        assert row["asset_input_unit"] == "万元"

    def test_yuan_unit_stays_yuan(self, client):
        resp = _post_fact(client, **_prep_2025_q4(
            asset_input_value="30000", asset_input_unit="元"))
        assert resp.status_code == 200, resp.text
        row = resp.json()
        assert Decimal(str(row["total_assets_yuan"])) == Decimal("30000.00")
        assert row["asset_input_text"] == "30000元"

    @pytest.mark.parametrize("value, unit, label", [
        pytest.param("3.00", None, "有值无单位", id="value_without_unit"),
        pytest.param(None, "万元", "有单位无值", id="unit_without_value"),
    ])
    def test_asset_value_unit_must_be_paired(self, client, value, unit, label):
        """资产值/单位必须成对：两个方向都拒（同一分支的两个方向）。"""
        resp = _post_fact(client, **_prep_2025_q4(asset_input_value=value,
                                                  asset_input_unit=unit))
        assert resp.status_code == 422, f"{label}: {resp.text}"
        body = resp.json()
        assert body["error"]["code"] == "QUALIFICATION_ASSET_INPUT_INVALID", label

    def test_illegal_unit_rejected(self, client):
        resp = _post_fact(client, **_prep_2025_q4(
            asset_input_value="3.00", asset_input_unit="亿"))
        assert resp.status_code == 422, resp.text
        assert resp.json()["error"]["code"] == "QUALIFICATION_ASSET_INPUT_INVALID"


class TestQualifiedButContradictory:
    """qualified 但数值与法定限矛盾 → 降级 PENDING_REVIEW（不推翻行本身）。"""

    @pytest.mark.parametrize("overrides, label, expect_limit_300, fact_field, fact_value", [
        pytest.param({"employee_count": 500}, "人数超限", True, "employee_count", 500,
                     id="employees-500"),
        pytest.param({"asset_input_value": "6000", "asset_input_unit": "万元"},
                     "资产超限", False, None, None, id="assets-6000万"),
        pytest.param({"industry_restricted": True}, "限制行业", False, None, None,
                     id="restricted-industry"),
    ])
    def test_qualified_with_contradictory_numbers_downgraded(
            self, client, overrides, label, expect_limit_300, fact_field, fact_value):
        """qualified 但数值与法定限矛盾 → 降级 PENDING_REVIEW（不推翻行本身）。

        三行分别对应生产端三个并列条件（人数 / 资产 / 行业），
        删任一行就丢一个分支的检测能力，所以三行必须都在表内。
        """
        resp = _post_fact(client, **_annual_2025(**overrides))
        assert resp.status_code == 200, f"{label}: {resp.text}"
        data = _resolve(client, "2025-12-15")
        assert data["status"] == QUALIFICATION_STATUS_PENDING_REVIEW, label
        notes = data["conflict_notes"]
        assert any("资格判定与数值矛盾" in note for note in notes), label
        # 人数那档要点名限值 300，并证明原值 500 未被改写；
        # 另两档不涉及限值文案与原值字段，用 parametrize 的空档表达
        assert any("300" in note for note in notes) is expect_limit_300, label
        assert (data.get(fact_field) if fact_field else None) == fact_value, label

    def test_missing_industry_keeps_pending_with_named_field(self, client):
        # Q4 行只有人数/资产：行业未核实 → 待核并列出字段名；数值照常返回
        resp = _post_fact(client, **_prep_2025_q4())
        assert resp.status_code == 200, resp.text
        data = _resolve(client, "2025-11-15")
        assert data["status"] == QUALIFICATION_STATUS_PENDING_REVIEW
        assert "行业限制判定" in data["missing_fields"]
        assert data["employee_count"] == 2
        assert Decimal(str(data["total_assets"])) == Decimal("30000.00")


class TestDisqualifiedVerdict:
    """disqualified → 原样 DISQUALIFIED + reject_reason（人核结论程序不推翻）。"""

    @pytest.mark.parametrize("verify_note", [
        pytest.param("人工核实：从事限制行业", id="人工核实"),
        pytest.param("用户确认不符合", id="用户确认"),
    ])
    def test_disqualified_row_returned_as_is(self, client, verify_note):
        """disqualified → 原样 DISQUALIFIED + reject_reason（人核结论程序不推翻）。

        两档的 note 不同但都在法定数值限内：即使数值合格，
        人工判定为 disqualified 就必须保持，程序不得反推成 qualified。
        """
        resp = _post_fact(client, **_annual_2025(
            verify_status="disqualified",
            verify_note=verify_note))
        assert resp.status_code == 200, resp.text
        data = _resolve(client, "2025-12-15")
        assert data["status"] == QUALIFICATION_STATUS_DISQUALIFIED
        assert data["reject_reason"] == verify_note
        assert data["missing_fields"] == []


class TestMissingFacts:
    """无任何事实行 → PENDING_REVIEW，值为 None 不是 0，也不用 Account 当前值顶替。"""

    def test_no_rows_at_all(self, client, db):
        # 默认账本自带 employee_count=10/total_assets=1000000（Account 当前值），
        # resolver 不得拿它们顶数（G-40：缺就是 None）
        data = _resolve(client, "2025-12-15")
        assert data["status"] == QUALIFICATION_STATUS_PENDING_REVIEW
        assert data["employee_count"] is None
        assert data["total_assets"] is None
        assert data["industry_restricted"] is None
        assert data["small_micro_declared"] is None
        assert data["sources"] == []
        assert "从业人数" in data["missing_fields"]
        assert "资产总额" in data["missing_fields"]
        assert "行业限制判定" in data["missing_fields"]

    def test_future_year_no_rows(self, client, db):
        _seed_standard_facts(client, db)
        data = _resolve(client, "2027-03-15")
        assert data["status"] == QUALIFICATION_STATUS_PENDING_REVIEW
        assert data["employee_count"] is None
        assert data["caliber"] == "prepayment"


class TestFactCrudApi:
    """API CRUD + GET 共用入口形状；重复录入同唯一键 → 明确报错。"""

    def test_create_list_update_delete(self, client):
        resp = _post_fact(client, **_annual_2025())
        assert resp.status_code == 200, resp.text
        fact_id = resp.json()["id"]

        listed = client.get(FACTS_URL, headers=HEADERS)
        assert listed.status_code == 200, listed.text
        rows = listed.json()
        assert len(rows) == 1
        assert rows[0]["caliber"] == "annual"
        assert rows[0]["verify_status"] == "qualified"
        assert rows[0]["created_at"] and rows[0]["updated_at"]

        updated = client.put(f"{FACTS_URL}/{fact_id}", json=_annual_2025(
            employee_count=2, verify_note="人数按年末口径订正"), headers=HEADERS)
        assert updated.status_code == 200, updated.text
        assert updated.json()["employee_count"] == 2
        assert updated.json()["verify_note"] == "人数按年末口径订正"

        deleted = client.delete(f"{FACTS_URL}/{fact_id}", headers=HEADERS)
        assert deleted.status_code == 200, deleted.text
        assert deleted.json()["deleted_fact_id"] == fact_id

        listed = client.get(FACTS_URL, headers=HEADERS)
        assert listed.json() == []

    @pytest.mark.parametrize("caliber, make_payload, label", [
        pytest.param("quarter", _prep_2025_q4, "Q4 重复", id="quarter"),
        pytest.param("annual", _annual_2025, "年度重复", id="annual"),
    ])
    def test_duplicate_fact_rejected(self, client, caliber, make_payload, label):
        """同口径同年度同季度只能有一条事实：重复录入 409 并点名已存在行。

        年度档走 `quarter IS NULL` 的过滤分支，与季度档不同分支；
        两档共用同一条 message 断言（`_duplicate_detail` 对两种口径同文案）。
        """
        assert _post_fact(client, **make_payload()).status_code == 200
        resp = _post_fact(client, **make_payload())
        assert resp.status_code == 409, f"{label}: {resp.text}"
        body = resp.json()
        assert body["error"]["code"] == "QUALIFICATION_FACT_DUPLICATE", label
        # 报错点名已存在行，不静默覆盖
        assert "已存在行" in body["error"]["message"], label

    def test_annual_db_index_rejects_null_quarter_duplicate(self, client, db):
        """SQLite 对 NULL 不去重——annual 重复靠部分唯一索引兜底（服务层已拦，
        这里验证绕过服务层直插也撞 DB 索引）。"""
        assert _post_fact(client, **_annual_2025()).status_code == 200
        db.expire_all()
        from sqlalchemy.exc import IntegrityError
        with pytest.raises(IntegrityError):
            db.add(models_finance.EntityQualificationFact(
                account_id=ACCOUNT_ID, caliber="annual", year=2025, quarter=None,
                employee_count=5, verify_status="pending_review"))
            db.commit()
        db.rollback()

    @pytest.mark.parametrize("payload, label", [
        pytest.param({**_prep_2025_q4(), "quarter": None},
                     "预缴口径必须给季度", id="prepayment_without_quarter"),
        pytest.param({**_annual_2025(), "quarter": 2},
                     "年度口径不得带季度", id="annual_with_quarter"),
    ])
    def test_quarter_must_match_caliber(self, client, payload, label):
        """口径与季度必须一致：预缴要季度、年度禁季度，两个方向都拒。"""
        resp = _post_fact(client, **payload)
        assert resp.status_code == 422, f"{label}: {resp.text}"
        assert resp.json()["error"]["code"] == "QUALIFICATION_FACT_INPUT_INVALID", label

    def test_update_onto_existing_key_rejected(self, client):
        first = _post_fact(client, **_prep_2026_q(1))
        second = _post_fact(client, **_prep_2026_q(2))
        assert first.status_code == 200 and second.status_code == 200
        # 把 Q2 行改到 Q1 → 撞 Q1 的键
        resp = client.put(f"{FACTS_URL}/{second.json()['id']}",
                          json=_prep_2026_q(1), headers=HEADERS)
        assert resp.status_code == 409, resp.text
        assert resp.json()["error"]["code"] == "QUALIFICATION_FACT_DUPLICATE"

    def test_delete_missing_fact_404(self, client):
        resp = client.delete(f"{FACTS_URL}/99999", headers=HEADERS)
        assert resp.status_code == 404, resp.text
        assert resp.json()["error"]["code"] == "QUALIFICATION_FACT_NOT_FOUND"

    def test_resolve_endpoint_shape_is_shared_entry(self, client, db):
        """共用取数入口形状：resolver 结果字段一个不少，供前端与助手直接消费。"""
        _seed_standard_facts(client, db)
        data = _resolve(client, "2025-12-15")
        assert set(data.keys()) == {
            "status", "ref_date", "caliber", "employee_count", "total_assets",
            "industry_restricted", "small_micro_declared", "reject_reason",
            "missing_fields", "conflict_notes", "sources",
        }
        assert data["ref_date"] == "2025-12-15"
        source = data["sources"][0]
        assert set(source.keys()) == {
            "fact_id", "caliber", "year", "quarter",
            "source_file", "source_location", "verify_status",
        }

    def test_resolve_requires_ref_date(self, client):
        resp = client.get(RESOLVE_URL, headers=HEADERS)
        assert resp.status_code == 422, resp.text


class TestStatusValuesFromEnums:
    """三态取值唯一出处 enums（G-33），resolver 常量与枚举同源。"""

    def test_constants_match_enum(self):
        assert QUALIFICATION_STATUS_QUALIFIED == "qualified"
        assert QUALIFICATION_STATUS_DISQUALIFIED == "disqualified"
        assert QUALIFICATION_STATUS_PENDING_REVIEW == "pending_review"
        assert QualificationStatus.PENDING_REVIEW == "pending_review"

    def test_pending_row_status_propagates(self, client):
        """verify_status=pending_review 的行 → 待核（不把未核实当不符合）。"""
        resp = _post_fact(client, **_annual_2025(verify_status="pending_review"))
        assert resp.status_code == 200, resp.text
        data = _resolve(client, "2025-12-15")
        assert data["status"] == QUALIFICATION_STATUS_PENDING_REVIEW
        assert data["employee_count"] == 1
        assert Decimal(str(data["total_assets"])) == Decimal("1800.00")
