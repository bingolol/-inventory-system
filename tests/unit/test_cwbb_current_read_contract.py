"""Named current-report reads: prove the dynamic owner and the typed preview."""
import ast
import inspect
import textwrap

from crud.finance.cwbb_xqykjzz import generate_cwbb_xqykjzz
from tests.unit.test_api_response_keys import (
    KNOWN_UNRESOLVED_CALLS, REPO_ROOT, _api_functions_from_source,
    _frontend_calls, _route_endpoints,
)


def test_current_cwbb_read_and_preview_are_bound_to_the_report_owner():
    cases = (
        ('loadData', 'getCWBBXQYKJZZ', 'GET', '/api/financial-reports/cwbb-xqykjzz', 'finance'),
        ('previewTemplate', 'previewCWBBTemplate', 'POST', '/api/export/cwbb-xqykjzz/preview', 'export'),
    )
    calls, unresolved = _frontend_calls()
    for scope, name, method, path, module in cases:
        site = f'frontend/src/components/CWBBXQYKJZZ.vue#{scope}#{name}'
        actual, = [row for row in calls if row[5] == site]
        assert actual[3:5] == (method, path)
        identity = f'{site} -> {method} {path}'
        assert identity in unresolved and identity in KNOWN_UNRESOLVED_CALLS
        api = (REPO_ROOT / f'frontend/src/api/{module}.js').read_text(encoding='utf-8')
        assert _api_functions_from_source(api)[name] == (method, path)
        assert _route_endpoints()[(method, path)].__name__ in ('get_cwbb_xqykjzz', 'preview_selected_template')
    # The actual report is a dynamic dict. Check the literal owner fields, not
    # an invented model or a different report endpoint. Row math is independently
    # covered by the report, reconciliation and template integration tests.
    tree = ast.parse(textwrap.dedent(inspect.getsource(generate_cwbb_xqykjzz)))
    report, = [node.value for node in ast.walk(tree) if isinstance(node, ast.Assign)
               and any(isinstance(t, ast.Name) and t.id == 'report' for t in node.targets)
               and isinstance(node.value, ast.Dict)]
    fields = {k.value for k in report.keys if isinstance(k, ast.Constant)}
    assert {'account_id', 'report_type', 'period_start', 'period_end', 'balance_sheet',
            'income_statement', 'cash_flow_statement', 'precheck'} <= fields
    source = (REPO_ROOT / 'frontend/src/components/CWBBXQYKJZZ.vue').read_text(encoding='utf-8')
    assert 'assertReportSelection(result,scope,type,date)' in source
    assert 'assertReportSelection(result?.report,scope,type,date)' in source
    assert 'report?.account_id!==Number(scope.api._boundAccountId)' in source
