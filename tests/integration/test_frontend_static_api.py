"""真实 app 挂载后的 SPA 深链回退：页面路由返回 index，API 未知路径仍 JSON 404。"""
import pytest


@pytest.mark.parametrize('path', [
    '/expense-outlay',
    '/finance/receivable/aging',
    '/report-filling',
])
def test_spa_deep_link_returns_index(client, path):
    response = client.get(path)
    assert response.status_code == 200, response.text
    assert response.headers['content-type'].startswith('text/html')
    assert 'id="app"' in response.text or '<div id="app"' in response.text


def test_unknown_api_route_stays_json_404(client):
    response = client.get('/api/not-a-route')
    assert response.status_code == 404
    assert response.headers['content-type'].startswith('application/json')
