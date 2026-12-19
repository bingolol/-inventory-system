"""原始确认卡回执丢失后，不重复申请或静默执行。"""
import json
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import Barrier

import pytest

import models

from tests.integration.test_atomic_no_invoice_receipt import (
    _ROUTE, _approve, _mcp, _sizes, setup,  # noqa: F401 (pytest fixture)
)


def test_same_receipt_without_token_reuses_pending_but_not_already_approved(client, db, setup):
    payload, headers, _ = setup
    before = _sizes(db)
    first = _mcp(payload)
    assert first["status"] == "pending_confirmation"
    again = _mcp(deepcopy(payload))
    assert again["confirm_token"] == first["confirm_token"]
    assert again["expires_at"] == first["expires_at"] and again["summary"] == first["summary"]
    assert _sizes(db) == before

    token = first["confirm_token"]
    _approve(client, headers, token)
    blocked = _mcp(deepcopy(payload))
    assert blocked["error"]["code"] == "CONFIRMATION_ALREADY_APPROVED"
    assert "confirm_token" not in blocked
    assert _sizes(db) == before
    approved = client.get(f"/api/confirm/{token}/status", headers=headers)
    assert approved.json()["status"] == "approved"

    posted = _mcp({**payload, "confirm_token": token})["result"]
    replayed = _mcp(payload)["result"]
    assert replayed == {**posted, "idempotent_replay": True}
    assert _sizes(db)[:3] == tuple(n + 1 for n in before[:3])


def test_simultaneous_http_retries_without_token_share_the_same_card(client, db, setup):
    payload, headers, _ = setup
    before = _sizes(db)
    pending_before = client.get("/api/confirm/pending", headers=headers)
    original_tokens = {card["confirm_token"] for card in pending_before.json()["pending"]}
    both = Barrier(4, timeout=10)

    def submit(_):
        both.wait()
        response = client.post(_ROUTE, json=deepcopy(payload), headers=headers)
        assert response.status_code == 202, response.text
        return response.json()["confirm_token"]

    with ThreadPoolExecutor(max_workers=4) as pool:
        tokens = set(pool.map(submit, range(4)))
    token, = tokens
    pending_after = client.get("/api/confirm/pending", headers=headers)
    active_tokens = {card["confirm_token"] for card in pending_after.json()["pending"]}
    assert active_tokens == original_tokens | tokens
    assert _sizes(db) == before
    assert client.delete(f"/api/confirm/{token}", headers=headers).status_code == 200


@pytest.mark.parametrize(("label_type", "was_approved"), [
    ("product", False),
    ("bank", True),
])
def test_verified_label_change_blocks_reuse_and_consumption_of_original_card(
        client, db, setup, label_type, was_approved):
    payload, headers, _ = setup
    before = _sizes(db)
    first = _mcp(payload)
    token = first["confirm_token"]
    try:
        if was_approved:
            _approve(client, headers, token)
        # 同一份请求、同一实体 ID；仅在另一次模拟主数据编辑中改变可见名称。
        new_label = "虚构调整后商品" if label_type == "product" else "虚构调整后到账行"
        if label_type == "product":
            db.get(models.Product, payload["sale"]["items"][0]["product_id"]).name = new_label
        else:
            db.get(models.BankAccount, payload["bank_account_id"]).bank_name = new_label
        db.commit()
        draft = _mcp({**payload, "dry_run": True})
        assert new_label in draft["approval_summary"] and new_label not in first["summary"]

        for attempt in (payload, {**payload, "confirm_token": token}):
            blocked = _mcp(attempt)
            assert blocked["error"]["code"] == "CONFIRMATION_SUMMARY_CHANGED", blocked
            assert blocked["error"]["data"] == {"state": "approved" if was_approved else "pending"}
            assert token not in json.dumps(blocked) and new_label not in json.dumps(blocked, ensure_ascii=False)
            assert "confirm_token" not in blocked and _sizes(db) == before
        status = client.get(f"/api/confirm/{token}/status", headers=headers)
        assert status.json()["status"] == ("approved" if was_approved else "pending")
    finally:
        # 无论用例是否通过，清理本测试自己的合成确认卡。
        client.delete(f"/api/confirm/{token}", headers=headers)

    if not was_approved:
        fresh = _mcp(payload)
        assert fresh["confirm_token"] != token and fresh["summary"] == draft["approval_summary"]
        _approve(client, headers, fresh["confirm_token"])
        submitted = _mcp({**payload, "confirm_token": fresh["confirm_token"]})["result"]
        after = _sizes(db)
        assert after[:3] == tuple(n + 1 for n in before[:3])

        db.get(models.Product, payload["sale"]["items"][0]["product_id"]).name = "虚构已入账后改名"
        db.commit()
        for attempt in (payload, {**payload, "dry_run": True}, {**payload, "confirm_token": token}):
            replay = _mcp(attempt)
            original = replay["result"] if "result" in replay else replay
            assert all(original[key] == value for key, value in submitted.items() if key != "idempotent_replay")
            assert original["idempotent_replay"] and "confirm_token" not in replay
        assert _sizes(db) == after
    else:
        # 卡已批准但摘要变了：本支同样不得新增任何记录（与 pending 支对称断言）。
        assert _sizes(db) == before
