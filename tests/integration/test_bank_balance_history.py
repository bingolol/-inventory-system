"""银行历史逐笔余额：读侧统一计算的验收判据（#333）。

七条分开钉，互不顶替：
①正序录入与倒序补录的日终余额一致，旧缓存故意设错也不影响计算值；
②真实账套那笔 0.01 利息与 21836 收款的银行原文余额可复现；
③全量、分页、换页大小、倒序显示，同一笔的计算余额不随页面变化；
④原笔与镜像、跨期冲红、重复冲红、撤销重录都按资金事件视图各算一次；
⑤无依据不猜 0，已知非零起点用正确，多银行账户与多账套不串数；
⑥依据自身不平与多依据冲突显式标未知，HTTP 层可见；
⑦计算不改 L1 金额、业务日期、凭证张数与账户当前净余额。
"""
import uuid
from datetime import datetime
from decimal import Decimal

import pytest

import models
import models_bank
from enums import BankBalanceStatus
from operation_result import EntityType


def _bank(client, name="虚构银行"):
    r = client.post("/api/bank-accounts", json={
        "bank_name": name, "account_number": f"6222{uuid.uuid4().hex[:8]}", "balance": 0,
    })
    assert r.status_code == 200, r.text
    return r.json()["id"]


def _statement(client, bank_id, *, closing=None, opening=None,
               start="2025-12-18", end="2025-12-18", confirmed=True,
               source="screenshot", detail="虚构银行明细.jpg sha256=0000", lines=None):
    return client.post("/api/bank/statement", json={
        "bank_account_id": bank_id, "period_start": start, "period_end": end,
        "opening_balance": opening, "closing_balance": closing,
        "basis_source_type": source, "basis_source_detail": detail,
        "basis_confirmed": confirmed, "lines": lines or [],
    })


def _tx(client, bank_id, kind, amount, date, ref=""):
    r = client.post("/api/bank-transactions", json={
        "bank_account_id": bank_id, "transaction_type": kind, "amount": amount,
        "transaction_date": date, "reference_no": ref,
    })
    assert r.status_code == 200, r.text
    return r.json()


def _list(client, bank_id, **params):
    r = client.get("/api/bank-transactions",
                   params={"bank_account_id": bank_id, **params})
    assert r.status_code == 200, r.text
    return r.json()


def _by_id(payload):
    return {row["id"]: row for row in payload["items"]}


def _seed_tx(db, bank_id, kind, amount, date, cached_balance, *, account_id=1,
             created_at=None, source_type=None, source_id=None):
    """直接落一行流水，缓存余额故意给与事实不符的值。

    balance_after_l4 受不可变触发器保护不能 UPDATE，所以在 INSERT 时就写错值；
    不摘触发器、不改真相源列。
    """
    tx = models.BankTransaction(
        account_id=account_id, bank_account_id=bank_id, transaction_type=kind,
        amount_l1=Decimal(str(amount)), balance_after_l4=Decimal(str(cached_balance)),
        transaction_date_l1=datetime.fromisoformat(date), description="夹具流水",
        reference_no="", flow_category_l2="operating", is_reversed=False,
        source_type=source_type, source_id=source_id,
    )
    if created_at is not None:
        tx.created_at = created_at
    db.add(tx)
    db.commit()
    return tx.id


@pytest.fixture(autouse=True)
def _account_header(client):
    client.headers["X-Account-ID"] = "1"
    client.headers["X-Operator"] = "user"
    yield
    client.headers["X-Account-ID"] = "1"


class TestOrderAndStaleCache:
    """①正序与倒序补录日终一致；旧缓存设错不影响计算值。"""

    def test_forward_and_backfill_order_give_same_day_end_balance(self, client, db):
        forward = _bank(client, "正序户")
        backfill = _bank(client, "倒序补录户")
        for bank_id in (forward, backfill):
            assert _statement(client, bank_id, closing="2000.00").status_code == 200

        events = [("inflow", 500, "2025-12-18"), ("inflow", 1500, "2025-12-18"),
                  ("inflow", 0.01, "2025-12-21"), ("outflow", 22.80, "2025-12-24"),
                  ("outflow", 50, "2025-12-24")]
        for kind, amount, date in events:
            _tx(client, forward, kind, amount, date)
        # 倒序补录：交易日期从晚到早落库，缓存按录入顺序算成完全不符的值。
        # 走 ORM 落行是因为写入侧透支校验读的是账户缓存，倒序补录支出会被误拦
        # （引擎改造不在本票射程，另立票）；本条钉的是读侧与录入顺序、缓存无关。
        for offset, (kind, amount, date) in enumerate(reversed(events)):
            _seed_tx(db, backfill, kind, amount, f"{date}T00:00:00", "99999.99",
                     created_at=datetime(2026, 11, 14, 12, 0, offset))

        def day_end(bank_id):
            rows = _list(client, bank_id, page_size=100)["items"]
            out = {}
            for row in rows:
                day = row["transaction_date"][:10]
                # 列表是倒序，每天第一次出现的就是该日日终
                out.setdefault(day, row["balance_after"])
            return out

        assert day_end(forward) == day_end(backfill)
        assert day_end(forward) == {
            "2025-12-18": "2000.00", "2025-12-21": "2000.01", "2025-12-24": "1927.21",
        }

    def test_stale_cache_written_wrong_does_not_leak_into_response(self, client, db):
        bank_id = _bank(client)
        assert _statement(client, bank_id, closing="2000.00").status_code == 200
        # 12-18 两笔在锚点当日，12-21 是后来补录的：缓存按录入顺序算成了 37636.01
        first = _seed_tx(db, bank_id, "inflow", 500, "2025-12-18T10:27:47", "500.00",
                         created_at=datetime(2026, 11, 14, 12, 28, 49, 552561))
        second = _seed_tx(db, bank_id, "inflow", 1500, "2025-12-18T10:27:47", "2000.00",
                          created_at=datetime(2026, 11, 14, 12, 28, 49, 601598))
        late = _seed_tx(db, bank_id, "inflow", 0.01, "2025-12-21T00:00:00", "37636.01",
                        created_at=datetime(2026, 11, 14, 12, 28, 49, 872741))

        rows = _by_id(_list(client, bank_id))
        assert rows[first]["balance_after"] == "500.00"
        assert rows[second]["balance_after"] == "2000.00"
        assert rows[late]["balance_after"] == "2000.01", "补录的历史流水不得沿用录入顺序缓存"
        assert rows[late]["balance_status"] == BankBalanceStatus.COMPUTED
        # 缓存原样保留作原状态记录，没有被读侧改写
        db.expire_all()
        assert Decimal(str(db.get(models.BankTransaction, late).balance_after_l4)) == Decimal("37636.01")

    def test_same_instant_tie_broken_by_created_at_not_by_id(self, client, db):
        """同一交易时点、录入时间与账内编号顺序相反时，按录入时间定先后。"""
        bank_id = _bank(client)
        assert _statement(client, bank_id, closing="2000.00").status_code == 200
        # 先插的那笔（编号小）录入时间反而晚：银行原文顺序是先 500 后 1500
        later_created = _seed_tx(db, bank_id, "inflow", 1500, "2025-12-18T10:27:47", "9999.00",
                                 created_at=datetime(2026, 11, 14, 12, 28, 49, 601598))
        earlier_created = _seed_tx(db, bank_id, "inflow", 500, "2025-12-18T10:27:47", "9999.00",
                                   created_at=datetime(2026, 11, 14, 12, 28, 49, 552561))
        assert later_created < earlier_created, "夹具前提：编号顺序与录入时间顺序相反"

        rows = _by_id(_list(client, bank_id))
        assert rows[earlier_created]["balance_after"] == "500.00"
        assert rows[later_created]["balance_after"] == "2000.00"
        assert "录入时间" in rows[earlier_created]["balance_order_basis"]
        assert "不是银行原文的交易序号" in rows[earlier_created]["balance_order_basis"]


class TestRealLedgerScenario:
    """②真实账套那两笔的银行原文余额可复现（金额与日期取自只读核对证据）。"""

    def test_interest_and_large_receipt_match_bank_screenshot(self, client, db):
        bank_id = _bank(client, "虚构农行")
        assert _statement(client, bank_id, closing="2000.00",
                          detail="银行明细_20251218两笔收款.jpg sha256=5f8590d8").status_code == 200
        events = [
            ("inflow", 500, "2025-12-18T10:27:47"), ("inflow", 1500, "2025-12-18T10:27:47"),
            ("inflow", 1000, "2026-02-05T00:00:00"), ("inflow", 5000, "2026-02-05T00:00:00"),
            ("inflow", 1800, "2026-05-20T00:00:00"), ("inflow", 1200, "2026-05-20T00:00:00"),
            ("inflow", 2400, "2026-05-20T00:00:00"), ("inflow", 21836, "2026-06-26T00:00:00"),
            ("inflow", 2400, "2026-09-17T00:00:00"),
            # 利息与扣费是后来补录的，交易日期早于上面多笔
            ("inflow", 0.01, "2025-12-21T00:00:00"), ("outflow", 22.80, "2025-12-24T00:00:00"),
            ("outflow", 50, "2025-12-24T00:00:00"), ("outflow", 150, "2026-01-24T00:00:00"),
            ("inflow", 0.60, "2026-03-21T00:00:00"), ("inflow", 1.23, "2026-06-21T00:00:00"),
            ("inflow", 4.34, "2026-09-21T00:00:00"),
        ]
        ids = {}
        for kind, amount, date in events:
            row = _tx(client, bank_id, kind, amount, date)
            ids[(date[:10], str(amount))] = row["id"]

        rows = _by_id(_list(client, bank_id, page_size=100))
        assert rows[ids[("2025-12-21", "0.01")]]["balance_after"] == "2000.01"
        assert rows[ids[("2026-06-26", "21836")]]["balance_after"] == "35015.04"
        assert rows[ids[("2026-09-21", "4.34")]]["balance_after"] == "37419.38"
        # 七个总账截点对应的日终余额
        day_end = {}
        for row in _list(client, bank_id, page_size=100)["items"]:
            day_end.setdefault(row["transaction_date"][:10], row["balance_after"])
        assert day_end["2025-12-24"] == "1927.21"
        assert day_end["2026-01-24"] == "1777.21"
        assert day_end["2026-02-05"] == "7777.21"
        assert day_end["2026-03-21"] == "7777.81"
        assert day_end["2026-05-20"] == "13177.81"
        assert day_end["2026-06-26"] == "35015.04"
        assert day_end["2026-09-21"] == "37419.38"


class TestPaginationInvariance:
    """③同一笔的计算余额不随页码、页大小或显示顺序变化。"""

    def test_balance_stable_across_pages_and_page_sizes(self, client):
        bank_id = _bank(client)
        assert _statement(client, bank_id, closing="1000.00",
                          start="2026-01-31", end="2026-01-31").status_code == 200
        for day in range(1, 12):
            _tx(client, bank_id, "inflow", 100, f"2026-02-{day:02d}")

        full = _by_id(_list(client, bank_id, page_size=100))
        assert len(full) == 11
        for page_size in (1, 2, 3, 5, 100):
            seen = {}
            page = 1
            while True:
                payload = _list(client, bank_id, page=page, page_size=page_size)
                for row in payload["items"]:
                    assert row["id"] not in seen, "分页不得重复发同一笔"
                    seen[row["id"]] = row["balance_after"]
                if len(seen) >= payload["total"]:
                    break
                page += 1
            assert len(seen) == 11
            for tx_id, balance in seen.items():
                assert balance == full[tx_id]["balance_after"], \
                    f"页大小 {page_size} 下 #{tx_id} 的余额随页面变了"

    def test_list_is_reverse_of_accumulation_order(self, client):
        bank_id = _bank(client)
        assert _statement(client, bank_id, closing="0.00",
                          start="2026-01-01", end="2026-01-01").status_code == 200
        for day in (1, 2, 3):
            _tx(client, bank_id, "inflow", 100, f"2026-02-{day:02d}")
        rows = _list(client, bank_id)["items"]
        assert [r["transaction_date"][:10] for r in rows] == ["2026-02-03", "2026-02-02", "2026-02-01"]
        # 倒序显示时余额逐行递减，且每行等于上一行加本笔发生额
        assert [r["balance_after"] for r in rows] == ["300.00", "200.00", "100.00"]


class TestReversalEventView:
    """④原笔与镜像各算一次；只过滤 is_reversed 会重复扣减。"""

    def test_original_and_mirror_both_counted_once(self, client, db):
        bank_id = _bank(client)
        assert _statement(client, bank_id, closing="1000.00",
                          start="2026-06-30", end="2026-06-30").status_code == 200
        original = _tx(client, bank_id, "inflow", 100, "2026-07-01", ref="REV-1")
        assert client.post(f"/api/bank-transactions/{original['id']}/reverse").status_code == 200

        payload = _list(client, bank_id, page_size=100)
        rows = _by_id(payload)
        mirror = db.query(models.BankTransaction).filter(
            models.BankTransaction.source_type == EntityType.REVERSAL.value,
            models.BankTransaction.source_id == original["id"],
        ).one()
        assert mirror.id in rows, "镜像必须出现在列表里，不能被过滤掉"
        assert rows[original["id"]]["is_reversed"] is True
        assert rows[original["id"]]["balance_after"] == "1100.00"
        assert rows[mirror.id]["balance_after"] == "1000.00", "镜像按自己的业务日期把余额冲回"
        assert payload["total"] == 2

        # 反证：若按「只留未冲红」过滤，原笔被剔掉而镜像留下，余额会少 100
        kept = [r for r in payload["items"] if not r["is_reversed"]]
        assert len(kept) == 1
        assert kept[0]["balance_after"] == "1000.00"
        assert kept[0]["id"] == mirror.id

    def test_cross_period_reversal_uses_its_own_business_date(self, client, db):
        from commands.reversal_ops import reverse_bank_transaction

        bank_id = _bank(client)
        assert _statement(client, bank_id, closing="1000.00",
                          start="2026-06-30", end="2026-06-30").status_code == 200
        original = _tx(client, bank_id, "inflow", 100, "2026-07-01")
        # 跨期冲红：镜像落在 8 月，不改原笔的 7 月日期
        reverse_bank_transaction(db, 1, original["id"], date=datetime(2026, 8, 5))
        db.commit()

        rows = _list(client, bank_id, page_size=100)["items"]
        by_day = {r["transaction_date"][:10]: r["balance_after"] for r in rows}
        assert by_day["2026-07-01"] == "1100.00"
        assert by_day["2026-08-05"] == "1000.00"
        assert len(rows) == 2

    def test_repeat_reverse_does_not_double_count(self, client):
        bank_id = _bank(client)
        assert _statement(client, bank_id, closing="1000.00",
                          start="2026-06-30", end="2026-06-30").status_code == 200
        original = _tx(client, bank_id, "inflow", 100, "2026-07-01")
        assert client.post(f"/api/bank-transactions/{original['id']}/reverse").status_code == 200
        first = _list(client, bank_id, page_size=100)
        assert client.post(f"/api/bank-transactions/{original['id']}/reverse").status_code == 200
        second = _list(client, bank_id, page_size=100)
        assert second["total"] == first["total"] == 2
        assert _by_id(second) == _by_id(first)

    def test_reverse_then_rerecord_same_reference_keeps_both_events(self, client):
        bank_id = _bank(client)
        assert _statement(client, bank_id, closing="1000.00",
                          start="2026-06-30", end="2026-06-30").status_code == 200
        original = _tx(client, bank_id, "inflow", 100, "2026-07-01", ref="SAME-REF")
        assert client.post(f"/api/bank-transactions/{original['id']}/reverse").status_code == 200
        again = _tx(client, bank_id, "inflow", 100, "2026-07-02", ref="SAME-REF")

        rows = _by_id(_list(client, bank_id, page_size=100))
        assert len(rows) == 3
        assert rows[original["id"]]["balance_after"] == "1100.00"
        assert rows[again["id"]]["balance_after"] == "1100.00"
        mirror = [r for r in rows.values() if r["related_entity_type"] == EntityType.REVERSAL.value]
        assert len(mirror) == 1
        assert mirror[0]["balance_after"] == "1000.00"


class TestBasisAndIsolation:
    """⑤无依据不猜 0；非零起点用正确；多账户与多账套不串数。"""

    def test_no_basis_is_explicit_unknown_not_zero(self, client):
        bank_id = _bank(client)
        row = _tx(client, bank_id, "inflow", 100, "2026-07-01")
        assert row["balance_after"] is None
        assert row["balance_status"] == BankBalanceStatus.NO_BASIS
        assert row["balance_basis"] is None
        listed = _list(client, bank_id)["items"][0]
        assert listed["balance_after"] is None
        assert listed["balance_status"] == BankBalanceStatus.NO_BASIS

    def test_unconfirmed_or_basisless_statement_is_not_an_anchor(self, client):
        bank_id = _bank(client)
        _tx(client, bank_id, "inflow", 100, "2026-07-01")
        # 已录金额但未核对确认 → 不当锚点
        assert _statement(client, bank_id, closing="1000.00", confirmed=False).status_code == 200
        assert _list(client, bank_id)["items"][0]["balance_status"] == BankBalanceStatus.NO_BASIS
        # 依据正文为空 → 命令层直接拒收
        bad = _statement(client, bank_id, closing="2000.00", start="2026-07-31", end="2026-07-31",
                         detail="   ")
        assert bad.status_code == 422, bad.text

    def test_both_ends_missing_is_rejected_not_zero(self, client):
        bank_id = _bank(client)
        r = _statement(client, bank_id, closing=None, opening=None)
        assert r.status_code == 422, r.text
        assert "TRUTH_SOURCE_FIELD_MISSING" in r.text
        # 只给一端合法：银行只给了期末
        assert _statement(client, bank_id, closing="1000.00").status_code == 200

    def test_nonzero_opening_anchor_used_as_given(self, client):
        bank_id = _bank(client)
        assert _statement(client, bank_id, opening="5000.00",
                          start="2026-07-01", end="2026-07-31").status_code == 200
        _tx(client, bank_id, "inflow", 100, "2026-07-05")
        _tx(client, bank_id, "outflow", 30, "2026-07-06")
        rows = _list(client, bank_id, page_size=100)["items"]
        assert [r["balance_after"] for r in rows] == ["5070.00", "5100.00"]
        assert rows[0]["balance_basis"]["kind"] == "opening"
        assert rows[0]["balance_basis"]["amount"] == "5000.00"

    def test_two_bank_accounts_do_not_share_basis(self, client):
        first = _bank(client, "甲户")
        second = _bank(client, "乙户")
        assert _statement(client, first, closing="1000.00").status_code == 200
        _tx(client, first, "inflow", 100, "2026-07-01")
        _tx(client, second, "inflow", 100, "2026-07-01")

        assert _list(client, first)["items"][0]["balance_after"] == "1100.00"
        # 乙户没有自己的依据 → 显式未知，不借用甲户的 1000
        row = _list(client, second)["items"][0]
        assert row["balance_after"] is None
        assert row["balance_status"] == BankBalanceStatus.NO_BASIS

        assert _statement(client, second, closing="7000.00").status_code == 200
        assert _list(client, second)["items"][0]["balance_after"] == "7100.00"
        assert _list(client, first)["items"][0]["balance_after"] == "1100.00"

    def test_two_ledgers_do_not_share_basis(self, client, db):
        other = models.Account(name="另一账套", code=f"B{uuid.uuid4().hex[:4]}",
                               taxpayer_type_l3="general", type="company",
                               urban_tax_rate_tier_l3="city")
        db.add(other)
        db.commit()
        other_id = other.id

        bank_id = _bank(client)
        assert _statement(client, bank_id, closing="1000.00").status_code == 200
        _tx(client, bank_id, "inflow", 100, "2026-07-01")

        client.headers["X-Account-ID"] = str(other_id)
        other_bank = _bank(client, "另一账套银行")
        _tx(client, other_bank, "inflow", 100, "2026-07-01")
        row = _list(client, other_bank)["items"][0]
        assert row["balance_after"] is None, "另一账套不得借用本账套的余额依据"
        assert row["balance_status"] == BankBalanceStatus.NO_BASIS

        client.headers["X-Account-ID"] = "1"
        assert _list(client, bank_id)["items"][0]["balance_after"] == "1100.00"


class TestUnknownStatesOverHttp:
    """⑥依据自身不平与多依据冲突在 HTTP 层显式可见。"""

    def test_inconsistent_statement_is_reported_not_used(self, client):
        bank_id = _bank(client)
        _tx(client, bank_id, "inflow", 100, "2026-07-01")
        # 期初 1000 + 逐行 100 ≠ 期末 1500：依据自身不平
        r = _statement(client, bank_id, opening="1000.00", closing="1500.00",
                       start="2026-07-01", end="2026-07-31",
                       lines=[{"transaction_date": "2026-07-01", "amount": 100,
                               "description": "收款"}])
        assert r.status_code == 200, r.text
        row = _list(client, bank_id)["items"][0]
        assert row["balance_after"] is None
        assert row["balance_status"] == BankBalanceStatus.BASIS_INCONSISTENT

    def test_conflicting_anchors_are_reported_not_auto_picked(self, client):
        bank_id = _bank(client)
        _tx(client, bank_id, "inflow", 100, "2026-07-01")
        assert _statement(client, bank_id, closing="1000.00",
                          start="2026-06-30", end="2026-06-30").status_code == 200
        # 第二个观察点与账内流水推不出同一个值 → 冲突，不自动选一个
        assert _statement(client, bank_id, closing="9999.00",
                          start="2026-07-31", end="2026-07-31").status_code == 200
        row = _list(client, bank_id)["items"][0]
        assert row["balance_after"] is None
        assert row["balance_status"] == BankBalanceStatus.BASIS_CONFLICT

    def test_agreeing_anchors_still_compute(self, client):
        bank_id = _bank(client)
        _tx(client, bank_id, "inflow", 100, "2026-07-01")
        assert _statement(client, bank_id, closing="1000.00",
                          start="2026-06-30", end="2026-06-30").status_code == 200
        assert _statement(client, bank_id, closing="1100.00",
                          start="2026-07-31", end="2026-07-31").status_code == 200
        row = _list(client, bank_id)["items"][0]
        assert row["balance_after"] == "1100.00"
        assert row["balance_status"] == BankBalanceStatus.COMPUTED


class TestNoSideEffects:
    """⑦计算与依据录入不改 L1 金额、业务日期、凭证张数与账户净余额。"""

    def test_computation_and_basis_import_leave_facts_untouched(self, client, db):
        bank_id = _bank(client)
        _tx(client, bank_id, "inflow", 100, "2026-07-01")
        _tx(client, bank_id, "outflow", 30, "2026-07-02")

        def snapshot():
            txs = db.query(models.BankTransaction).filter(
                models.BankTransaction.bank_account_id == bank_id).order_by(
                models.BankTransaction.id).all()
            return (
                [(t.id, str(t.amount_l1), t.transaction_date_l1.isoformat(),
                  t.transaction_type, str(t.balance_after_l4)) for t in txs],
                str(db.get(models.BankAccount, bank_id).balance_l4),
                db.query(models.AccountMove).count(),
            )

        db.expire_all()
        before = snapshot()
        assert _statement(client, bank_id, closing="1000.00",
                          start="2026-06-30", end="2026-06-30").status_code == 200
        for page_size in (1, 2, 100):
            _list(client, bank_id, page_size=page_size)
        db.expire_all()
        after = snapshot()
        assert after == before, "读侧计算与依据录入不得改动流水事实、账户净余额或凭证张数"
        assert after[1] == "70.00"
        assert after[2] == 0, "本夹具只录流水与对账单，不应产生凭证"

    def test_basis_import_is_audited_with_source_and_confirmer(self, client, db):
        bank_id = _bank(client)
        detail = "虚构银行明细.jpg sha256=abcd 2025-12-18 日终 2000"
        r = _statement(client, bank_id, closing="2000.00", detail=detail)
        assert r.status_code == 200, r.text
        stmt_id = r.json()["id"]
        stmt = db.get(models_bank.BankStatement, stmt_id)
        assert stmt.bank_account_id == bank_id
        assert stmt.basis_source_type == "screenshot"
        assert stmt.basis_source_detail == detail
        assert stmt.basis_confirmed is True
        # 操作人由鉴权身份带入，不是请求头里随便写的一个名字
        assert stmt.operator
        logs = db.query(models.OperationLog).filter(
            models.OperationLog.entity_type == "bank_statement",
            models.OperationLog.entity_id == stmt_id,
        ).all()
        assert len(logs) == 1
        assert logs[0].operator == stmt.operator
        assert detail in logs[0].detail
        assert "网页截图" in logs[0].detail
