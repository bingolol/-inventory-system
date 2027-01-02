"""Actual HTTP proofs: no stale member or session authorization may post an old attempt."""
from decimal import Decimal
import pytest
from sqlalchemy import update
import models
from models_facts import PendingNoInvoiceAttempt
from test_support.auth import ensure_test_user
from tests.integration.test_attempt_lifecycle_recovery import BASE, ok, setup_sale, facts, confirmation

pytestmark = pytest.mark.integration

def member_setup(client, db):
    aid, _, admin, sale = setup_sale(client,db)
    password="synthetic-audit-member-password"
    member=ensure_test_user(db, username="blind-audit-member",password=password,role="user")
    endpoint=f"/api/accounts/{aid}/members"
    ok(client.post(endpoint,headers=admin,json={"user_id":member.id}))
    def login():
        token=ok(client.post("/api/auth/login",json={"username":member.username,"password":password}))["access_token"]
        return {"Authorization":"Bearer "+token}
    def bind(auth):
        row=next(x for x in ok(client.get("/api/accounts",headers=auth)) if x["id"]==aid)
        return {**auth,"X-Account-ID":str(aid),"X-Ledger-UID":row["ledger_uid"],
                "X-Ledger-Revision":str(row["lifecycle_revision"]),"X-Ledger-Grant":row["membership_generation"]}
    return aid,admin,sale,member.id,endpoint,login,bind

def test_regranted_member_cannot_auto_execute_old_unreviewed_attempt(client,db,fresh_tables):
    aid,admin,sale,uid,endpoint,login,bind=member_setup(client,db)
    auth=login()
    old=bind(auth)
    attempt=ok(client.post(BASE,headers=old,json=sale))["attempt"]
    path=BASE+"/"+attempt["attempt_id"]+"/execute"
    assert facts(db,aid)==([],[])
    row=db.get(PendingNoInvoiceAttempt,attempt["attempt_id"])
    assert row.membership_generation==old["X-Ledger-Grant"]
    ok(client.delete(f"{endpoint}/{uid}",headers=admin))
    denied=client.post(path,headers=old)
    assert denied.status_code==403,denied.text
    ok(client.post(endpoint,headers=admin,json={"user_id":uid}))
    fresh=bind(auth)
    assert fresh["X-Ledger-Grant"]!=old["X-Ledger-Grant"]
    assert fresh["X-Ledger-Revision"]==old["X-Ledger-Revision"]
    stale=client.post(path,headers=old)
    assert stale.status_code==409,stale.text
    reviewed=ok(client.get(BASE,headers=fresh))["attempt"]
    result=client.post(path,headers=fresh) # no reconfirm, no review digest
    orders,moves=facts(db,aid)
    assert reviewed["scope_state"]=="membership_changed"
    assert reviewed["requires_reauthorization"] and reviewed["can_discard_not_recorded"]
    assert reviewed["review_fingerprint"]!=attempt["review_fingerprint"]
    assert result.status_code==422 and not orders and not moves
    # Neither a stale digest nor a genuinely fresh review can revive execution.
    assert client.post(path,headers=fresh,params=confirmation(reviewed)).status_code==422
    control=path.removesuffix("/execute")
    assert client.delete(control,headers=fresh,params=confirmation(attempt,"discard_not_recorded")).status_code==422
    ok(client.delete(control,headers=fresh,params=confirmation(reviewed,"discard_not_recorded")))
    assert facts(db,aid)==([],[])
    log=db.query(models.OperationLog).filter_by(account_id=aid,operation="resolve_business_attempt").one().business_source
    assert log["source_membership_generation"]==old["X-Ledger-Grant"]
    assert log["reviewed_membership_generation"]==fresh["X-Ledger-Grant"]
    assert log["unrecorded_verified"] is True
    # The user may explicitly prepare a new sale under the new grant.
    sale["items"][0]["gross_unit_price"]="188.00"
    new=ok(client.post(BASE,headers=fresh,json=sale))["attempt"]
    assert new["attempt_id"]!=attempt["attempt_id"] and new["scope_state"]=="current"
    newpath=BASE+"/"+new["attempt_id"]+"/execute"
    first=ok(client.post(newpath,headers=fresh)); replay=ok(client.post(newpath,headers=fresh))
    assert not first["replay"] and replay["replay"]
    orders,moves=facts(db,aid)
    assert len(orders)==len(moves)==1 and orders[0].total_price_l1==Decimal("188.00")

def test_old_session_review_confirmation_cannot_reauthorize_new_session(client,db,fresh_tables):
    aid,_,sale,_,_,login,bind=member_setup(client,db)
    one=login()
    initial=ok(client.post(BASE,headers=bind(one),json=sale))["attempt"]
    path=BASE+"/"+initial["attempt_id"]+"/execute"
    ok(client.post("/api/auth/logout",headers=one))
    two=login()
    h2=bind(two)
    old_review=ok(client.get(BASE,headers=h2))["attempt"]
    assert old_review["scope_state"]=="session_changed"
    assert client.post(path,headers=h2).status_code>=400
    # An operator accepted the old review but the action was never delivered.
    # New browser session must be bound to a genuinely fresh review.
    old_confirmation=confirmation(old_review)
    ok(client.post("/api/auth/logout",headers=two))
    assert client.post(path,headers=h2,params=old_confirmation).status_code==401
    three=login()
    h3=bind(three)
    new_review=ok(client.get(BASE,headers=h3))["attempt"]
    assert client.post(path,headers=h3).status_code>=400
    result=client.post(path,headers=h3,params=old_confirmation)
    orders,moves=facts(db,aid)
    assert old_review["review_fingerprint"]!=new_review["review_fingerprint"]
    assert result.status_code==422 and not orders and not moves
    first=ok(client.post(path,headers=h3,params=confirmation(new_review)))
    assert not first["replay"]
    replay=ok(client.post(path,headers=h3,params=confirmation(new_review)))
    assert replay["replay"] and replay["attempt"]["receipt"]==first["attempt"]["receipt"]
    orders,moves=facts(db,aid)
    assert len(orders)==len(moves)==1 and orders[0].total_price_l1==Decimal("100.00")


def test_legacy_unverified_grant_only_safe_resolution_never_guessed(client,db,fresh_tables):
    aid,_,sale,_,_,login,bind=member_setup(client,db)
    h=bind(login())
    original=ok(client.post(BASE,headers=h,json=sale))["attempt"]
    identity=original["attempt_id"]
    # Test-only construction of the old-version row: no prior grant proof.
    db.execute(update(PendingNoInvoiceAttempt).where(PendingNoInvoiceAttempt.attempt_id==identity)
               .values(membership_generation=None))
    db.commit()
    path=BASE+"/"+identity
    reviewed=ok(client.get(BASE,headers=h))["attempt"]
    assert reviewed["scope_state"]=="membership_unverified"
    assert reviewed["requires_reauthorization"] and reviewed["can_discard_not_recorded"]
    assert reviewed["review_fingerprint"]!=original["review_fingerprint"]
    assert client.post(path+"/execute",headers=h,params=confirmation(reviewed)).status_code==422
    assert db.get(PendingNoInvoiceAttempt,identity).membership_generation is None
    assert client.delete(path,headers=h,params=confirmation(original,"discard_not_recorded")).status_code==422
    ok(client.delete(path,headers=h,params=confirmation(reviewed,"discard_not_recorded")))
    assert facts(db,aid)==([],[])
    log=db.query(models.OperationLog).filter_by(account_id=aid,operation="resolve_business_attempt").one().business_source
    assert log["source_membership_generation"] is None
    assert log["reviewed_membership_generation"]==h["X-Ledger-Grant"]


def test_additive_migration_does_not_backfill_old_grant(tmp_path):
    from sqlalchemy import create_engine
    from sqlalchemy.schema import CreateTable
    from database import Base
    from migrations import auto_migrate
    engine=create_engine("sqlite:///"+str(tmp_path/"old-attempt-only.sqlite"))
    try:
        ddl=str(CreateTable(PendingNoInvoiceAttempt.__table__).compile(dialect=engine.dialect))
        assert "membership_generation" in ddl
        legacy="\n".join(line for line in ddl.splitlines() if "membership_generation" not in line)
        with engine.begin() as conn:
            conn.exec_driver_sql(legacy)
            conn.exec_driver_sql("""INSERT INTO pending_no_invoice_attempts
               (attempt_id,workspace_id,ledger_uid,user_id,account_id,entry,request_key,created_at)
               VALUES ('old-id','old-workspace','old-ledger',1,1,'sale','old-request','2026-08-02 00:00:00')""")
        auto_migrate.run(engine,Base)
        with engine.connect() as conn:
            row=conn.exec_driver_sql("SELECT attempt_id,request_key,membership_generation FROM pending_no_invoice_attempts").one()
            assert tuple(row)==("old-id","old-request",None)
    finally:
        engine.dispose()


def test_regranted_member_can_acknowledge_real_original_but_not_discard(client,db,fresh_tables):
    aid,admin,sale,uid,endpoint,login,bind=member_setup(client,db)
    auth=login(); old=bind(auth)
    original=ok(client.post(BASE,headers=old,json=sale))["attempt"]
    path=BASE+"/"+original["attempt_id"]
    posted=ok(client.post(path+"/execute",headers=old))["attempt"]["receipt"]
    orders,moves=facts(db,aid)
    ids=(orders[0].id,moves[0].id)
    ok(client.delete(f"{endpoint}/{uid}",headers=admin))
    ok(client.post(endpoint,headers=admin,json={"user_id":uid}))
    fresh=bind(auth)
    reviewed=ok(client.get(BASE,headers=fresh))["attempt"]
    assert reviewed["scope_state"]=="membership_changed" and reviewed["state"]=="committed"
    assert reviewed["receipt"]==posted
    # The already committed request returns only its original result;
    # authorization changes do not authorize a second posting.
    replay=ok(client.post(path+"/execute",headers=fresh))
    assert replay["replay"] and replay["attempt"]["receipt"]==posted
    assert client.delete(path,headers=fresh,params=confirmation(reviewed,"discard_not_recorded")).status_code==422
    assert client.delete(path,headers=fresh,params=confirmation(original,"acknowledge_recorded")).status_code==422
    ok(client.delete(path,headers=fresh,params=confirmation(reviewed,"acknowledge_recorded")))
    orders,moves=facts(db,aid)
    assert len(orders)==len(moves)==1 and (orders[0].id,moves[0].id)==ids
    assert moves[0].state=="posted"
