"""账务日期口径：日期一律 YYYY-MM-DD，带时区的时刻先换成北京时间再取日期。

判据只取 `policy.business_date` 这一份实现：MCP 日期参数（`mcp_server.tools._parse_date`）、
收件草稿（`schemas.intake.IntakeDraftUpdate`）、申报日期（`schemas.finance.*Create`）与
报表警告决定时间（`schemas.report_contract.ReportWarningDecisionInput`）都走它，
不各写一套「截前 10 位」。

为什么要按北京时间：库里时间列都按北京时间存，UTC 傍晚 16:30 在北京已是次日，
按 UTC 日期截取会把票据记到前一天，跨月时还会把凭证记进错月份。
"""
from datetime import date, datetime, timedelta, timezone

import pytest

from errors import BusinessError, ErrorCode
from policy.business_date import as_business_date, as_local_datetime
from schemas.finance import SurchargeDeclarationCreate, VATDeclarationCreate
from schemas.intake import IntakeDraftUpdate
from schemas.report_contract import ReportWarningDecisionInput

BEIJING = timezone(timedelta(hours=8))


class Test带时区时刻按北京时间取日期:
    def test_UTC傍晚在北京已是次日(self):
        """2026-12-07T16:30:00Z = 北京 12-08 00:30，日期必须是 12-08。"""
        assert as_business_date("2026-12-07T16:30:00Z") == date(2026, 12, 8)

    def test_西五区傍晚在北京已是次日(self):
        """2026-12-07T20:00:00-05:00 = 北京 12-08 09:00。"""
        assert as_business_date("2026-12-07T20:00:00-05:00") == date(2026, 12, 8)

    def test_北京时间当天不位移(self):
        assert as_business_date("2026-12-07T23:30:00+08:00") == date(2026, 12, 7)

    def test_带时区的datetime对象同样换算(self):
        moment = datetime(2026, 12, 7, 16, 30, tzinfo=timezone.utc)
        assert as_business_date(moment) == date(2026, 12, 8)

    def test_不带时区的时间按北京时间理解(self):
        """不带时区不是 UTC：原样取日期，不做位移。"""
        assert as_business_date("2026-12-07T23:30:00") == date(2026, 12, 7)
        assert as_business_date(datetime(2026, 12, 7, 23, 30)) == date(2026, 12, 7)

    def test_纯日期照原样(self):
        assert as_business_date("2026-12-07") == date(2026, 12, 7)
        assert as_business_date(date(2026, 12, 7)) == date(2026, 12, 7)

    def test_首尾空白不影响解析(self):
        assert as_business_date(" 2026-12-07 ") == date(2026, 12, 7)


class Test非法日期明确拒绝:
    def test_只有前十位像日期必须拒绝(self):
        """截取前十位的旧写法会放过 "2026-12-07T" 这种残缺值。"""
        with pytest.raises(BusinessError) as caught:
            as_business_date("2026-12-07T")
        assert caught.value.code is ErrorCode.VALIDATION_ERROR

    def test_尾随乱码必须拒绝(self):
        with pytest.raises(BusinessError) as caught:
            as_business_date("2026-12-07abc")
        assert caught.value.code is ErrorCode.VALIDATION_ERROR

    def test_空串与None之外的非日期类型明确拒绝(self):
        with pytest.raises(BusinessError) as caught:
            as_business_date(20261207)
        assert caught.value.code is ErrorCode.VALIDATION_ERROR


class Test时间字段归一:
    def test_带时区时刻换成北京时间并去掉时区(self):
        """库里的时间列不带时区、按北京时间存；带时区原样落库会取错日期。"""
        got = as_local_datetime(datetime(2026, 12, 7, 16, 30, tzinfo=timezone.utc))
        assert got == datetime(2026, 12, 8, 0, 30)
        assert got.tzinfo is None

    def test_不带时区原样返回(self):
        moment = datetime(2026, 12, 7, 9, 0)
        assert as_local_datetime(moment) == moment

    def test_非时间值原样返回(self):
        assert as_local_datetime("2026-12-07") == "2026-12-07"


class Test输入模型用同一套口径:
    def test_收件草稿日期字段声明为日期不是时刻(self):
        """契约要让 AI 看出该给 YYYY-MM-DD；声明成 date-time 会被误读成必须带时刻。"""
        properties = IntakeDraftUpdate.model_json_schema()["properties"]
        for name in ("issue_date", "business_date"):
            formats = [branch.get("format") for branch in properties[name]["anyOf"]]
            assert "date" in formats, (name, properties[name])

    def test_收件草稿收到带时区时刻取北京日期(self):
        payload = IntakeDraftUpdate.model_validate(
            {"issue_date": "2026-12-07T16:30:00Z"})
        assert payload.issue_date == date(2026, 12, 8)

    def test_收件草稿只给日期也能解析(self):
        payload = IntakeDraftUpdate.model_validate({"business_date": "2026-12-07"})
        assert payload.business_date == date(2026, 12, 7)

    def test_申报日期带时区换算成北京时间(self):
        declared = VATDeclarationCreate(period="2026-07",
                                        declared_at="2026-12-07T16:30:00Z")
        assert declared.declared_at == datetime(2026, 12, 8, 0, 30)
        assert declared.declared_at.tzinfo is None

    def test_附加税申报日期同一口径(self):
        declared = SurchargeDeclarationCreate(
            period="2026-Q4",
            urban_construction_tax_l1="10.00",
            education_surcharge_l1="4.00",
            local_education_surcharge_l1="2.00",
            declared_at="2026-12-07T20:00:00-05:00",
        )
        assert declared.declared_at == datetime(2026, 12, 8, 9, 0)

    def test_报表警告决定时间同一口径(self):
        decided = ReportWarningDecisionInput(
            warning_id=1, expected_revision=0, expected_fingerprint="a" * 64,
            decision="verify", reason="数值待与税局页面核对",
            decided_at="2026-12-07T16:30:00Z")
        assert decided.decided_at == datetime(2026, 12, 8, 0, 30)

    def test_申报日期字段描述写明日期格式(self):
        """契约描述与实际一致：说 YYYY-MM-DD 就真的按日期收。"""
        for model, field in ((VATDeclarationCreate, "declared_at"),
                             (SurchargeDeclarationCreate, "declared_at")):
            description = model.model_json_schema()["properties"][field]["description"]
            assert "YYYY-MM-DD" in description, (model.__name__, description)


class TestMCP日期参数走同一口径:
    def test_带时区时刻取北京日期(self):
        from mcp_server.tools import _parse_date

        assert _parse_date("2026-12-07T16:30:00Z") == date(2026, 12, 8)
        assert _parse_date(datetime(2026, 12, 7, 16, 30, tzinfo=timezone.utc)) == date(2026, 12, 8)

    def test_纯日期照原样(self):
        from mcp_server.tools import _parse_date

        assert _parse_date("2026-12-07") == date(2026, 12, 7)
        assert _parse_date(date(2026, 12, 7)) == date(2026, 12, 7)

    def test_空值保持为空(self):
        from mcp_server.tools import _parse_date

        assert _parse_date(None) is None

    def test_解析不了仍报原来的错误消息(self):
        """错误消息保持「无法解析日期」，调用方与测试都靠它定位。"""
        from mcp_server.tools import _parse_date

        with pytest.raises(BusinessError) as caught:
            _parse_date("2026年12月7日")
        assert caught.value.code is ErrorCode.VALIDATION_ERROR
        assert "无法解析日期" in caught.value.message


class Test补票面契约描述:
    def test_日期参数要求YYYYMMDD且不再声称会被拒(self):
        """旧契约写「必须 RFC3339 带时区，只给 YYYY-MM-DD 会被拒」，与实测相反。"""
        import json

        from mcp_server import tools

        schema = next(item for item in tools.TOOL_TEMPLATES
                      if item["name"] == "update_invoice_intake")["inputSchema"]
        dumped = json.dumps(schema, ensure_ascii=False)
        assert "RFC3339" not in dumped
        for name in ("issue_date", "business_date"):
            description = schema["properties"][name]["description"]
            assert "YYYY-MM-DD" in description, (name, description)
            assert "2026-12-08" in description, (name, description)
