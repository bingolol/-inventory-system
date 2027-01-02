"""Real frontend named calls; do not mistake shared decoder delegation for no reads."""
import json

from tests.unit.test_api_response_keys import KNOWN_UNRESOLVED_CALLS, REPO_ROOT, _frontend_calls, _source_read_keys


def test_report_trace_named_reader_mutations_are_detectable():
    rel = "frontend/src/components/ReportTraceDrawer.vue"
    raw = (REPO_ROOT / rel).read_text(encoding="utf-8")
    evidence = json.loads((REPO_ROOT / "frontend/tests/unit/fixtures/reportTraceNamedWire.json").read_text())
    calls, unresolved = _frontend_calls()
    for method_name, endpoint, actual in (
        ("getReportTrace", "/api/report-trace", evidence["live"]),
        ("getReportVersionTrace", "/api/report-versions/{}/trace", evidence["saved"]),
    ):
        site = f"{rel}#load#{method_name}"
        call, = [row for row in calls if row[5] == site]
        assert call[3:5] == ("GET", endpoint)
        assert f"{site} -> GET {endpoint}" in unresolved
        assert f"{site} -> GET {endpoint}" in KNOWN_UNRESOLVED_CALLS
        keys = _source_read_keys(raw, call[1], method_name, True)
        assert {"line.code", "line.row", "statement", "column", "version_id", "anchor_key",
                "<未解析响应传递>"} <= keys
        target = "readTraceFacts(result,values)"
        assert raw.count(target) == 1
        wrong = _source_read_keys(raw.replace(target, "readTraceFacts(result.qa_missing_trace_fact,values)"),
                                  call[1], method_name, True)
        assert "qa_missing_trace_fact" in wrong
        assert "qa_missing_trace_fact" not in actual
        assert {"line", "statement", "column", "version_id", "anchor_key"} <= set(actual)
