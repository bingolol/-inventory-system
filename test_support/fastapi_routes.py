"""HTTP route metadata shared by the API contract guards."""

from collections.abc import Iterator

from fastapi import FastAPI, routing
from starlette.routing import BaseRoute


def iter_http_routes(app: FastAPI) -> Iterator[tuple[str, set[str], BaseRoute]]:
    """Yield effective path/methods and the original route for schema/handler inspection."""
    # New FastAPI includes routers lazily. Use the same context iterator as its
    # OpenAPI generator so nested inclusion prefixes are not lost. Older FastAPI
    # already puts the fully prefixed routes in app.routes.
    iter_contexts = getattr(routing, "iter_route_contexts", None)
    if iter_contexts is not None:
        candidates = (
            (context.path, context.methods, context.original_route)
            for context in iter_contexts(app.routes)
        )
    else:
        candidates = (
            (getattr(route, "path", None), getattr(route, "methods", None), route)
            for route in app.routes
        )

    for path, methods, route in candidates:
        if path is not None and methods:
            yield path, methods, route
