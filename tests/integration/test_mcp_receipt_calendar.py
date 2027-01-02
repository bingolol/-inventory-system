"""只约束 MCP 直收：原日期指纹优先回读，不能把数字当秒或在跨日时重复入账。"""
from datetime import date, datetime, timezone

import pytest

import models
from commands.cash_commands import _receipt_idempotency_key
from helpers import get_account_id
from schemas.receipt import ReceiptCreate
from tests.integration.test_atomic_no_invoice_receipt import _sizes, setup  # noqa: F401
from tests.integration.test_mcp_ai_receipt_scope import _receipt_call, _sale_receipt_input


def _facts(client, setup, explicit):
    facts = _sale_receipt_input(client, setup)
    facts["bank_account_id"] = setup[0]["bank_account_id"]
    if not explicit:
        del facts["idempotency_key"]
    return facts


def _legacy_wall(raw):
    """旧版 datetime 解析口径的挂钟时刻（历史存量按它落库、按它的日期算幂等键）。"""
    if isinstance(raw, str) and raw.strip().isdigit():
        return datetime.fromtimestamp(float(raw.strip()), timezone.utc).replace(tzinfo=None)
    text = str(raw).strip()
    if len(text) == 10:
        return datetime.combine(date.fromisoformat(text), datetime.min.time())
    parsed = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text)
    return parsed.replace(tzinfo=None)


def _history(db, facts, *, reversed_row=False, missing_key=False):
    # 固定旧版存量形状：按旧解析的挂钟日期建行，幂等键也按该日期算。
    wall = _legacy_wall(facts["receipt_date"])
    legacy = ReceiptCreate(**{**facts, "receipt_date": wall.date().isoformat()})
    values = dict(
        account_id=get_account_id(), receipt_type="sale", settled_entity_type="sale_order",
        settled_entity_id=legacy.sale_order_id, receipt_method="company", bank_account_id=legacy.bank_account_id,
        receipt_date_l1=wall,
    )
    key = None if missing_key else _receipt_idempotency_key(legacy)
    row = models.Receipt(**values, amount_l1=legacy.amount, idempotency_key=key)
    db.add(row)
    db.flush()
    if reversed_row:
        db.add(models.Receipt(**values, amount_l1=-legacy.amount, description=f"冲销收款 #{row.id}"))
    receipt_id = row.id
    db.commit()
    return receipt_id


def _reject_without_posting(db, facts):
    before = _sizes(db)
    for dry_run in (True, False):
        reply = _receipt_call(facts, dry_run)
        assert reply["error"]["data"]["field"] == "receipt_date"
        assert "YYYY-MM-DD" in reply["error"]["ai_instruction"]
        assert _sizes(db) == before


def test_ambiguous_dates_never_create_receipts(client, db, setup):
    facts = _facts(client, setup, False)
    before = _sizes(db)
    for value in ("20260605", 20260605, 1.0, "1", "1797367200"):
        _reject_without_posting(db, dict(facts, receipt_date=value))
    # 五个歧义值逐个被拒后，账本规模与调用前一致（没有任何一张被落库）。
    assert _sizes(db) == before


@pytest.mark.parametrize("explicit", [True, False])
@pytest.mark.parametrize("raw", [
    str(int(datetime(2026, 6, 5, tzinfo=timezone.utc).timestamp())),
    "2026-06-05T17:05:01Z",
])
def test_legacy_date_replays_are_readonly(client, db, setup, explicit, raw):
    from helpers import get_entity_id
    facts = dict(_facts(client, setup, explicit), receipt_date=raw)
    # The original date must be backed by an actual original receipt, cash
    # event and voucher, not merely a historical row with the matching key.
    _, headers, _ = setup
    first = client.post("/api/receipts", headers=headers,
                        json={**facts, "receipt_date": _legacy_wall(raw).date().isoformat()})
    assert first.status_code == 200, first.text
    receipt_id = get_entity_id(first.json())
    db.expire_all()
    assert db.get(models.Receipt, receipt_id).bank_transaction_id is not None
    before = _sizes(db)
    preview = _receipt_call(facts, True)
    assert preview["status"] == "already_recorded" and preview["receipt_id"] == receipt_id
    assert "原记录日期" in preview["message"]
    result = _receipt_call(facts, False)
    assert result["result"]["entity_id"] == receipt_id
    assert "未改日期" in result["accounting_hint"]
    assert _sizes(db) == before


@pytest.mark.parametrize("explicit", [True, False])
@pytest.mark.parametrize("raw", ["20260605", "2026-06-05T17:05:01Z"])
def test_legacy_date_without_original_financial_evidence_is_not_verified(client, db, setup, explicit, raw):
    facts = dict(_facts(client, setup, explicit), receipt_date=raw)
    receipt_id = _history(db, facts)
    assert db.get(models.Receipt, receipt_id).bank_transaction_id is None
    before = _sizes(db)
    for dry_run in (True, False):
        denied = _receipt_call(facts, dry_run)
        assert denied["error"]["code"] == "DATA_INTEGRITY_ERROR", denied
        assert _sizes(db) == before


@pytest.mark.parametrize("explicit", [True, False])
def test_clock_crosses_beijing_midnight_once(client, db, setup, explicit):
    facts = dict(_facts(client, setup, explicit), receipt_date="2026-06-05T17:05:01Z")
    before = _sizes(db)
    assert _receipt_call(facts, True)["receipt_date"] == "2026-06-06"
    assert _sizes(db) == before
    first = _receipt_call(facts, False)["result"]["entity_id"]
    assert db.get(models.Receipt, first).receipt_date_l1 == datetime(2026, 6, 6)
    after = _sizes(db)
    assert after[1:3] == tuple(n + 1 for n in before[1:3])
    assert _receipt_call(facts, False)["result"]["entity_id"] == first
    assert _sizes(db) == after


@pytest.mark.parametrize("missing_key", [False, True])
def test_reversed_or_unidentified_history_blocks_cross_day(client, db, setup, missing_key):
    facts = dict(_facts(client, setup, False), receipt_date="2026-06-05T17:05:01Z")
    _history(db, facts, reversed_row=not missing_key, missing_key=missing_key)
    before = _sizes(db)
    _reject_without_posting(db, facts)
    # 历史已被冲红或缺幂等键时，跨日重放同样不得落库。
    assert _sizes(db) == before


@pytest.mark.parametrize("explicit", [False, True])
def test_recheck_legacy_receipt_committed_after_initial_lookup(client, db, setup, monkeypatch, explicit):
    from commands.cash_commands import CreateReceipt, CreateReceiptHandler
    from mcp_server import tools

    _, headers, _ = setup
    facts = dict(_facts(client, setup, explicit), receipt_date="2026-06-05T17:05:01Z")
    prepared = tools._receipt_prepare(facts)
    assert prepared["data"].receipt_date == date(2026, 6, 6)

    def interleave(cls, **kwargs):
        assert cls is CreateReceipt
        cmd = cls(operator="ai", **kwargs)
        assert cmd.replay_if_already_applied(db) is None
        # 另一会话在初查后按原本的 6 月 5 日成功提交；当前 MCP 不能再按 6 日写一笔。
        prior = client.post("/api/receipts", headers=headers, json={
            **facts, "receipt_date": "2026-06-05T17:05:01",
        })
        assert prior.status_code == 200, prior.text
        before = _sizes(db)
        receipt_id = db.query(models.Receipt).filter_by(settled_entity_id=facts["sale_order_id"]).one().id
        result = CreateReceiptHandler().handle(cmd, db)
        assert result["_idempotent"] and result["entity_id"] == receipt_id
        assert _sizes(db) == before
        return result

    monkeypatch.setattr(tools.tool_dispatcher, "execute_command", interleave)
    result = tools._receipt_execute(prepared)
    assert "2026-06-05" in tools._receipt_write_hint(result, prepared)
