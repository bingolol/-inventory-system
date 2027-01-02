"""Dashboard's scoped todo read: bind the real route, owner and consumed keys."""
import ast
import inspect
import textwrap

from services.business_todos import list_business_todos
from tests.unit.test_api_response_keys import (
    REPO_ROOT, KNOWN_UNRESOLVED_CALLS, _actual_reads, _api_functions_from_source,
    _frontend_calls, _handler_fields, _read_key_mismatch, _route_endpoints,
)


def test_dashboard_todo_read_is_the_scoped_business_owner():
    site = 'frontend/src/components/DashboardTodo.vue#load#getBusinessTodos'
    endpoint = ('GET', '/api/business-todos')
    calls, unresolved = _frontend_calls()
    call, = [row for row in calls if row[5] == site]
    assert call[3:5] == endpoint
    identity = f'{site} -> {endpoint[0]} {endpoint[1]}'
    assert identity in unresolved and identity in KNOWN_UNRESOLVED_CALLS
    route = _route_endpoints()[endpoint]
    tree = ast.parse(textwrap.dedent(inspect.getsource(route)))
    result, = [n.value for n in ast.walk(tree) if isinstance(n, ast.Return)]
    assert isinstance(result, ast.Call) and ast.unparse(result.func) == 'list_business_todos'
    fields, _, unknown, non_json = _handler_fields(list_business_todos)
    assert not unknown and not non_json
    assert fields == {'account_id', 'as_of', 'items', 'active_count', 'note'}
    for key in ('account_id', 'as_of', 'items', 'active_count'):
        assert _read_key_mismatch({endpoint: fields}, {}, endpoint, key) is None
        assert _read_key_mismatch({endpoint: fields - {key}}, {}, endpoint, key) == key
    reads = _actual_reads(site)
    assert {'account_id', 'as_of', 'items', 'active_count', 'items.status'} <= reads
    source = (REPO_ROOT / call[0]).read_text(encoding='utf-8')
    assert 'getBusinessTodos(requested,scope.api)' in source
    assert 'result?.account_id!==Number(scope.api._boundAccountId)' in source
    api_source = (REPO_ROOT / 'frontend/src/api/businessTodos.js').read_text(encoding='utf-8')
    assert _api_functions_from_source(api_source)['getBusinessTodos'] == endpoint
    assert _api_functions_from_source(api_source.replace("'/business-todos'", "'/wrong-todos'", 1))['getBusinessTodos'] != endpoint
