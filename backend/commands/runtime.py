"""Single idempotent registration seam for every business command host."""


def initialize_business_runtime() -> None:
    """Install the canonical command registry, event listeners and bus middleware.

    HTTP, MCP, and standalone dispatch have the same business effects. Module
    imports register the existing listeners exactly once per process; EventBus
    middleware registration is independently idempotent and ordered. No database,
    authentication, or transaction state is initialized or changed here.
    """
    import commands  # noqa: F401  canonical @register decorators
    import handlers  # noqa: F401  canonical event subscriptions including order audit
    from middleware import register_middleware

    register_middleware()
