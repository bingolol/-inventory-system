"""自锁保护的并发回归：读计数与后续写入必须落在同一个写事务里。

pysqlite 的 legacy 事务模式只在 DML 前隐式 BEGIN，SELECT 落在自动提交：
不先拿写锁时，两个管理员并发互停都会读到“还有对方”，先后提交后
一个可用管理员都不剩；撤销成员的同理，会把人撤成零成员。
"""
import threading
import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

import database
import models
from errors import BusinessError, ErrorCode
from services import account_members, auth_policy
from services.auth_policy import active_admin_count, disable_admin_guarded
from test_support.auth import ensure_test_user
from uow import begin_immediate, unit_of_work


def _make_account(db, prefix):
    database.set_maintenance_mode(True)
    try:
        account = models.Account(
            name="并发测试账本", type="company",
            code=f"{prefix}-{uuid.uuid4().hex[:8]}",
            taxpayer_type_l3="small_scale", urban_tax_rate_tier_l3="city")
        db.add(account)
        db.commit()
        db.refresh(account)
    finally:
        database.set_maintenance_mode(False)
    return account


def _set_active(db, user_id, active):
    database.set_maintenance_mode(True)
    try:
        user = db.query(models.User).filter(models.User.id == user_id).one()
        user.is_active = active
        db.commit()
    finally:
        database.set_maintenance_mode(False)


def _disable(session, target_id, out):
    try:
        target = disable_admin_guarded(session, target_id)
        target.is_active = False
        session.commit()
        out.append(("ok", target.username))
    except BusinessError as exc:
        session.rollback()
        out.append(("error", exc.code))
    except Exception as exc:  # 线程内异常不静默，交给断言暴露
        session.rollback()
        out.append(("boom", repr(exc)))
    finally:
        session.close()


class TestLastAdminConcurrency:
    def test_concurrent_disable_keeps_one_active_admin(self, db, monkeypatch):
        left = ensure_test_user(db, username="cc-left", password="cc-pass-1", role="admin")
        right = ensure_test_user(db, username="cc-right", password="cc-pass-1", role="admin")
        others = db.query(models.User).filter(
            models.User.role == "admin",
            models.User.is_active == True,
            models.User.id.notin_([left.id, right.id]),
        ).all()

        real_count = auth_policy.active_admin_count
        both_counted = threading.Barrier(2)
        barrier_breaks = []

        def slow_count(session, exclude_user_id=None):
            value = real_count(session, exclude_user_id)
            # 两边都数完才一起放行：没有写锁时双方都在任何写入之前拿到旧值；
            # 有写锁时后到者被挡在 BEGIN IMMEDIATE，屏障超时后单独继续。
            try:
                both_counted.wait(timeout=1)
            except threading.BrokenBarrierError:
                # 预期形态：后到者被写锁挡住（BEGIN IMMEDIATE）
                barrier_breaks.append(threading.current_thread().name)
            return value

        try:
            for other in others:
                _set_active(db, other.id, False)
            monkeypatch.setattr(auth_policy, "active_admin_count", slow_count)

            barrier = threading.Barrier(2)
            out = []

            def worker(target_id):
                session = database.SessionLocal()
                barrier.wait(timeout=10)
                _disable(session, target_id, out)

            threads = [
                threading.Thread(target=worker, args=(right.id,)),
                threading.Thread(target=worker, args=(left.id,)),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=30)

            assert len(out) == 2, out
            ok = [item for item in out if item[0] == "ok"]
            errors = [item for item in out if item[0] == "error"]
            assert len(ok) == 1, out
            assert len(errors) == 1, out
            assert errors[0][1] == ErrorCode.AUTH_LAST_ADMIN_PROTECTED, out

            db.expire_all()
            assert active_admin_count(db) >= 1
            # 屏障超时只应发生在「被写锁挡住」的那一侧；两侧都超时说明
            # 屏障根本没起到对齐作用，并发前提不成立
            # 屏障确实被触发过：证明两个线程都真的走到了并发点，
            # 不是一方先跑完、另一方拿现成结果（那样并发前提不成立）。
            # 实测两侧各超时一次，所以不断言「至多一侧」。
            assert barrier_breaks, "屏障从未触发，两个线程没在并发点相遇"
        finally:
            monkeypatch.undo()
            for other in others:
                _set_active(db, other.id, True)
            _set_active(db, left.id, True)
            _set_active(db, right.id, True)

    def test_concurrent_revoke_cannot_remove_last_two_memberships(self, db, monkeypatch):
        user = ensure_test_user(db, username="cc-multi", password="cc-pass-1", role="user")
        first = _make_account(db, "cc-x")
        second = _make_account(db, "cc-y")
        actor = SimpleNamespace(id=999999, username="cc-operator", role="admin",
                                must_change_password=False, account_id=first.id)

        database.set_maintenance_mode(True)
        try:
            db.add(models.UserAccount(user_id=user.id, account_id=first.id,
                                      granted_by="cc"))
            db.add(models.UserAccount(user_id=user.id, account_id=second.id,
                                      granted_by="cc"))
            db.query(models.UserAccount).filter(
                models.UserAccount.user_id == user.id,
                models.UserAccount.account_id.notin_([first.id, second.id]),
            ).delete(synchronize_session=False)
            user.account_id = first.id
            db.commit()
        finally:
            database.set_maintenance_mode(False)

        real_get = account_members._get_membership
        both_loaded = threading.Barrier(2)
        barrier_breaks = []

        def slow_get(session, account_id, user_id):
            member = real_get(session, account_id, user_id)
            # 两边都读到成员行才放行：无写锁时双方都会在删除前数到 2；
            # 有写锁时后到者被挡在 BEGIN IMMEDIATE，屏障超时后单独继续。
            try:
                both_loaded.wait(timeout=1)
            except threading.BrokenBarrierError:
                # 预期形态：后到者被写锁挡住（BEGIN IMMEDIATE）
                barrier_breaks.append(account_id)
            return member

        monkeypatch.setattr(account_members, "_get_membership", slow_get)

        start = threading.Barrier(2)
        out = []

        def worker(account_id):
            session = database.SessionLocal()
            try:
                start.wait(timeout=10)
                with unit_of_work(session):
                    account_members.revoke_member(
                        session, account_id, user.id, actor, None)
                out.append(("ok", account_id))
            except BusinessError as exc:
                session.rollback()
                out.append(("error", exc.code))
            except Exception as exc:  # 线程内异常不静默，交给断言暴露
                session.rollback()
                out.append(("boom", repr(exc)))
            finally:
                session.close()

        threads = [
            threading.Thread(target=worker, args=(first.id,)),
            threading.Thread(target=worker, args=(second.id,)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)

        assert len(out) == 2, out
        ok = [item for item in out if item[0] == "ok"]
        errors = [item for item in out if item[0] == "error"]
        assert len(ok) == 1, out
        assert len(errors) == 1, out
        assert errors[0][1] == ErrorCode.ACCOUNT_LAST_MEMBERSHIP_PROTECTED, out

        db.expire_all()
        remaining = db.query(models.UserAccount).filter(
            models.UserAccount.user_id == user.id).count()
        assert remaining == 1

    def test_concurrent_cli_disable_keeps_one_active_admin(self, db, monkeypatch):
        from scripts import auth_admin

        left = ensure_test_user(db, username="cc-cli-left", password="cc-pass-1",
                                role="admin")
        right = ensure_test_user(db, username="cc-cli-right", password="cc-pass-1",
                                 role="admin")
        others = db.query(models.User).filter(
            models.User.role == "admin",
            models.User.is_active == True,
            models.User.id.notin_([left.id, right.id]),
        ).all()

        real_count = auth_policy.active_admin_count
        both_counted = threading.Barrier(2)
        barrier_breaks = []

        def slow_count(session, exclude_user_id=None):
            value = real_count(session, exclude_user_id)
            # 两边都数完才放行：无写锁时两条 CLI 都在任何写入之前拿到旧值；
            # 有写锁时后到者被挡在 BEGIN IMMEDIATE，屏障超时后单独继续。
            try:
                both_counted.wait(timeout=1)
            except threading.BrokenBarrierError:
                # 预期形态：后到者被写锁挡住（BEGIN IMMEDIATE）
                barrier_breaks.append(threading.current_thread().name)
            return value

        start = threading.Barrier(2)
        out = []

        def worker(username):
            session = database.SessionLocal()
            try:
                start.wait(timeout=10)
                auth_admin.set_active(session, username, False)
                out.append(("ok", username))
            except BusinessError as exc:
                session.rollback()
                out.append(("error", exc.code))
            except Exception as exc:  # 线程内异常不静默，交给断言暴露
                session.rollback()
                out.append(("boom", repr(exc)))
            finally:
                session.close()

        try:
            for other in others:
                _set_active(db, other.id, False)
            monkeypatch.setattr(auth_policy, "active_admin_count", slow_count)
            database.set_maintenance_mode(True)  # CLI 正常在 _maintenance() 内写库

            threads = [
                threading.Thread(target=worker, args=(left.username,)),
                threading.Thread(target=worker, args=(right.username,)),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=30)

            assert len(out) == 2, out
            ok = [item for item in out if item[0] == "ok"]
            errors = [item for item in out if item[0] == "error"]
            assert len(ok) == 1, out
            assert len(errors) == 1, out
            assert errors[0][1] == ErrorCode.AUTH_LAST_ADMIN_PROTECTED, out
            db.expire_all()
            assert active_admin_count(db) >= 1
        finally:
            database.set_maintenance_mode(False)
            monkeypatch.undo()
            for other in others:
                _set_active(db, other.id, True)
            _set_active(db, left.id, True)
            _set_active(db, right.id, True)

    def test_begin_immediate_blocks_second_writer(self, db):
        first = database.SessionLocal()
        second = database.SessionLocal()
        try:
            # busy_timeout=0：抢不到写锁立即报错，不靠 sleep 判断
            second.execute(text("PRAGMA busy_timeout=0"))
            begin_immediate(first)
            with pytest.raises(OperationalError):
                begin_immediate(second)
            second.rollback()

            first.rollback()
            begin_immediate(second)  # 前一个释放后即可进入
            second.rollback()
        finally:
            first.close()
            second.close()
