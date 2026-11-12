"""认证管理：AI 服务账号的播种与吊销。

认证默认开启后，HTTP 客户端（助手、curl、docs/操作/模板）必须先用服务账号
登录换令牌。本脚本负责把那个账号建出来；口令只从环境变量读取，不落仓库、不写日志。

用法：
    AI_SERVICE_PASSWORD=<口令> python scripts/auth_admin.py ensure-service-account
    python scripts/auth_admin.py revoke-service-account

环境变量：
    AI_SERVICE_PASSWORD    服务账号口令（ensure 时必填）
    INVENTORY_AI_USERNAME  服务账号名，默认 ai
    INVENTORY_WORKSPACE    账本数据目录（不设则用默认工作区）

幂等：重复执行 ensure 会把口令更新为当前环境变量值，并补齐所有账本的成员行；
revoke 把账号停用并吊销全部令牌，之后登录与既有令牌都会被拒。
"""
import argparse
import os
import sys
from datetime import datetime
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))


def service_username() -> str:
    return (os.environ.get("INVENTORY_AI_USERNAME") or "ai").strip() or "ai"


def service_password() -> str:
    password = os.environ.get("AI_SERVICE_PASSWORD")
    if not password:
        raise SystemExit("缺少 AI_SERVICE_PASSWORD 环境变量；口令只从环境变量读取，不接受硬编码。")
    return password


def ensure_service_account() -> None:
    import database
    import models
    from services.passwords import generate_salt, hash_password

    username = service_username()
    password = service_password()

    database.init_db()
    db = database.SessionLocal()
    try:
        accounts = db.query(models.Account).order_by(models.Account.id).all()
        if not accounts:
            raise SystemExit("库里还没有账本；请先完成 /api/bootstrap/init 或注册首个管理员。")

        database.set_maintenance_mode(True)
        user = db.query(models.User).filter(models.User.username == username).first()
        salt = generate_salt()
        if user is None:
            user = models.User(
                username=username,
                password_hash=hash_password(password, salt),
                password_salt=salt,
                account_id=accounts[0].id,
                role="user",
                is_active=True,
                failed_login_count=0,
                must_change_password=False,
                password_changed_at=datetime.now(),
            )
            db.add(user)
            db.flush()
            action = "created"
        else:
            user.password_salt = salt
            user.password_hash = hash_password(password, salt)
            user.is_active = True
            user.failed_login_count = 0
            user.locked_until = None
            user.must_change_password = False
            user.password_changed_at = datetime.now()
            action = "updated"

        account_ids = {account.id for account in accounts}
        if user.account_id not in account_ids:
            user.account_id = accounts[0].id
        existing = {
            row[0] for row in db.query(models.UserAccount.account_id).filter(
                models.UserAccount.user_id == user.id)
        }
        for account in accounts:
            if account.id not in existing:
                db.add(models.UserAccount(
                    user_id=user.id, account_id=account.id,
                    granted_by="system:service-account"))
        # 口令轮换后旧令牌立即失效，避免环境变量改了、旧令牌还能用。
        db.query(models.UserToken).filter(
            models.UserToken.user_id == user.id).delete(synchronize_session=False)
        db.commit()
    finally:
        database.set_maintenance_mode(False)
        db.close()

    print(f"服务账号 {username} {action}：已授予 {len(accounts)} 个账本，旧令牌已吊销。")


def revoke_service_account() -> None:
    import database
    import models

    username = service_username()
    db = database.SessionLocal()
    try:
        user = db.query(models.User).filter(models.User.username == username).first()
        if user is None:
            raise SystemExit(f"服务账号不存在：{username}")
        database.set_maintenance_mode(True)
        user.is_active = False
        db.query(models.UserToken).filter(
            models.UserToken.user_id == user.id).delete(synchronize_session=False)
        db.commit()
    finally:
        database.set_maintenance_mode(False)
        db.close()

    print(f"服务账号 {username} 已停用，全部令牌已吊销。")


def main() -> None:
    parser = argparse.ArgumentParser(description="AI 服务账号的播种与吊销")
    parser.add_argument("command", choices=["ensure-service-account", "revoke-service-account"])
    args = parser.parse_args()
    if args.command == "ensure-service-account":
        ensure_service_account()
    else:
        revoke_service_account()


if __name__ == "__main__":
    main()
