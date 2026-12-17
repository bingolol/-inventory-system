"""定期提醒不支持“暂缓”为属期结论；超出计划起止月也不能先说可办再拒绝。"""
import asyncio
from helpers import get_account_id
from tests.integration.test_mcp_reminder_facts import (
    _facts, _snap, _session, _CREATE, _DECIDE, _GAPS, _LEDGER, _PLAN, _PERIOD,
)


def test_period_preview_rejects_defer_wrong_month_and_missing_plan(client, db, fresh_tables, tmp_path):
    async def flow():
        async with _session(db, tmp_path) as call:
            sources = _snap(db, *_LEDGER)
            facts = dict(_facts(), period_end='2026-12')
            assert (await call(_CREATE, dict(facts, dry_run=True)))['dry_run']
            pid = (await call(_CREATE, facts))['result']['id']
            assert db.get(_PLAN, pid).account_id == get_account_id()
            before = _snap(db, _PLAN, _PERIOD, *_LEDGER)
            body = dict(plan_id=pid, period='2026-11', state='missing', notes='虚构店主按月明确确认')
            cases = [
                (dict(body, state='defer', notes='先放一放'), 'VALIDATION_ERROR'),
                (dict(body, period='2026-09'), 'VALIDATION_ERROR'),
                (dict(body, period='2027-01'), 'VALIDATION_ERROR'),
                (dict(body, plan_id=pid + 1), 'ORDER_NOT_FOUND'),
            ]
            receipts = []
            for params, expected in cases:
                preview = await call(_DECIDE, dict(params, dry_run=True))
                applied = await call(_DECIDE, params)
                assert _snap(db, _PLAN, _PERIOD, *_LEDGER) == before
                assert not applied['ok'] and applied['error']['code'] == expected
                receipts.append((preview, applied))
            print('F: defer, before start, after end, absent plan (preview -> action):',
                  [(p['ok'], a['ok']) for p, a in receipts], flush=True)
            for preview, applied in receipts:
                assert not preview['ok'] and preview['error'] == applied['error']
            for result in receipts[0]:
                assert '暂缓' in result['error']['message'] and '未保存' in result['error']['message']
                assert 'STOP_RETRYING' in result['error']['ai_instruction']
            item, = (await call(_GAPS, {'period': '2026-11'}))['result']['items']
            assert item['state'] == 'pending' and _snap(db, _PLAN, _PERIOD, *_LEDGER) == before
            # 明确该月确实没发生：预演不落决定，正式只存一行，不生成或抵销款项。
            assert (await call(_DECIDE, dict(body, dry_run=True)))['dry_run']
            assert _snap(db, _PLAN, _PERIOD, *_LEDGER) == before
            assert (await call(_DECIDE, body))['result']['state'] == 'missing'
            item, = (await call(_GAPS, {'period': '2026-11'}))['result']['items']
            assert item['state'] == 'missing' and item['expense_id'] is None
            assert len(_snap(db, _PERIOD)[0]) == 1 and _snap(db, *_LEDGER) == sources

    asyncio.run(flow())
