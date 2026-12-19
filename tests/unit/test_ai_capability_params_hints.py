"""AI 能力 params_hint 与路由 body schema 必填字段对账。

判据（脚本层）：凡登记了 params_hint 的写能力，body 模型顶层的 required 字段
必须全部出现在提示词元里——漏一个，AI 照提示传参就会被字段校验拒
（2026-11-08 实测 POST /api/bank-accounts 提示缺 balance 被拒）。
只对顶层 body 字段；嵌套明细（items[] 内）与命令层二次校验不在本判据射程。
未登记 params_hint 的条目不进本判据（另行补齐）；路径模板按 {} 段归一化后
匹配路由（能力清单占位符名与路由参数名不必一致，但必须存在对应路由）。
"""
import re
from pathlib import Path

from fastapi.routing import APIRoute
from pydantic import BaseModel

import ai_gateway
from ai_gateway import AI_CAPABILITIES
from main import app
from test_support.fastapi_routes import iter_http_routes

_TOKEN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _norm(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "{}", path)


def _body_model(route):
    bf = getattr(route, "body_field", None)
    if bf is None:
        return None
    model = bf.field_info.annotation
    for _ in range(4):
        if isinstance(model, type) and issubclass(model, BaseModel):
            return model
        model = getattr(model, "__args__", [None])[0]
        if model is None:
            return None
    return None


def _routes_by_norm():
    out = {}
    for path, methods, route in iter_http_routes(app):
        for method in methods - {"HEAD", "OPTIONS"}:
            out[(method, _norm(path))] = route
    return out


def test_capability_paths_resolve_to_routes():
    """能力清单里每条路径（归一化后）都必须有真实路由，否则 AI 会拿到 404 能力。"""
    routes = _routes_by_norm()
    dangling = [
        f"{cap.method} {cap.path}"
        for cap in AI_CAPABILITIES
        if (cap.method, _norm(cap.path)) not in routes
    ]
    assert dangling == [], "能力清单指向不存在的路由：" + "；".join(dangling)


def test_hinted_capabilities_cover_schema_required_fields():
    routes = _routes_by_norm()
    problems = []
    for cap in AI_CAPABILITIES:
        if not cap.params_hint:
            continue
        route = routes.get((cap.method, _norm(cap.path)))
        if route is None or not isinstance(route, APIRoute):
            continue
        model = _body_model(route)
        if model is None:
            continue
        tokens = set(_TOKEN.findall(cap.params_hint))
        missing = [
            name for name, field in model.model_fields.items()
            if field.is_required() and name not in tokens
        ]
        if missing:
            problems.append(f"{cap.method} {cap.path} 缺 {','.join(missing)}")
    assert problems == [], "params_hint 漏必填字段：" + "；".join(problems)


def test_disabled_order_create_endpoints_are_not_capabilities():
    """采购/销售直接创建已停用；AI 能力清单不得再把它列成规范入口。"""
    disabled = [
        cap for cap in AI_CAPABILITIES
        if cap.method == "POST" and cap.path in ("/api/purchases", "/api/sales")
    ]
    assert disabled == []

    for path in ("/api/purchases", "/api/sales"):
        suggestion = ai_gateway._suggest("POST", path)
        assert suggestion and "/api/invoices/quick" in suggestion


def test_order_create_hints_point_to_invoice_quick():
    """商品/供应商/客户的下一步提示不得再指向已停用的直接下单端点。"""
    root = Path(__file__).resolve().parents[2]
    for relative in (
        "backend/routers/products.py",
        "backend/routers/suppliers.py",
        "backend/routers/customers.py",
    ):
        source = (root / relative).read_text(encoding="utf-8")
        assert "POST /api/purchases" not in source, relative
        assert "POST /api/sales" not in source, relative
        assert "POST /api/invoices/quick" in source, relative
