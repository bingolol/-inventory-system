"""HTTP 客户端 + 响应解析工具，供操作模板调用。

后端要求写操作带 X-Operator: ai 头（通过 AIGatewayMiddleware），
响应被包装为 {"ok": bool, "entity": {...}, ...} 格式。
GET 查询走原始格式。
"""
import os, json, time, requests as _req

_BASE = os.environ.get("INVENTORY_API_BASE", "http://localhost:8000")
_ACCOUNT_ID = None
_TIMEOUT = 30
# AI 服务账号：由 scripts/auth_admin.py ensure-service-account 播种。
# 旧变量名保留为兼容入口，新部署统一用 INVENTORY_AI_*。
_USERNAME = os.environ.get("INVENTORY_AI_USERNAME") or os.environ.get("INVENTORY_API_USERNAME") or "ai"
_PASSWORD = os.environ.get("INVENTORY_AI_PASSWORD") or os.environ.get("INVENTORY_API_PASSWORD")
_TOKEN = None
_REFRESH_TOKEN = None
_ACCESS_EXPIRES_AT = 0.0
_REFRESH_EXPIRES_AT = 0.0
_RENEW_BEFORE = 300  # 到期前 5 分钟主动续期


def set_account(account_id):
    global _ACCOUNT_ID
    _ACCOUNT_ID = account_id


def _auth_headers():
    headers = {"Content-Type": "application/json"}
    if os.environ.get('INVENTORY_INSTANCE_ID'):
        headers['X-Instance-ID'] = os.environ['INVENTORY_INSTANCE_ID']
    return headers


def _store_session(data):
    global _TOKEN, _REFRESH_TOKEN, _ACCESS_EXPIRES_AT, _REFRESH_EXPIRES_AT
    _TOKEN = data.get("access_token")
    _REFRESH_TOKEN = data.get("refresh_token")
    now = time.monotonic()
    _ACCESS_EXPIRES_AT = now + int(data.get("expires_in") or 0)
    _REFRESH_EXPIRES_AT = now + int(data.get("refresh_expires_in") or 0)
    if _ACCOUNT_ID is None and data.get("account_id") is not None:
        set_account(data["account_id"])


def _login():
    """用服务账号口令换令牌；未配置口令时返回 None（服务端会 401）。"""
    if not _PASSWORD:
        return None
    r = _req.post(_BASE + "/api/auth/login",
                  json={"username": _USERNAME, "password": _PASSWORD},
                  headers=_auth_headers(), timeout=_TIMEOUT)
    data = _parse(r)
    if not data.get("access_token"):
        raise RuntimeError(
            "服务账号登录失败：请检查 INVENTORY_AI_USERNAME / INVENTORY_AI_PASSWORD，"
            "并确认已执行 scripts/auth_admin.py ensure-service-account。"
            f" 服务端返回：{data}"
        )
    _store_session(data)
    return _TOKEN


def _refresh():
    """用 refresh_token 轮换令牌；失败则退回口令登录。"""
    if not (_REFRESH_TOKEN and time.monotonic() < _REFRESH_EXPIRES_AT):
        return _login()
    r = _req.post(_BASE + "/api/auth/refresh",
                  json={"refresh_token": _REFRESH_TOKEN},
                  headers=_auth_headers(), timeout=_TIMEOUT)
    data = _parse(r)
    if not data.get("access_token"):
        return _login()
    _store_session(data)
    return _TOKEN


def _ensure_token():
    """优先用缓存令牌；临近过期先 refresh，refresh 不可用再重新登录。"""
    if _TOKEN and time.monotonic() < _ACCESS_EXPIRES_AT - _RENEW_BEFORE:
        return _TOKEN
    if _TOKEN:
        return _refresh()
    return _login()


def _headers(operator=None):
    h = {"Content-Type": "application/json"}
    if os.environ.get('INVENTORY_INSTANCE_ID'):
        h['X-Instance-ID'] = os.environ['INVENTORY_INSTANCE_ID']
    if _ACCOUNT_ID:
        h["X-Account-Id"] = str(_ACCOUNT_ID)
    if operator:
        h["X-Operator"] = operator
    token = _ensure_token()
    if token:
        h["Authorization"] = f"Bearer {token}"
    return h


def _request(method, path, **kwargs):
    """带令牌请求；401 时刷新/重登后重试一次（令牌过期或已被吊销）。"""
    global _TOKEN, _REFRESH_TOKEN
    kwargs["headers"] = _headers("ai" if method in ("POST", "PUT") else None)
    kwargs["timeout"] = _TIMEOUT
    r = _req.request(method, _BASE + path, **kwargs)
    if r.status_code == 401 and _PASSWORD:
        _TOKEN = None
        _REFRESH_TOKEN = None
        kwargs["headers"] = _headers("ai" if method in ("POST", "PUT") else None)
        r = _req.request(method, _BASE + path, **kwargs)
    return r


def _parse(resp):
    try:
        return resp.json()
    except Exception:
        return {"ok": False, "entity": {"error": {"code": "PARSE_ERROR", "message": resp.text[:500]}}}


def post(path, body):
    """POST JSON → 解析 dict。自动带 X-Operator: ai。"""
    try:
        return _parse(_request("POST", path, json=body))
    except _req.RequestException as e:
        return {"ok": False, "entity": {"error": {"code": "NETWORK_ERROR", "message": str(e)}}}


def put(path, body):
    """PUT JSON → 解析 dict。自动带 X-Operator: ai。"""
    try:
        return _parse(_request("PUT", path, json=body))
    except _req.RequestException as e:
        return {"ok": False, "entity": {"error": {"code": "NETWORK_ERROR", "message": str(e)}}}


def get(path):
    """GET → 解析 dict。查询不走 AI gateway。"""
    try:
        return _parse(_request("GET", path))
    except _req.RequestException as e:
        return {"error": {"code": "NETWORK_ERROR", "message": str(e)}}


def post_pending(path, body):
    """POST 危险操作（返回 202 confirm_token）。"""
    return post(path, body)


def put_pending(path, body):
    """PUT 危险操作（返回 202 confirm_token）。"""
    return put(path, body)


def confirm(token):
    """确认危险操作。"""
    return post("/api/confirm/" + token, {})


def cancel_pending(token):
    """取消危险操作。"""
    return post("/api/cancel/" + token, {})


def ping():
    """检查后端健康响应及实例标识。"""
    try:
        r = _req.get(_BASE + "/api/health", timeout=5)
    except _req.RequestException:
        return "unreachable"
    if r.status_code != 200:
        return f"unreachable ({r.status_code})"
    try:
        health = r.json()
    except ValueError:
        return "unreachable (invalid health response)"
    if not isinstance(health, dict):
        return "unreachable (invalid health response)"
    identity = health.get("identity")
    if (health.get("status") != "ok" or not isinstance(identity, dict)
            or not isinstance(identity.get("instance_id"), str) or not identity["instance_id"].strip()):
        return "unreachable (invalid health response)"
    return "ok"


# === 响应解析工具 ===


def is_ok(resp):
    if not isinstance(resp, dict):
        return False
    if "ok" in resp:
        return resp.get("ok") is True
    if "success" in resp:
        return resp.get("success") is True
    if "error" in resp:
        return False
    return True


def extract_id(resp):
    """从响应中提取实体 ID。"""
    if not isinstance(resp, dict):
        return None
    entity = resp.get("entity") if "entity" in resp else resp
    if not isinstance(entity, dict):
        entity = resp
    for key in ("id", "entity_id"):
        val = entity.get(key)
        if val is not None:
            return val
    if isinstance(entity.get("data"), dict):
        return entity["data"].get("id")
    return None


def extract_field(resp, key, default=None):
    """从响应中提取指定字段。"""
    if not isinstance(resp, dict):
        return default
    entity = resp.get("entity") if "entity" in resp else resp
    if isinstance(entity, dict) and key in entity:
        return entity[key]
    if isinstance(entity, dict) and isinstance(entity.get("data"), dict) and key in entity["data"]:
        return entity["data"][key]
    return resp.get(key, default)


def extract_data(resp):
    """提取 data 子对象。"""
    if not isinstance(resp, dict):
        return None
    entity = resp.get("entity") if "entity" in resp else resp
    if isinstance(entity, dict):
        return entity.get("data") or entity
    return entity


def extract_error(resp):
    """提取错误信息 dict。"""
    if not isinstance(resp, dict):
        return {"code": "UNKNOWN", "message": str(resp)}
    err = resp.get("error")
    if isinstance(err, dict):
        return err
    entity = resp.get("entity", {})
    if isinstance(entity, dict):
        err = entity.get("error")
        if isinstance(err, dict):
            return err
    return {"code": "UNKNOWN", "message": str(resp)}


def format_for_user(resp, label="操作"):
    """格式化操作为用户可读文本。"""
    if not isinstance(resp, dict):
        return f"{label}：返回格式异常"
    if is_ok(resp):
        msg = extract_field(resp, "summary") or extract_field(resp, "message") or ""
        eid = extract_id(resp)
        if eid:
            return f"{label}：成功 — ID={eid}" + (f"，{msg}" if msg else "")
        return f"{label}：成功" + (f" — {msg}" if msg else "")
    err = extract_error(resp)
    return f"{label}：失败 — {err.get('message', '未知错误')}"
