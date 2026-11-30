"""Frontend static serving with SPA history fallback.

API and upload paths keep their JSON/static 404 behavior; unknown client routes
return index.html so a refresh on /report-filling or /expense-outlay works.
"""
from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

NO_CACHE_HEADERS = {
    'Cache-Control': 'no-cache, no-store, must-revalidate',
    'Pragma': 'no-cache',
    'Expires': '0',
}
RESERVED_PREFIXES = ('api/', 'uploads/')
RESERVED_PATHS = {'api', 'uploads', 'health', 'healthz'}


class NoCacheStaticFiles(StaticFiles):
    async def get_response(self, path: str, scope):
        response = await super().get_response(path, scope)
        if path == '' or path.endswith('.html') or 'text/html' in response.headers.get('content-type', ''):
            response.headers.update(NO_CACHE_HEADERS)
        return response


def mount_frontend(app: FastAPI, dist_dir: str | Path) -> None:
    dist = Path(dist_dir)
    if not dist.is_dir():
        return
    assets = dist / 'assets'
    if assets.is_dir():
        app.mount('/assets', NoCacheStaticFiles(directory=str(assets)), name='assets')
    index = dist / 'index.html'
    if not index.is_file():
        return
    dist_root = dist.resolve()

    @app.get('/{full_path:path}', include_in_schema=False)
    async def spa_fallback(full_path: str):
        normalized = full_path.strip('/')
        if normalized in RESERVED_PATHS or any(
                normalized.startswith(prefix) for prefix in RESERVED_PREFIXES):
            return JSONResponse(status_code=404, content={'detail': 'Not Found'})
        if normalized:
            candidate = (dist / normalized).resolve()
            try:
                candidate.relative_to(dist_root)
            except ValueError:
                candidate = None
            if candidate is not None and candidate.is_file():
                return FileResponse(candidate)
        if normalized and Path(normalized).suffix:
            return JSONResponse(status_code=404, content={'detail': 'Not Found'})
        return FileResponse(index, headers=NO_CACHE_HEADERS)
