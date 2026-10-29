"""SPA 深链回退：非 API 路径返回 index.html，API 未知路径仍返回 JSON 404。"""
from fastapi import FastAPI
from fastapi.testclient import TestClient

from frontend_static import mount_frontend


def _dist(tmp_path):
    dist = tmp_path / 'dist'
    (dist / 'assets').mkdir(parents=True)
    (dist / 'index.html').write_text('<html><body>spa shell</body></html>', encoding='utf-8')
    (dist / 'assets' / 'app.js').write_text('console.log("app")', encoding='utf-8')
    return dist


def test_spa_client_routes_fall_back_to_index(tmp_path):
    app = FastAPI()

    @app.get('/api/ping')
    def ping():
        return {'ok': True}

    mount_frontend(app, _dist(tmp_path))
    client = TestClient(app)

    for path in ('/', '/expense-outlay', '/finance/receivable/aging', '/report-filling'):
        response = client.get(path)
        assert response.status_code == 200, path
        assert 'spa shell' in response.text, path
        assert response.headers['content-type'].startswith('text/html'), path

    asset = client.get('/assets/app.js')
    assert asset.status_code == 200
    assert asset.text == 'console.log("app")'


def test_spa_fallback_does_not_swallow_api_or_health_404(tmp_path):
    app = FastAPI()

    @app.get('/api/ping')
    def ping():
        return {'ok': True}

    mount_frontend(app, _dist(tmp_path))
    client = TestClient(app)

    assert client.get('/api/ping').json() == {'ok': True}

    unknown_api = client.get('/api/not-a-route')
    assert unknown_api.status_code == 404
    assert unknown_api.headers['content-type'].startswith('application/json')

    assert client.get('/health').status_code == 404
    missing_asset = client.get('/missing.png')
    assert missing_asset.status_code == 404
    assert missing_asset.headers['content-type'].startswith('application/json')
