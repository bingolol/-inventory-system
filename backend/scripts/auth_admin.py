"""本机账号恢复命令（管理员密码找回/解锁/启停）。

安全边界：能在这台电脑上运行 Python 并读写数据库文件的人，本来就能直接改
SQLite；本命令不提高也不降低这层信任，只是把“改库”变成可审计、不会再写错
哈希格式的动作。因此不依赖邮件或网络，也不提供网页版“忘记密码”令牌。

约束：
- 新密码不走命令行参数（避免进 shell 历史和进程列表），只能交互输入或随机生成；
- 随机生成的临时密码只打印一次，服务端仍只存 PBKDF2 哈希；
- 重置/停用会吊销该用户全部会话，并强制下次登录改密（停用除外）。

用法（在项目根目录）：
    python backend/scripts/auth_admin.py list
    python backend/scripts/auth_admin.py reset-password admin --generate
    python backend/scripts/auth_admin.py reset-password admin
    python backend/scripts/auth_admin.py unlock admin
    python backend/scripts/auth_admin.py enable admin
    python backend/scripts/auth_admin.py disable someone
"""
import argparse
import getpass
import os
import sys
from contextlib import contextmanager
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import database  # noqa: E402  （先定好工作区数据库路径，再导入模型）
import models  # noqa: E402
from enums import UserRole  # noqa: E402
from services.auth_policy import validate_password_strength  # noqa: E402
from services.passwords import (  # noqa: E402
    generate_salt,
    generate_temporary_password,
    hash_password,
)


class CommandError(Exception):
    """可直接展示给操作者的失败原因。"""


@contextmanager
def _maintenance():
    """本地命令直接写库：只在命令执行期间打开写权限，结束立即关闭。"""
    database.set_maintenance_mode(True)
    try:
        yield
    finally:
        database.set_maintenance_mode(False)


def _open_session():
    database.init_db()
    return database.SessionLocal()


def _get_user(db, username: str) -> models.User:
    user = db.query(models.User).filter(models.User.username == username).first()
    if user is None:
        raise CommandError(f"用户不存在：{username}")
    return user


def _revoke_tokens(db, user: models.User) -> None:
    db.query(models.UserToken).filter(models.UserToken.user_id == user.id).delete(
        synchronize_session=False
    )


def _active_admin_count(db, exclude_user_id: int | None = None) -> int:
    query = db.query(models.User).filter(
        models.User.role == UserRole.ADMIN,
        models.User.is_active == True,  # noqa: E712 - SQLAlchemy 列比较
    )
    if exclude_user_id is not None:
        query = query.filter(models.User.id != exclude_user_id)
    return query.count()


def list_users(db) -> list[dict]:
    rows = []
    for user in db.query(models.User).order_by(models.User.id).all():
        rows.append({
            "id": user.id,
            "username": user.username,
            "role": user.role,
            "is_active": bool(user.is_active),
            "locked": bool(user.locked_until and user.locked_until > datetime.now()),
            "locked_until": user.locked_until.strftime("%Y-%m-%d %H:%M") if user.locked_until else "",
            "must_change_password": bool(user.must_change_password),
            "last_login_at": user.last_login_at.strftime("%Y-%m-%d %H:%M") if user.last_login_at else "",
        })
    return rows


def reset_password(db, username: str, new_password: str) -> None:
    """写入新口令并吊销全部会话；调用方负责保证 new_password 满足口令策略。"""
    user = _get_user(db, username)
    salt = generate_salt()
    user.password_salt = salt
    user.password_hash = hash_password(new_password, salt)
    user.password_changed_at = datetime.now()
    user.must_change_password = True
    user.failed_login_count = 0
    user.locked_until = None
    _revoke_tokens(db, user)
    db.commit()


def unlock_user(db, username: str) -> None:
    user = _get_user(db, username)
    user.failed_login_count = 0
    user.locked_until = None
    db.commit()


def set_active(db, username: str, is_active: bool) -> None:
    user = _get_user(db, username)
    if not is_active:
        if user.role == UserRole.ADMIN and user.is_active and _active_admin_count(db, user.id) == 0:
            raise CommandError("不能停用最后一个启用的管理员")
        _revoke_tokens(db, user)
    else:
        user.failed_login_count = 0
        user.locked_until = None
    user.is_active = is_active
    db.commit()


def _read_interactive_password() -> str:
    if not sys.stdin.isatty():
        raise CommandError("当前不是交互终端；请改用 --generate 生成一次性临时密码")
    password = getpass.getpass("新密码（不回显）：")
    confirm = getpass.getpass("再输入一次：")
    if password != confirm:
        raise CommandError("两次输入不一致")
    try:
        validate_password_strength(password)
    except ValueError as exc:
        raise CommandError(str(exc)) from exc
    return password


def _print_users(rows: list[dict]) -> None:
    if not rows:
        print("（没有用户）")
        return
    print(f"{'ID':>4}  {'用户名':<20} {'角色':<6} {'状态':<6} {'锁定':<6} {'需改密':<6} {'最近登录'}")
    for row in rows:
        status = "启用" if row["is_active"] else "停用"
        locked = row["locked_until"] if row["locked"] else ""
        must = "是" if row["must_change_password"] else ""
        print(f"{row['id']:>4}  {row['username']:<20} {row['role']:<6} {status:<6} "
              f"{locked:<16} {must:<6} {row['last_login_at']}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="本机账号恢复命令（管理员密码找回/解锁/启停）")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("list", help="列出全部账号及锁定/改密状态")

    reset = sub.add_parser("reset-password", help="重置指定账号密码并吊销其全部会话")
    reset.add_argument("username")
    reset.add_argument("--generate", action="store_true", help="生成一次性随机临时密码并打印")

    unlock = sub.add_parser("unlock", help="清除登录失败锁定")
    unlock.add_argument("username")

    enable = sub.add_parser("enable", help="启用账号并清除锁定")
    enable.add_argument("username")

    disable = sub.add_parser("disable", help="停用账号并吊销其全部会话")
    disable.add_argument("username")

    return parser


def run(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    db = _open_session()
    try:
        with _maintenance():
            if args.command == "list":
                _print_users(list_users(db))
                return 0
            if args.command == "reset-password":
                password = generate_temporary_password() if args.generate else _read_interactive_password()
                reset_password(db, args.username, password)
                print(f"已重置 {args.username} 的密码。")
                print(f"临时密码：{password}")
                print("该密码只显示这一次；登录后必须立即修改。")
                return 0
            if args.command == "unlock":
                unlock_user(db, args.username)
                print(f"已解锁 {args.username}，失败计数清零。")
                return 0
            if args.command == "enable":
                set_active(db, args.username, True)
                print(f"已启用 {args.username}。")
                return 0
            if args.command == "disable":
                set_active(db, args.username, False)
                print(f"已停用 {args.username}，其全部会话已失效。")
                return 0
    except CommandError as exc:
        print(f"失败：{exc}", file=sys.stderr)
        return 2
    finally:
        db.close()
    return 1


if __name__ == "__main__":
    sys.exit(run())
