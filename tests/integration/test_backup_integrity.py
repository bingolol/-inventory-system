"""备份只用独立测试库。重开归档后的原单、收付款、核销和凭证均可回查。"""
from contextlib import closing
from datetime import datetime
from pathlib import Path
import os
import sqlite3
from zipfile import ZipFile

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from database import verify_schema_matches_models
from models import BankAccount, BankTransaction, Payment, PurchaseOrder
from models_finance import AccountMove, AccountPartialReconcile
from routers import backup
from test_support.reconciliation_fixtures import _h
from tests.integration.test_independent_reconciliation_475 import _payment
from tests.integration.test_cash_serialization import _parallel, _setup

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _isolated(fresh_tables, tmp_path, monkeypatch, db):
    monkeypatch.setattr(backup, "DB_PATH", db.bind.url.database)
    for key in ("BACKUP_ROOT", "UPLOADS_DIR", "PDFS_DIR"):
        monkeypatch.setattr(backup, key, str(tmp_path / key))
    return tmp_path / "BACKUP_ROOT"


@pytest.mark.parametrize("source", ["missing", "empty"])
def test_no_success_or_new_file_when_source_invalid(client, tmp_path, monkeypatch, _isolated, source):
    src = tmp_path / "source.db"
    if source == "empty":
        with closing(sqlite3.connect(src)) as con:
            con.execute("CREATE TABLE unrelated(id INTEGER)")
    monkeypatch.setattr(backup, "DB_PATH", str(src))
    result = client.post("/api/backup/hot", headers=_h())
    assert result.status_code == 500, result.text
    assert src.exists() is (source == "empty")
    assert not list(_isolated.glob("*.zip"))
    assert str(src) not in result.text


def test_same_second_backups_restore_distinct_business_states(client, tmp_path, monkeypatch, _isolated):
    class FixedTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 6, 21, 12, 0, 0, tzinfo=tz)

    monkeypatch.setattr(backup, "datetime", FixedTime)
    bank, order = _setup(client)
    for directory in (backup.UPLOADS_DIR, backup.PDFS_DIR):
        Path(directory).mkdir()
        (Path(directory) / "sample.txt").write_text("虚构附件", encoding="utf8")
    first = client.post("/api/backup/hot", headers=_h())
    assert first.status_code == 200, first.text
    payment = _payment(client, order, bank, "40.00")
    second = client.post("/api/backup/hot", headers=_h())
    assert second.status_code == 200, second.text
    names = [r.json()["backup_file"] for r in (first, second)]
    assert len(set(names)) == 2, names
    listed = client.get("/api/backup/list", headers=_h())
    assert listed.status_code == 200 and {r["filename"] for r in listed.json()} == set(names)
    for index, name in enumerate(names):
        dest = tmp_path / f"restored-{index}.db"
        with ZipFile(_isolated / name) as archive:
            assert archive.testzip() is None
            assert set(archive.namelist()) == {"inventory.db", "uploads/sample.txt", "pdfs/sample.txt"}
            assert archive.read("uploads/sample.txt").decode() == "虚构附件"
            assert archive.read("pdfs/sample.txt").decode() == "虚构附件"
            dest.write_bytes(archive.read("inventory.db"))
        engine = create_engine(f"sqlite:///{dest}")
        try:
            verify_schema_matches_models(engine)
            with Session(engine) as restored:
                assert restored.get(PurchaseOrder, order).total_price_l1 == 100
                assert restored.get(BankAccount, bank).balance_l4 == (1000, 960)[index]
                assert restored.query(Payment).count() == index
                assert restored.query(BankTransaction).filter_by(source_type="payment").count() == index
                assert restored.query(AccountMove).filter_by(
                    source_type="payment", source_id=payment, state="posted").count() == index
                assert restored.query(AccountPartialReconcile).filter_by(amount_l2=40).count() == index
        finally:
            engine.dispose()


@pytest.mark.parametrize("failure", ["write", "crc"])
def test_archive_write_failure_keeps_previous_backup(client, monkeypatch, _isolated, failure):
    first = client.post("/api/backup/hot", headers=_h())
    assert first.status_code == 200, first.text
    original = _isolated / first.json()["backup_file"]
    before = original.read_bytes()

    def fail(*args, **kwargs):
        raise OSError("internal-disk-path")

    if failure == "write":
        monkeypatch.setattr(ZipFile, "write", fail)
    else:
        monkeypatch.setattr(ZipFile, "testzip", lambda archive: "inventory.db")
    failed = client.post("/api/backup/hot", headers=_h())
    assert failed.status_code == 500 and "internal-disk-path" not in failed.text
    assert list(_isolated.iterdir()) == [original]
    assert original.read_bytes() == before


def test_keep_latest_by_time_and_leave_unrelated_archive(client, monkeypatch, _isolated):
    monkeypatch.setattr(backup, "MAX_BACKUPS", 2)
    _isolated.mkdir()
    old = _isolated / "2026-W12_233000.zip"
    recent = _isolated / "2026-W12_070000.zip"
    other = _isolated / "000-other.zip"
    for i, path in enumerate((old, recent, other)):
        path.write_bytes(b"saved")
        os.utime(path, (1000 + i, 1000 + i))
    result = client.post("/api/backup/hot", headers=_h())
    assert result.status_code == 200, result.text
    current = _isolated / result.json()["backup_file"]
    assert set(_isolated.iterdir()) == {recent, other, current}
    assert other.read_bytes() == recent.read_bytes() == b"saved"
    assert client.get(f"/api/backup/download/{current.name}", headers=_h()).content == current.read_bytes()


def test_concurrent_snapshots_are_both_downloadable(client, _isolated):
    _setup(client)
    replies = _parallel(client, "/api/backup/hot", [None, None])
    assert [r.status_code for r in replies] == [200, 200], [r.text for r in replies]
    archives = {_isolated / r.json()["backup_file"] for r in replies}
    assert len(archives) == 2 and set(_isolated.iterdir()) == archives
    for path in archives:
        with ZipFile(path) as archive:
            assert archive.namelist() == ["inventory.db"]
            assert archive.testzip() is None
        download = client.get(f"/api/backup/download/{path.name}", headers=_h())
        assert download.status_code == 200 and download.content == path.read_bytes()
