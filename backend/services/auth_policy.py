"""账号、口令、登录防爆破的唯一口径。

登录、建号、改密、管理员重置、本地运维命令都从这里取规则，
不在各处手抄长度或字符要求（单一真相源）。
"""
import re

PASSWORD_MIN_LENGTH = 8
PASSWORD_MAX_LENGTH = 128
USERNAME_MIN_LENGTH = 2
USERNAME_MAX_LENGTH = 50

# 连续失败达到该次数即锁定；锁定结束后计数从零开始
MAX_LOGIN_FAILURES = 5
LOCKOUT_MINUTES = 15

_USERNAME_PATTERN = re.compile(r"^[^\s/\\]{2,50}$")


def normalize_username(raw: str) -> str:
    return (raw or "").strip()


def validate_username(username: str) -> None:
    """用户名：去首尾空白后 2-50 个字符，不允许空白、斜杠和反斜杠。"""
    if not _USERNAME_PATTERN.fullmatch(username or ""):
        raise ValueError(
            f"用户名需为 {USERNAME_MIN_LENGTH}-{USERNAME_MAX_LENGTH} 个字符，"
            "不能包含空格、斜杠或反斜杠"
        )


def active_admin_count(db, exclude_user_id: int | None = None) -> int:
    """可用管理员数量：role=admin 且 is_active，可按用户排除。

    放在服务层，供用户停用与账本成员撤销共用；路由层不再各写一份。
    """
    import models
    from enums import UserRole
    query = db.query(models.User).filter(
        models.User.role == UserRole.ADMIN,
        models.User.is_active == True,
    )
    if exclude_user_id is not None:
        query = query.filter(models.User.id != exclude_user_id)
    return query.count()


def validate_password_strength(password: str) -> None:
    """口令：8-128 位，至少一个字母和一个数字；不做无依据的符号强制。"""
    if len(password or "") < PASSWORD_MIN_LENGTH:
        raise ValueError(f"密码至少 {PASSWORD_MIN_LENGTH} 位")
    if len(password) > PASSWORD_MAX_LENGTH:
        raise ValueError(f"密码不能超过 {PASSWORD_MAX_LENGTH} 位")
    if not re.search(r"[A-Za-z]", password):
        raise ValueError("密码必须包含至少一个字母")
    if not re.search(r"\d", password):
        raise ValueError("密码必须包含至少一个数字")
    if password.strip() != password:
        raise ValueError("密码首尾不能有空白字符")
