"""The three project reads share a scope but not a response shape."""
import ast
import inspect
import textwrap

from routers.projects import list_project_cost_entries, list_project_transfers
from schemas.project import CollectableAdvancesOut
from tests.unit.test_api_response_keys import (
    KNOWN_UNRESOLVED_CALLS, REPO_ROOT, _api_functions_from_source, _frontend_calls,
)


def test_project_named_reads_keep_distinct_routes_and_real_owner_fields():
    calls, unresolved = _frontend_calls()
    api = (REPO_ROOT / 'frontend/src/api/projects.js').read_text(encoding='utf-8')
    endpoints = _api_functions_from_source(api)
    for scope, name, path in (
        ('loadCollectableAdvances', 'getCollectableAdvances', '/api/projects/collectable-advances'),
        ('request', 'getProjectCostEntries', '/api/projects/{}/cost-entries'),
        ('request', 'getProjectTransfers', '/api/projects/{}/transfers'),
    ):
        site = f'frontend/src/views/ProjectCost.vue#{scope}#{name}'
        row, = [x for x in calls if x[5] == site]
        assert row[3:5] == ('GET', path) == endpoints[name]
        identity = f'{site} -> GET {path}'
        assert identity in unresolved and identity in KNOWN_UNRESOLVED_CALLS
    assert {'total', 'items', 'ledger_state', 'note'} == set(CollectableAdvancesOut.model_fields)
    for owner, fields in ((list_project_cost_entries, {'project_id', 'total', 'items', 'totals'}),
                          (list_project_transfers, {'project_id', 'total', 'items', 'balance'})):
        tree = ast.parse(textwrap.dedent(inspect.getsource(owner)))
        result, = [n.value for n in ast.walk(tree) if isinstance(n, ast.Return)]
        assert isinstance(result, ast.Dict)
        assert fields <= {k.value for k in result.keys if isinstance(k, ast.Constant)}
