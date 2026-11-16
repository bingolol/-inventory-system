"""#218：EventBus 中间件注册幂等。

缺陷本体：`register_middleware()` 由 FastAPI lifespan 触发，每进一次
`TestClient(app)` 上下文就给全局总线追加两个中间件；单进程内重复进入会让
派发一次事件要穿的层数线性增长，串行跑全量时爆 `RecursionError`。
"""
import sys

from events import EventBus, bus
from main import app
from middleware import invariant_check_middleware, logging_middleware, register_middleware
from test_support.http_client import IsolatedTestClient

_PROBE_EVENT = "test.event_bus.depth_probe"


def _frame_depth() -> int:
    d = 0
    frame = sys._getframe()
    while frame is not None:
        d += 1
        frame = frame.f_back
    return d


def _dispatch_depth() -> int:
    """实测一次事件派发到达 handler 时真正的调用栈深度。

    每个中间件都多一组 `_run_middleware` + lambda + 中间件本体帧，所以这个数
    随链长线性增长——正是串行跑全量时爆 `RecursionError` 的那个量。
    """
    seen: dict[str, int] = {}

    def handler(**kwargs):
        seen["depth"] = _frame_depth()
        return "ok"

    bus.on(_PROBE_EVENT)(handler)  # 仅为让派发真的发生
    try:
        bus.emit(_PROBE_EVENT)
    finally:
        bus._handlers.pop(_PROBE_EVENT, None)
    return seen["depth"]


def _depth_for(target_bus) -> int:
    """指定总线一次派发到 handler 时的调用栈深度（不读私有链）。"""
    seen: dict[str, int] = {}

    def handler(**kwargs):
        seen["depth"] = _frame_depth()
        return "ok"

    target_bus.on(_PROBE_EVENT)(handler)
    try:
        target_bus.emit(_PROBE_EVENT)
    finally:
        target_bus._handlers.pop(_PROBE_EVENT, None)
    return seen["depth"]


def test_use_is_idempotent_and_keeps_registration_order():
    """同一中间件重复注册不增长链，且顺序不变（顺序决定谁在外层，不能用 set）。"""
    local = EventBus()
    first = lambda next_func, **kw: next_func(**kw)  # noqa: E731
    second = lambda next_func, **kw: next_func(**kw)  # noqa: E731

    local.use(first)
    local.use(second)
    depth_after_two = _depth_for(local)

    for _ in range(3):
        local.use(first)
        local.use(second)

    assert _depth_for(local) == depth_after_two, (
        "重复注册在增长中间件链，串行跑全量必爆栈")
    # 顺序：后注册者在外层。顺序被打乱（例如用 set）时包裹关系会变，
    # 这里用「中间件实际执行顺序」验证，而不是读私有列表。
    order: list[str] = []
    def tag(name):
        def mw(next_func, **kw):
            order.append(name)
            return next_func(**kw)
        return mw
    ordered = EventBus()
    ordered.use(tag("first"))
    ordered.use(tag("second"))
    ordered.on(_PROBE_EVENT)(lambda **kw: "ok")
    ordered.emit(_PROBE_EVENT)
    # 后注册者在外层 → 先执行；顺序反了就是 first 在前
    assert order == ["second", "first"], f"包裹顺序变了：{order}"


def test_register_middleware_twice_does_not_grow_chain():
    """真实注册入口在首次注册之后再调，链长不变且两个中间件各只挂一份。"""
    register_middleware()  # 首次注册：本来就该把两个中间件挂上
    base = _dispatch_depth()
    register_middleware()
    register_middleware()

    assert _dispatch_depth() == base, "register_middleware() 不幂等，链长在增长"


def test_two_lifespan_entries_keep_dispatch_depth_flat():
    """同一进程内多次进入 TestClient 上下文后，事件派发栈深不增长。

    链长每进一次 lifespan +2，一次派发多穿约 6 帧；串行跑到后段几百层就是
    `RecursionError` 的来源。深度按 handler 处的真实调用帧计，不是数中间件个数。
    """
    with IsolatedTestClient(app):
        pass
    depth = _dispatch_depth()
    for _ in range(3):
        with IsolatedTestClient(app):
            pass

    assert _dispatch_depth() == depth, "重复进 lifespan 后一次事件派发要穿更多层"
