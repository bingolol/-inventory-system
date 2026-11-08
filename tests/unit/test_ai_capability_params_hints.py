"""AI 能力 params_hint 与路由 body schema 必填字段对账。

判据（脚本层）：凡登记了 params_hint 的写能力，body 模型顶层的 required 字段
必须全部出现在提示词元里——漏一个，AI 照提示传参就会被字段校验拒
（2026-11-08 实测 POST /api/bank-accounts 提示缺 balance 被拒）。
只对顶层 body 字段；嵌套明细（items[] 内）与命令层二次校验不在本判据射程。
未登记 params_hint 的条目不进本判据（另行补齐）；路径模板按 {} 段归一化后
匹配路由（能力清单占位符名与路由参数名不必一致，但必须存在对应路由）。
"""
import re

from fastapi.routing import APIRoute
from pydantic import BaseModel

from ai_gateway import AI_CAPABILITIES
from main import app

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
    for r in app.routes:
        for m in (getattr(r, "methods", None) or set()) - {"HEAD", "OPTIONS"}:
            out[(m, _norm(r.path))] = r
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
