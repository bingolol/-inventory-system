"""Pin the effective paths and metadata used by the test-only contract guards."""

from fastapi import APIRouter, FastAPI, routing
from pydantic import BaseModel

from test_support.fastapi_routes import iter_http_routes


def test_nested_router_prefixes_keep_each_mount_and_original_metadata():
    class Item(BaseModel):
        amount: int

    leaf = APIRouter(prefix="/leaf")

    @leaf.post("/{item_id}")
    def create_item(item_id: int, body: Item):
        return {"item_id": item_id, "amount": body.amount}

    parent = APIRouter(prefix="/parent")
    parent.include_router(leaf, prefix="/child")
    app = FastAPI()
    app.include_router(parent, prefix="/primary")
    app.include_router(parent, prefix="/secondary")

    found = {(method, path): route for path, methods, route in iter_http_routes(app)
             for method in methods if isinstance(route, routing.APIRoute)}
    expected = {
        ("POST", "/primary/parent/child/leaf/{item_id}"),
        ("POST", "/secondary/parent/child/leaf/{item_id}"),
    }
    assert found.keys() == expected
    assert set(app.openapi()["paths"]) == {path for _, path in expected}
    for route in found.values():
        assert route.endpoint is create_item
        assert route.body_field.field_info.annotation is Item


def test_legacy_flat_routes_keep_methods_and_skip_non_http_routes(monkeypatch):
    # An old FastAPI app.routes exposes APIRoute entries with prefixes already
    # applied, represented here by routes registered directly at their final path.
    monkeypatch.delattr(routing, "iter_route_contexts", raising=False)
    app = FastAPI(openapi_url=None)

    @app.get("/legacy/items/{item_id}")
    def get_item(item_id: int):
        return {"item_id": item_id}

    @app.delete("/legacy/items/{item_id}")
    def delete_item(item_id: int):
        return {"item_id": item_id}

    @app.websocket("/legacy/live")
    async def live(_websocket):
        return None

    found = {(method, path): route.endpoint for path, methods, route in iter_http_routes(app)
             for method in methods}
    assert found == {
        ("GET", "/legacy/items/{item_id}"): get_item,
        ("DELETE", "/legacy/items/{item_id}"): delete_item,
    }
