"""周期费用“只管提醒，不替用户记已付”。入口为真实 MCP SDK，中文意图到工具由测试脚本指定。"""
import asyncio
from contextlib import asynccontextmanager
from decimal import Decimal
import json
from pathlib import Path
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from sqlalchemy import select

import models
from helpers import get_account_id, make_headers
from models_finance import AccountMove, AccountMoveLine, LedgerAccountBalance


_CREATE = 'create_recurring_expense_plan'
_LIST = 'list_recurring_expense_plans'
_GAPS = 'list_recurring_expense_gaps'
_DECIDE = 'decide_recurring_expense_period'
_PLAN = models.RecurringExpensePlan
_PERIOD = models.RecurringExpensePlanPeriod
_LEDGER = (models.Expense, models.Payment, models.BankTransaction,
           models.BankAccount, AccountMove, AccountMoveLine, LedgerAccountBalance)
_CONFLICT = 'EXPENSE_PLAN_REQUEST_ID_CONFLICT'


def _snap(db, *classes):
    db.expire_all()
    return tuple(tuple(tuple(row) for row in db.execute(
        select(cls.__table__).order_by(cls.__table__.c.id))) for cls in classes)


def _facts(key='sample-rent-oct'):
    return dict(category='房租', functional_category='管理费用', period_start='2026-10',
                amount_kind='estimated', amount='600.00', notes='预计，不表示付款',
                fact_source='虚构：店主依据门店报价确认预计支出', request_id=key)


@asynccontextmanager
async def _session(db, tmp_path, *, select_account=True):
    startup = (
        "import asyncio, sys; sys.path.insert(0, 'backend'); import workspace; "
        "workspace.get_db_path = lambda: sys.argv[1]; "
        "from mcp_server import server; asyncio.run(server.main())"
    )
    args = (['-B', '-c', startup, db.get_bind().url.database] if db is not None
            else ['-B', '-m', 'mcp_server.server'])
    params = StdioServerParameters(
        command=sys.executable, args=args,
        cwd=str(Path(__file__).resolve().parents[2]),
        env={'INVENTORY_WORKSPACE': str(tmp_path), 'PYTHONUTF8': '1'},
    )
    async with stdio_client(params) as (reader, writer):
        async with ClientSession(reader, writer) as session:
            await session.initialize()

            async def call(operation, arguments=None):
                reply = await session.call_tool(operation, arguments or {})
                body = json.loads(reply.content[0].text)
                assert bool(reply.isError) == (body.get('ok') is False), (operation, body)
                return body

            context = await call('get_connection_context')
            identity = context['identity']
            if select_account:
                selected = await call('set_current_account', {
                    'account_id': get_account_id(), 'instance_id': identity['instance_id']})
                assert 'error' not in selected
            yield call


def _assert_conflict(out, plan_id):
    assert not out['ok'] and out['error']['code'] == _CONFLICT, out
    assert out['error']['data']['plan_id'] == plan_id
    hint = out['error']['ai_instruction']
    assert 'STOP_RETRYING' in hint and _LIST in hint and '不要换号' in hint, hint
    assert '未新增' in out['error']['message'] and '未修改' in out['error']['message']


def test_estimate_reconnect_same_request_and_correction(client, db, fresh_tables, tmp_path):
    """10月起房租先估600，预演后确认；重连又说650，别把旧计划当更新成功。"""
    ledger = _snap(db, *_LEDGER)
    empty = _snap(db, _PLAN, _PERIOD)
    facts = _facts()

    async def flow():
        async with _session(db, tmp_path) as call:
            preview = await call(_CREATE, dict(facts, dry_run=True))
            assert preview['ok'] and preview['dry_run']
            assert preview['request']['request_id'] == facts['request_id']
            assert Decimal(preview['request']['amount']) == 600
            assert _snap(db, _PLAN, _PERIOD) == empty and _snap(db, *_LEDGER) == ledger
            created = await call(_CREATE, facts)
            assert created['ok'] and Decimal(str(created['result']['amount'])) == 600
            first_id = created['result']['id']
            row = db.get(_PLAN, first_id)
            assert row.account_id == get_account_id() and row.amount_l1 == Decimal('600.00')
            assert row.amount_kind == 'estimated' and len(row.payload_fingerprint or '') == 64
            first = _snap(db, _PLAN, _PERIOD)
            assert len(first[0]) == 1 and not first[1] and _snap(db, *_LEDGER) == ledger
        async with _session(db, tmp_path) as call:
            # 工具信封、同值金额的显示位数、参数顺序不是计划事实。
            readback = await call(_CREATE, dict(facts, dry_run=True))
            assert readback['dry_run'] and readback['idempotent_replay']
            assert readback['existing_plan_id'] == first_id and '无需再次确认' in readback['message']
            assert _snap(db, _PLAN, _PERIOD) == first and _snap(db, *_LEDGER) == ledger
            for retry in (facts, dict(reversed(list(facts.items())), dry_run=False, amount=600)):
                again = await call(_CREATE, retry)
                assert again['ok'] and again['result']['idempotent_replay']
                assert again['result']['id'] == first_id
            for change in ({'amount': '650.00'}, {'amount': '600.001'}, {'fact_source': '虚构：新合同'},
                           {'amount_kind': 'confirmed'}, {'category': '水电'}, {'notes': '换门店'},
                           {'functional_category': '销售费用'}, {'period_start': '2026-11'},
                           {'period_end': '2027-03'}):
                for dry in (True, False):
                    out = await call(_CREATE, dict(facts, dry_run=dry, **change))
                    _assert_conflict(out, first_id)
                    assert _snap(db, _PLAN, _PERIOD) == first and _snap(db, *_LEDGER) == ledger
            rows = (await call(_LIST))['plans']
            assert len(rows) == 1 and rows[0]['id'] == first_id and Decimal(str(rows[0]['amount'])) == 600
            october = (await call(_GAPS, {'period': '2026-10'}))['result']
            assert october['pending_count'] == 1 and '不是实付' in october['items'][0]['impact']
            assert _snap(db, _PLAN, _PERIOD) == first and _snap(db, *_LEDGER) == ledger
            print('F: 600 estimate, one row after reconnect; 9 changes x 2 refused; no posting')
            # 用户明确要求分别登记两处门店；同月份同类别同金额不是判重依据。
            separate = dict(facts, request_id='fictional-shop-2', notes='虚构二店租金')
            assert (await call(_CREATE, dict(separate, dry_run=True)))['dry_run']
            assert _snap(db, _PLAN, _PERIOD) == first
            second = (await call(_CREATE, separate))['result']
            assert second['id'] != first_id and Decimal(str(second['amount'])) == 600
            assert len(_snap(db, _PLAN)[0]) == 2 and _snap(db, *_LEDGER) == ledger

    asyncio.run(flow())


def test_unknown_hold_decide_and_readback(client, db, fresh_tables, tmp_path):
    """水电金额不知道；先放一放不等于未发生，确认只针对指明月份。"""
    facts = dict(_facts('sample-utilities'), category='水电', amount_kind='unknown',
                 amount=None, notes='', period_end='2027-01')
    ledger = _snap(db, *_LEDGER)
    empty = _snap(db, _PLAN, _PERIOD)

    async def flow():
        async with _session(db, tmp_path) as call:
            for dry in (True, False):
                invalid = await call(_CREATE, dict(facts, amount=0, dry_run=dry))
                assert not invalid['ok'] and invalid['error']['code'] == 'VALIDATION_ERROR', invalid
                assert _snap(db, _PLAN, _PERIOD) == empty and _snap(db, *_LEDGER) == ledger
            preview = await call(_CREATE, dict(facts, dry_run=True))
            assert preview['dry_run'] and preview['request']['amount'] is None
            assert _snap(db, _PLAN, _PERIOD) == empty and _snap(db, *_LEDGER) == ledger
            # 确认只存提醒；未知金额的原始事实不能当零。
            created = (await call(_CREATE, facts))['result']
            pid = created['id']
            assert created['amount'] is None and db.get(_PLAN, pid).amount_l1 is None
            before_hold = _snap(db, _PLAN, _PERIOD)
            assert len(before_hold[0]) == 1 and not before_hold[1]
            for month in ('2026-09', '2027-02'):
                assert not (await call(_GAPS, {'period': month}))['result']['items']
            # “先放一放”只读，不持久化为免租或“本月未发生”。
            item, = (await call(_GAPS, {'period': '2026-10'}))['result']['items']
            assert item['state'] == 'pending' and item['amount'] is None
            assert _snap(db, _PLAN, _PERIOD) == before_hold and _snap(db, *_LEDGER) == ledger
            # “已核实10月没发生，11月不适用”才写属期判定。
            for period, state in (('2026-10', 'missing'), ('2026-11', 'not_applicable')):
                args = dict(plan_id=pid, period=period, state=state, notes='虚构店主核实')
                before = _snap(db, _PLAN, _PERIOD)
                assert (await call(_DECIDE, dict(args, dry_run=True)))['dry_run']
                assert _snap(db, _PLAN, _PERIOD) == before
                for _ in range(2):
                    assert (await call(_DECIDE, args))['result']['state'] == state
                result = (await call(_GAPS, {'period': period}))['result']
                assert result['pending_count'] == 0 and result['items'][0]['state'] == state
                assert result['items'][0]['amount'] is None
            assert len(_snap(db, _PERIOD)[0]) == 2
            january = (await call(_GAPS, {'period': '2027-01'}))['result']
            assert january['pending_count'] == 1 and january['items'][0]['state'] == 'pending'
            assert _snap(db, *_LEDGER) == ledger
            print('F: unknown not zero; hold pending; Oct/Nov explicit decisions only; January pending')
            rounded = dict(_facts('sample-rounded'), amount='600.005')
            exact = await call(_CREATE, dict(rounded, dry_run=True))
            assert Decimal(exact['plan_amount']) == Decimal('600.01')
            assert len(_snap(db, _PLAN)[0]) == 1
            rounded_plan = (await call(_CREATE, rounded))['result']
            assert db.get(_PLAN, rounded_plan['id']).amount_l1 == Decimal('600.01')
            assert _snap(db, *_LEDGER) == ledger

    asyncio.run(flow())


def test_old_unverifiable_plan_preserved_and_web_raw_bytes(client, db, fresh_tables, tmp_path):
    """旧版空指纹无法证明是同次请求；HTTP 同号只接受逐字节重放。"""
    ledger = _snap(db, *_LEDGER)
    legacy = _facts('sample-old-ai')
    row = _PLAN(account_id=get_account_id(), created_by='ai', is_active=True, payload_fingerprint='',
                amount_l1=Decimal(legacy['amount']), **{k:v for k,v in legacy.items() if k != 'amount'})
    db.add(row)
    db.commit()
    old_id = row.id
    url = '/api/recurring-expense-plans'
    headers = {**make_headers(account_id=get_account_id()), 'Content-Type': 'application/json'}
    web = _facts('sample-old-web')
    raw = json.dumps(web, ensure_ascii=False).encode('utf8')
    first = client.post(url, headers=headers, content=raw)
    assert first.status_code == 200, first.text
    web_id = first.json()['id']
    second = client.post(url, headers=headers, content=raw)
    assert second.status_code == 200 and second.json()['idempotent_replay']
    before = _snap(db, _PLAN, _PERIOD)
    assert len(before[0]) == 2
    changed_bytes = client.post(url, headers=headers, content=raw + b' ')
    assert changed_bytes.status_code == 409 and _CONFLICT in changed_bytes.text

    async def flow():
        async with _session(db, tmp_path) as call:
            for plan, pid in ((legacy, old_id), (web, web_id)):
                for dry in (True, False):
                    for amount in ('600.00', '650.00'):
                        _assert_conflict(await call(_CREATE, dict(plan, amount=amount, dry_run=dry)), pid)
            plans = (await call(_LIST))['plans']
            assert {p['id'] for p in plans} == {old_id, web_id}
            assert all(Decimal(str(p['amount'])) == 600 for p in plans)
            assert _snap(db, _PLAN, _PERIOD) == before and _snap(db, *_LEDGER) == ledger
            print('F: 2 legacy/cross-channel plans preserved; HTTP exact bytes replay, extra space refused')

    asyncio.run(flow())


def test_rules_are_not_payment_evidence(client, db, fresh_tables, tmp_path):
    """管理费用规则能证明10月房租已经付了么？只能提供版本和来源，不能代替原件。"""
    from knowledge.catalog import load_default_catalog
    from knowledge.seed import apply_catalog
    from models_knowledge import KnowledgeRule, KnowledgeRuleSource, KnowledgeRuleLink, KnowledgeRuleGap
    # 独立假账没有产品知识目录时，按项目随附 YAML 准备已知规则，之后全程只读。
    apply_catalog(db, load_default_catalog())
    db.commit()
    observed = (*_LEDGER, _PLAN, _PERIOD, KnowledgeRule, KnowledgeRuleSource, KnowledgeRuleLink, KnowledgeRuleGap)
    before = _snap(db, *observed)

    async def flow():
        async with _session(db, tmp_path) as call:
            for day, version in (('2026-10-31', 1), ('2026-11-22', 2)):
                query = dict(target_type='account', target_key='6601', domain='accounting', as_of=day)
                found = await call('search_knowledge_rules', query)
                rule, = [r for r in found['items'] if r['rule_id'] == 'ACC-GL-6601']
                detail = await call('get_knowledge_rule', dict(rule_id=rule['rule_id'], as_of=day))
                assert rule['version'] == detail['version'] == version
                assert detail['verification_status'] == 'verified' and detail['primary_source']['title']
                assert '管理费用' in detail['title'] and '销售费用' in detail['body']
                assert not {'paid', 'payment_id', 'expense_id', 'amount'} & detail.keys()
            gap = await call('search_knowledge_rules', {'q': '虚构门店十月房租已付证明'})
            assert gap['total'] == 0 and gap['gaps'] and not gap['items']
            assert (await call('get_knowledge_coverage', {'as_of':'2026-11-22'}))['ok']
            assert _snap(db, *observed) == before
            print('F: catalog 6601 v1/v2 + missing query + coverage; no plan, posting or rule changes')

    asyncio.run(flow())


def test_fresh_ledger_first_plan_and_switch(client, db, fresh_tables, tmp_path):
    """全新空账：先问有没有规则和计划，确认预计600只登记在甲账，重连不猜上次选项。"""
    from factories import ensure_default_account
    from models_knowledge import KnowledgeRule
    first_id = get_account_id()
    other_id = first_id + 7
    ensure_default_account(db, account_id=other_id, name='虚构另一门店', code='sample-other-shop')
    ledger = _snap(db, *_LEDGER)
    blank = _snap(db, _PLAN, _PERIOD, KnowledgeRule)
    assert not any(blank)
    facts = _facts('sample-first')

    async def choose(call, context, which):
        result = await call('set_current_account', {
            'account_id': which, 'instance_id': context['identity']['instance_id']})
        assert result['ok'] and result['current_account_id'] == which

    async def flow():
        async with _session(db, tmp_path, select_account=False) as call:
            context = await call('get_connection_context')
            assert context['current_account'] is None
            query = dict(target_type='account', target_key='6601', as_of='2026-10-31')
            unseeded = await call('search_knowledge_rules', query)
            assert unseeded['ok'] and not unseeded['items'] and unseeded['gaps']
            assert unseeded['gaps'][0]['status'] == 'missing'
            for name, args in ((_LIST, {}), (_CREATE, dict(facts, dry_run=True))):
                out = await call(name, args)
                assert not out['ok'] and out['error']['code'] == 'ACCOUNT_SELECTION_REQUIRED', out
            await choose(call, context, first_id)
            assert (await call(_LIST))['plans'] == []
            assert (await call(_GAPS, {'period': '2026-10'}))['result']['items'] == []
            preview = await call(_CREATE, dict(facts, dry_run=True))
            assert preview['ok'] and preview['dry_run'] and Decimal(preview['plan_amount']) == 600
            assert _snap(db, _PLAN, _PERIOD, KnowledgeRule) == blank and _snap(db, *_LEDGER) == ledger
            created = (await call(_CREATE, facts))['result']
            assert created['request_id'] == facts['request_id']
            assert db.get(_PLAN, created['id']).account_id == first_id
            assert _snap(db, *_LEDGER) == ledger
        async with _session(db, tmp_path, select_account=False) as call:
            context = await call('get_connection_context')
            assert context['current_account'] is None
            await choose(call, context, other_id)
            assert (await call(_LIST))['plans'] == []
            await choose(call, context, first_id)
            saved, = (await call(_LIST))['plans']
            assert saved['id'] == created['id'] and Decimal(str(saved['amount'])) == 600
            again = (await call(_CREATE, facts))['result']
            assert again['idempotent_replay'] and again['id'] == created['id']
            assert len(_snap(db, _PLAN)[0]) == 1 and _snap(db, *_LEDGER) == ledger
            print('F: empty unseeded ledger shows knowledge gap; only selected first store gets one 600 plan')

    asyncio.run(flow())


def test_ordinary_todo_defer_and_resume_not_marking_plan(client, db, fresh_tables, tmp_path):
    """“这张单子等我拿到发票再办”是普通待办明确暂缓；恢复不是费用付款。"""
    from models_todos import TodoDecision
    item = models.InvoiceIntake(account_id=get_account_id(), source='upload', status='pending',
                                original_filename='虚构待核资料.pdf')
    db.add(item)
    db.commit()
    observed = (*_LEDGER, _PLAN, _PERIOD, models.InvoiceIntake)
    before = _snap(db, *observed)
    key = f'intake:{item.id}'
    date_arg = dict(as_of='2026-10-31')

    async def read(call):
        todos = await call('get_business_todos', date_arg)
        assert '未登记不代表外部未办理' in todos['note']
        return next(x for x in todos['items'] if x['key'] == key)

    async def flow():
        async with _session(db, tmp_path) as call:
            task = await read(call)
            assert task['kind'] == 'missing_facts' and task['status'] == 'pending_confirmation'
            assert task['decision_revision'] == 0 and not _snap(db, TodoDecision)[0]
            defer = dict(**date_arg, key=key, expected_fingerprint=task['fingerprint'],
                         expected_revision=0, action='defer', reason='虚构店主明确表示：等发票到手再办')
            preview = await call('save_todo_decision', dict(defer, dry_run=True))
            assert preview['ok'] and preview['dry_run'] and not _snap(db, TodoDecision)[0]
            assert (await read(call))['status'] == 'pending_confirmation'
            await call('save_todo_decision', defer)
            saved = await read(call)
            assert saved['status'] == 'deferred' and saved['decision_revision'] == 1
            assert _snap(db, *observed) == before
        async with _session(db, tmp_path) as call:
            latest = await read(call)
            assert latest['status'] == 'deferred' and latest['decision_revision'] == 1
            duplicate = await call('save_todo_decision', defer)
            assert not duplicate['ok'] and duplicate['error']['code'] == 'TODO_STALE'
            assert len(_snap(db, TodoDecision)[0]) == 1
            resume = dict(**date_arg, key=key, expected_fingerprint=latest['fingerprint'],
                          expected_revision=latest['decision_revision'], action='resume',
                          reason='虚构店主明确恢复待办，尚待核对原件')
            await call('save_todo_decision', resume)
            resumed = await read(call)
            assert resumed['status'] == 'pending_confirmation' and resumed['decision_revision'] == 2
            assert [x['action'] for x in resumed['decision_history']] == ['defer', 'resume']
            assert _snap(db, *observed) == before
            print('F: ordinary evidence todo defer, stale replay refused, resume; 2 decisions only, no posting')

    asyncio.run(flow())


def test_first_launch_no_accounts_no_invented_plan(tmp_path):
    """全新临时工作区直接起产品 stdio，既没有已选账本也没有可选账本。"""
    import sqlite3

    async def flow():
        async with _session(None, tmp_path, select_account=False) as call:
            context = await call('get_connection_context')
            assert context['accounts'] == [] and context['current_account'] is None
            rules = await call('search_knowledge_rules', dict(target_type='account', target_key='6601'))
            assert not rules['items'] and rules['gaps']
            for operation, args in ((_LIST, {}), (_GAPS, {'period': '2026-10'}),
                                    (_CREATE, dict(_facts(), dry_run=True))):
                result = await call(operation, args)
                assert not result['ok'] and result['error']['code'] == 'ACCOUNT_SELECTION_REQUIRED'
                assert result['error']['data']['available_accounts'] == []
            print('F: first unconfigured app, no accounts; no silent selection, plan or charge')

    asyncio.run(flow())
    db_file = tmp_path / 'inventory.db'
    assert db_file.is_file()
    with sqlite3.connect(db_file.as_uri() + '?mode=ro', uri=True) as conn:
        for cls in (models.Account, _PLAN, _PERIOD, *_LEDGER):
            assert conn.execute(f'SELECT COUNT(*) FROM "{cls.__tablename__}"').fetchone() == (0,)
