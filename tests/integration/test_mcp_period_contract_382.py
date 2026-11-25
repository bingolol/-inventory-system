"""#382 MCP 月结属期与 PERIOD_CLOSED 文案必须与 HTTP 同源。"""
from datetime import date, datetime

import pytest

from errors import BusinessError, ErrorCode
from helpers import make_headers
from mcp_server import tools
from models_finance import AccountPeriod, Ledger
from services.accounting_periods import period_label

HEADERS = make_headers(operator="user")
PERIOD = "2026-07"


@pytest.fixture(autouse=True)
def _clean_db(fresh_tables):
    yield


@pytest.fixture
def closed_period(db):
    ledger = db.query(Ledger).filter(Ledger.code == "test").one()
    db.add(AccountPeriod(
        ledger_id=ledger.id,
        name=PERIOD,
        date_start=date(2026, 7, 1),
        date_end=date(2026, 7, 31),
        state="closed",
    ))
    db.commit()
    identity = tools.get_connection_context({})["identity"]
    tools.set_current_account({"account_id": 1, "instance_id": identity["instance_id"]})
    return db


@pytest.mark.parametrize("value", [
    date(2026, 7, 15),
    datetime(2026, 7, 15, 12, 30),
    "2026-07-15",
    "2026-07-15T12:30:00",
    "2026-07",
])
def test_period_label_accepts_all_supported_date_shapes(value):
    assert period_label(value) == PERIOD


def test_open_period_datetime_is_accepted_by_both_entries(client, db):
    bank = client.post("/api/bank-accounts", headers=HEADERS, json={
        "bank_name": "日期时间测试银行",
        "account_number": "DATETIME-322",
        "balance": 0,
    })
    assert bank.status_code == 200, bank.text
    bank_id = bank.json()["id"]
    identity = tools.get_connection_context({})["identity"]
    tools.set_current_account({"account_id": 1, "instance_id": identity["instance_id"]})
    payload = {
        "entry_type": "interest_income",
        "amount": 1.0,
        "transaction_date": "2026-07-15T12:30:00",
        "bank_account_id": bank_id,
    }
    http_response = client.post("/api/bank/entry", headers=HEADERS, json=payload)
    mcp_result = tools.create_bank_entry(payload)
    assert http_response.status_code == 200, http_response.text
    assert mcp_result["ok"] is True, mcp_result


@pytest.mark.parametrize("business_date", [
    "2026-07-15",
    "2026-07-15T12:30:00",
    "2026-07-01",
])
def test_http_and_mcp_closed_period_error_is_identical(client, closed_period, business_date):
    payload = {
        "entry_type": "bank_fee",
        "amount": 10.0,
        "transaction_date": business_date,
        "description": "期间文案一致性",
    }
    http_response = client.post("/api/bank/entry", headers=HEADERS, json=payload)
    with pytest.raises(BusinessError) as caught:
        tools.create_bank_entry(payload)

    http_error = http_response.json()["error"]
    assert http_response.status_code == 409, http_response.text
    assert http_error["code"] == ErrorCode.PERIOD_CLOSED.value
    assert caught.value.code is ErrorCode.PERIOD_CLOSED
    assert http_error["data"]["period"] == caught.value.data["period"] == PERIOD
    assert http_error["data"] == caught.value.data
    assert http_error["message"] == caught.value.message
