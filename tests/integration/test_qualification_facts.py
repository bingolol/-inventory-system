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
from helpers import make_headers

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
    """口径选择：12 月→annual；11 月→Q4 预缴；3 月→Q1 预缴。"""

    def test_december_is_annual(self):
        assert resolve_caliber_for_date(date(2025, 12, 31)) == ("annual", None)

    def test_november_is_q4_prepayment(self):
        assert resolve_caliber_for_date(date(2025, 11, 30)) == ("prepayment", 4)

    def test_march_is_q1_prepayment(self):
        assert resolve_caliber_for_date(date(2025, 3, 10)) == ("prepayment", 1)

    def test_quarter_boundaries(self):
        assert resolve_caliber_for_date(date(2025, 1, 1)) == ("prepayment", 1)
        assert resolve_caliber_for_date(date(2025, 6, 30)) == ("prepayment", 2)
        assert resolve_caliber_for_date(date(2025, 9, 1)) == ("prepayment", 3)
        assert resolve_caliber_for_date(date(2025, 12, 1)) == ("annual", None)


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

    def test_value_without_unit_rejected(self, client):
        resp = _post_fact(client, **_prep_2025_q4(asset_input_value="3.00", asset_input_unit=None))
        assert resp.status_code == 422, resp.text
        body = resp.json()
        assert body["error"]["code"] == "QUALIFICATION_ASSET_INPUT_INVALID"

    def test_unit_without_value_rejected(self, client):
        resp = _post_fact(client, **_prep_2025_q4(asset_input_value=None, asset_input_unit="万元"))
        assert resp.status_code == 422, resp.text
        assert resp.json()["error"]["code"] == "QUALIFICATION_ASSET_INPUT_INVALID"

    def test_illegal_unit_rejected(self, client):
        resp = _post_fact(client, **_prep_2025_q4(
            asset_input_value="3.00", asset_input_unit="亿"))
        assert resp.status_code == 422, resp.text
        assert resp.json()["error"]["code"] == "QUALIFICATION_ASSET_INPUT_INVALID"


class TestQualifiedButContradictory:
    """qualified 但数值与法定限矛盾 → 降级 PENDING_REVIEW（不推翻行本身）。"""

    def test_qualified_with_500_employees_downgraded(self, client):
        resp = _post_fact(client, **_annual_2025(employee_count=500))
        assert resp.status_code == 200, resp.text
        data = _resolve(client, "2025-12-15")
        assert data["status"] == QUALIFICATION_STATUS_PENDING_REVIEW
        assert any("资格判定与数值矛盾" in note for note in data["conflict_notes"])
        assert any("300" in note for note in data["conflict_notes"])
        # 数值原样返回（500 人是事实），不是 None 也不是被改成 300
        assert data["employee_count"] == 500

    def test_qualified_with_over_50m_assets_downgraded(self, client):
        resp = _post_fact(client, **_annual_2025(
            asset_input_value="6000", asset_input_unit="万元"))
        assert resp.status_code == 200, resp.text
        data = _resolve(client, "2025-12-15")
        assert data["status"] == QUALIFICATION_STATUS_PENDING_REVIEW
        assert any("资格判定与数值矛盾" in note for note in data["conflict_notes"])

    def test_qualified_with_restricted_industry_downgraded(self, client):
        resp = _post_fact(client, **_annual_2025(industry_restricted=True))
        assert resp.status_code == 200, resp.text
        data = _resolve(client, "2025-12-15")
        assert data["status"] == QUALIFICATION_STATUS_PENDING_REVIEW
        assert any("资格判定与数值矛盾" in note for note in data["conflict_notes"])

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

    def test_disqualified_row_returned_as_is(self, client):
        resp = _post_fact(client, **_annual_2025(
            verify_status="disqualified",
            verify_note="人工核实：从事限制行业"))
        assert resp.status_code == 200, resp.text
        data = _resolve(client, "2025-12-15")
        assert data["status"] == QUALIFICATION_STATUS_DISQUALIFIED
        assert data["reject_reason"] == "人工核实：从事限制行业"
        assert data["missing_fields"] == []

    def test_disqualified_survives_within_legal_values(self, client):
        # 数值都在法定限内也保持 disqualified：人不推翻
        resp = _post_fact(client, **_annual_2025(
            verify_status="disqualified", verify_note="用户确认不符合"))
        assert resp.status_code == 200, resp.text
        data = _resolve(client, "2025-12-15")
        assert data["status"] == QUALIFICATION_STATUS_DISQUALIFIED
        assert data["reject_reason"] == "用户确认不符合"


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

    def test_duplicate_quarter_fact_rejected(self, client):
        assert _post_fact(client, **_prep_2025_q4()).status_code == 200
        resp = _post_fact(client, **_prep_2025_q4(employee_count=9,
                                                  source_file="另一份来源"))
        assert resp.status_code == 409, resp.text
        body = resp.json()
        assert body["error"]["code"] == "QUALIFICATION_FACT_DUPLICATE"
        # 报错点名已存在行，不静默覆盖
        assert "已存在行" in body["error"]["message"]

    def test_duplicate_annual_fact_rejected(self, client):
        assert _post_fact(client, **_annual_2025()).status_code == 200
        resp = _post_fact(client, **_annual_2025())
        assert resp.status_code == 409, resp.text
        assert resp.json()["error"]["code"] == "QUALIFICATION_FACT_DUPLICATE"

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

    def test_quarter_required_for_prepayment(self, client):
        resp = _post_fact(client, **{**_prep_2025_q4(), "quarter": None})
        assert resp.status_code == 422, resp.text
        assert resp.json()["error"]["code"] == "QUALIFICATION_FACT_INPUT_INVALID"

    def test_quarter_forbidden_for_annual(self, client):
        resp = _post_fact(client, **{**_annual_2025(), "quarter": 2})
        assert resp.status_code == 422, resp.text
        assert resp.json()["error"]["code"] == "QUALIFICATION_FACT_INPUT_INVALID"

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
