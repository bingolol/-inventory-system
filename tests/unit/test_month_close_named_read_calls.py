"""Exact stable month-close sites, using the existing real AST parser."""
from tests.unit.test_api_response_keys import (
    REPO_ROOT,
    _frontend_calls,
    _source_read_keys,
)

PREVIEW = "frontend/src/components/MonthClosePreview.vue#load#monthClosePreview"
EXECUTION = "frontend/src/utils/monthClose.js#submitMonthClose#monthClose"


def test_named_month_close_read_and_single_execution_calls():
    calls, unresolved = _frontend_calls()
    actual_preview, = [call for call in calls if call[5] == PREVIEW]
    assert actual_preview[3:5] == ("GET", "/api/finance/month-close/preview")
    actual_execution, = [call for call in calls if call[0] == "frontend/src/utils/monthClose.js" and
                         call[2] == "monthClose"]
    assert actual_execution[5] == EXECUTION
    assert actual_execution[3:5] == ("POST", "/api/finance/month-close")
    assert f"{PREVIEW} -> GET /api/finance/month-close/preview" in unresolved
    assert f"{EXECUTION} -> POST /api/finance/month-close" in unresolved
    for (rel, line, func, _, _, _), token, mutant, expected in (
        (actual_preview, "preview.value=decodePreview(data,period,scope.api._boundAccountId)",
         "preview.value=decodePreview(data.qa_missing_close_preview,period,scope.api._boundAccountId)", "qa_missing_close_preview"),
        (actual_execution, "return decodeCloseReceipt(result,period,options)",
         "return decodeCloseReceipt(result.qa_missing_close_receipt,period,options)", "qa_missing_close_receipt"),
    ):
        source = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert source.count(token) == 1
        assert expected in _source_read_keys(source.replace(token, mutant, 1), line, func, rel.endswith(".vue"))
